"""Execute a frozen plan with per-file retries and delayed state commit."""

from __future__ import annotations

import hashlib
import queue
import shutil
import sys
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import TypeVar

from git_deploy.config import Config, TargetConfig
from git_deploy.errors import DeployError, PlanError, StaleRemotePlanError
from git_deploy.ftp_hybrid import (
    FTP_PENDING_SCHEMA,
    FTPHybridPending,
    FTPPendingPhase,
    pending_local_manifest_hash,
    pending_path,
    pending_stage_root,
    publish_verified_bytes,
    serialize_pending,
)
from git_deploy.git import GitRepository
from git_deploy.hybrid import (
    MAX_REMOTE_RECORD_BYTES,
    RECOVERY_SCHEMA,
    HybridBackend,
    HybridRecoveryRecord,
    RecoveryPhase,
    cleanup_committed_recovery,
    discard_staged_recovery,
    make_ownership,
    ownership_hash,
    ownership_path,
    reconcile_recovery,
    recovery_command_hash,
    serialize_ownership,
    write_recovery,
)
from git_deploy.manifest import (
    ManifestEntry,
    StateStore,
    hash_file,
    new_state,
)
from git_deploy.planner import (
    DeploymentPlan,
    ExplicitRecoveryPlan,
    FTPHybridFileUpload,
    FTPRecoveryPlan,
    HybridDirectoryDelete,
    HybridDirectoryMirror,
    HybridOwnershipUpdate,
    HybridRootFileDelete,
    HybridRootFileUpload,
    Operation,
    UploadOperation,
    complete_remote_plan,
    validate_recovery_freshness,
    validate_remote_freshness,
)
from git_deploy.progress import ProgressReporter
from git_deploy.transports import create_transport
from git_deploy.transports.base import RemotePathType, Transport
from git_deploy.transports.ftp import FTPTransport
from git_deploy.transports.openssh_sftp import SSHConnectionPool

TransportFactory = Callable[[TargetConfig], Transport]
_T = TypeVar("_T")
_FTP_PUBLISH_BATCH_SIZE = 32


def execute_plan(
    plan: DeploymentPlan,
    config: Config,
    repository: GitRepository,
    state_store: StateStore,
    *,
    verbose: bool = False,
    transport_factory: TransportFactory = create_transport,
) -> None:
    """Freeze upload bytes, mutate the remote, then atomically commit state.

    Args:
        plan: Conflict-free deployment operations.
        config: Retry and project settings.
        repository: Source of exact committed HEAD blobs.
        state_store: Per-target lightweight state store.
        verbose: Enable more frequent progress output.
        transport_factory: Injectable protocol adapter factory for tests.

    Returns:
        ``None`` only after remote operations and state commit succeed.
    """

    if not plan.operations and plan.hybrid is None:
        state_store.save(
            new_state(plan.target.name, plan.target_fingerprint, plan.head, plan.output_manifest)
        )
        print("No file changes; deployment state advanced to HEAD.")
        return
    with tempfile.TemporaryDirectory(prefix="git-deploy-") as directory:
        frozen = freeze_uploads(plan, repository, Path(directory))
        execute_frozen_plan(
            plan,
            config,
            state_store,
            frozen,
            verbose=verbose,
            transport_factory=transport_factory,
        )


def execute_frozen_plan(
    plan: DeploymentPlan,
    config: Config,
    state_store: StateStore,
    frozen: dict[str, Path],
    *,
    verbose: bool = False,
    transport_factory: TransportFactory | None = None,
    connection_pool: SSHConnectionPool | None = None,
    prepared_transport: Transport | None = None,
    progress_label: str | None = None,
) -> None:
    """Execute already frozen bytes and commit only this project's successful state.

    Args:
        plan: Frozen deployment plan.
        config: Project retry settings.
        state_store: Independent project target state.
        frozen: Upload paths captured during the prepare phase.
        verbose: Enable more frequent progress output.
        transport_factory: Optional fake/custom transport factory.
        connection_pool: Command-scoped Native OpenSSH connection pool.
        prepared_transport: Optional already connected transport from remote planning.
        progress_label: Optional repository name prefixed to the transfer summary.

    Returns:
        ``None`` after this project's remote operations and state commit succeed.
    """

    if not plan.operations and plan.hybrid is None:
        state_store.save(
            new_state(plan.target.name, plan.target_fingerprint, plan.head, plan.output_manifest)
        )
        print("No file changes; deployment state advanced to HEAD.")
        return
    transport = prepared_transport or (
        transport_factory(plan.target)
        if transport_factory is not None
        else create_transport(plan.target, connection_pool)
    )
    progress = ProgressReporter(
        verbose,
        label=progress_label,
        measurement_mode=transport.measurement_mode,
    )
    try:
        if prepared_transport is None:
            _connect_with_retry(
                transport,
                attempts=config.deploy.retries,
                delay=config.deploy.retry_delay,
                ensure_root=plan.hybrid is None,
            )
        elif plan.hybrid is None:
            # Remote planning is read-only; root creation remains a confirmed
            # execution mutation and therefore happens only at this point.
            transport.ensure_root()
        if plan.hybrid is not None and not plan.hybrid.remote_complete:
            plan = complete_remote_plan(plan, config, transport)
        if plan.hybrid is not None:
            _execute_hybrid_plan(
                plan,
                config,
                state_store,
                frozen,
                transport,
                progress,
                verbose=verbose,
            )
            return
        if not plan.operations:
            state_store.save(
                new_state(plan.target.name, plan.target_fingerprint, plan.head, plan.output_manifest)
            )
            print("No file changes; deployment state advanced to HEAD.")
            return
        for operation in plan.operations:
            _execute_with_retry(
                operation,
                frozen,
                transport,
                progress,
                attempts=config.deploy.retries,
                delay=config.deploy.retry_delay,
            )
        _execute_after_deploy(plan, transport, verbose=verbose)
    except DeployError:
        raise
    except Exception as exc:
        raise DeployError(f"deployment failed: {exc}") from exc
    finally:
        transport.close()
    state_store.save(
        new_state(plan.target.name, plan.target_fingerprint, plan.head, plan.output_manifest)
    )
    progress.render_summary()


def _execute_hybrid_plan(
    plan: DeploymentPlan,
    config: Config,
    state_store: StateStore,
    frozen: dict[str, Path],
    transport: Transport,
    progress: ProgressReporter,
    *,
    verbose: bool,
) -> None:
    """Execute one remote-complete Hybrid Plan with durable recovery phases.

    Args:
        plan: Frozen plan containing validated remote ownership facts.
        config: Project identity and retry policy.
        state_store: Local State committed only after commands succeed.
        frozen: Verified Source, Incremental, and Hybrid bytes.
        transport: Connected SFTP adapter reused for preflight and mutation.
        progress: Shared upload progress reporter.
        verbose: Whether to print command execution context.

    Returns:
        ``None`` after State commit and best-effort recovery cleanup.
    """

    hybrid = plan.hybrid
    if hybrid is None or not hybrid.remote_complete or config.project_id is None:
        raise PlanError("hybrid deployment requires a complete remote ownership plan")
    if hybrid.backend is HybridBackend.FTP_IN_PLACE:
        if not isinstance(transport, FTPTransport):
            raise PlanError("FTP Hybrid execution requires FTPTransport semantics")
        _execute_ftp_hybrid_plan(
            plan,
            config,
            state_store,
            frozen,
            transport,
            progress,
        )
        return
    validate_remote_freshness(plan, config, transport)
    if hybrid.recovery_records:
        raise PlanError(
            "pending Hybrid Recovery requires an explicit reviewed --recover run"
        )
    transport.ensure_root()
    if not plan.has_remote_work:
        state_store.save(
            new_state(plan.target.name, plan.target_fingerprint, plan.head, plan.output_manifest)
        )
        print("No file changes; deployment state advanced to HEAD.")
        return
    for operation in plan.operations:
        _execute_with_retry(
            operation,
            frozen,
            transport,
            progress,
            attempts=config.deploy.retries,
            delay=config.deploy.retry_delay,
        )
    previous_updated_at = hybrid.ownership.updated_at if hybrid.ownership is not None else -1
    next_ownership = make_ownership(
        hybrid.local,
        config.project_id,
        plan.head,
        now=max(int(time.time()), previous_updated_at + 1),
    )
    deployment_id = uuid.uuid4().hex
    stage_root = f".git-deploy/stage/{deployment_id}"
    backup_root = f".git-deploy/backup/{deployment_id}"
    mutation_names = tuple(
        sorted(
            {
                (
                    operation.path
                    if isinstance(operation, (HybridRootFileUpload, HybridRootFileDelete))
                    else operation.name
                )
                for operation in hybrid.operations
                if isinstance(
                    operation,
                    (
                        HybridRootFileUpload,
                        HybridRootFileDelete,
                        HybridDirectoryMirror,
                        HybridDirectoryDelete,
                    ),
                )
            }
        )
    )
    expected_types = dict(hybrid.expected_path_types)
    old_existing_names = tuple(
        name
        for name in mutation_names
        if expected_types[name] is not RemotePathType.MISSING
    )
    record = HybridRecoveryRecord(
        RECOVERY_SCHEMA,
        deployment_id,
        hybrid.local.mapping,
        plan.target_fingerprint,
        stage_root,
        backup_root,
        RecoveryPhase.PREPARED,
        hybrid.expected_ownership_hash or ownership_hash(hybrid.ownership),
        ownership_hash(next_ownership),
        mutation_names,
        old_existing_names,
        command_hash=recovery_command_hash(
            plan.target.after_deploy,
            plan.target.command_timeout,
        ),
    )
    for internal in (
        ".git-deploy",
        ".git-deploy/hybrid",
        ".git-deploy/stage",
        ".git-deploy/backup",
        ".git-deploy/recovery",
    ):
        transport.make_directory(internal, mode=0o700)
    write_recovery(transport, record)
    for deployment_root in (stage_root, backup_root):
        transport.make_directory(deployment_root, mode=0o700)
    directories = {item.name: item for item in hybrid.local.directories}
    for operation in hybrid.operations:
        if isinstance(operation, HybridRootFileUpload):
            _upload_with_retry(
                frozen[operation.path],
                f"{stage_root}/{operation.path}",
                transport,
                progress,
                display_path=operation.path,
                attempts=config.deploy.retries,
                delay=config.deploy.retry_delay,
            )
        elif isinstance(operation, HybridDirectoryMirror):
            directory = directories[operation.name]
            staged_directory = f"{stage_root}/{operation.name}"
            transport.make_directory(staged_directory)
            for relative in sorted(
                directory.directories,
                key=lambda path: (len(PurePosixPath(path).parts), path),
            ):
                transport.make_directory(f"{staged_directory}/{relative}")
            for relative in directory.files:
                final_path = f"{operation.name}/{relative}"
                staged_path = f"{staged_directory}/{relative}"
                _upload_with_retry(
                    frozen[final_path],
                    staged_path,
                    transport,
                    progress,
                    display_path=final_path,
                    attempts=config.deploy.retries,
                    delay=config.deploy.retry_delay,
                )
    record = record.with_phase(RecoveryPhase.STAGED)
    write_recovery(transport, record)
    try:
        validate_remote_freshness(
            plan,
            config,
            transport,
            expected_recovery_records=(record,),
        )
    except StaleRemotePlanError:
        try:
            discard_staged_recovery(transport, record)
        except Exception as cleanup_error:
            print(
                "WARNING: stale Hybrid Stage cleanup is pending; review with "
                f"--remote-plan and run --recover: {cleanup_error}",
                file=sys.stderr,
                flush=True,
            )
        raise
    record = record.with_phase(RecoveryPhase.SWAPPING)
    write_recovery(transport, record)
    for operation in hybrid.operations:
        if isinstance(operation, HybridRootFileUpload):
            record = record.starting(operation.path)
            write_recovery(transport, record)
            try:
                _backup_current(
                    transport,
                    operation.path,
                    backup_root,
                    expected_types[operation.path],
                )
            except StaleRemotePlanError:
                record = record.without_active()
                write_recovery(transport, record)
                raise
            _publish_staged(
                transport,
                f"{stage_root}/{operation.path}",
                operation.path,
                expected_types[operation.path],
            )
        elif isinstance(operation, HybridDirectoryMirror):
            record = record.starting(operation.name)
            write_recovery(transport, record)
            try:
                _backup_current(
                    transport,
                    operation.name,
                    backup_root,
                    expected_types[operation.name],
                )
            except StaleRemotePlanError:
                record = record.without_active()
                write_recovery(transport, record)
                raise
            _publish_staged(
                transport,
                f"{stage_root}/{operation.name}",
                operation.name,
                expected_types[operation.name],
            )
        elif isinstance(operation, (HybridRootFileDelete, HybridDirectoryDelete)):
            name = operation.path if isinstance(operation, HybridRootFileDelete) else operation.name
            if expected_types[name] is RemotePathType.MISSING:
                _backup_current(transport, name, backup_root, expected_types[name])
                continue
            record = record.starting(name)
            write_recovery(transport, record)
            try:
                _backup_current(transport, name, backup_root, expected_types[name])
            except StaleRemotePlanError:
                record = record.without_active()
                write_recovery(transport, record)
                raise
    if any(isinstance(item, HybridOwnershipUpdate) for item in hybrid.operations):
        validate_remote_freshness(
            plan,
            config,
            transport,
            expected_recovery_records=(record,),
            check_path_types=False,
        )
        transport.write_file_atomic(
            ownership_path(hybrid.local.mapping),
            serialize_ownership(next_ownership),
        )
    record = record.with_phase(RecoveryPhase.OWNERSHIP_COMMITTED)
    write_recovery(transport, record)
    _execute_after_deploy(plan, transport, verbose=verbose)
    record = record.with_phase(RecoveryPhase.COMMANDS_COMPLETE)
    write_recovery(transport, record)
    state_store.save(
        new_state(plan.target.name, plan.target_fingerprint, plan.head, plan.output_manifest)
    )
    record = record.with_phase(RecoveryPhase.STATE_COMPLETE)
    write_recovery(transport, record)
    try:
        cleanup_committed_recovery(transport, record)
    except Exception as exc:
        print(
            "WARNING: hybrid cleanup is pending; review with --remote-plan and "
            f"run --recover: {exc}",
            file=sys.stderr,
            flush=True,
        )
    progress.render_summary()


def _execute_ftp_hybrid_plan(
    plan: DeploymentPlan,
    config: Config,
    state_store: StateStore,
    frozen: dict[str, Path],
    transport: FTPTransport,
    progress: ProgressReporter,
) -> None:
    """Execute one FTP in-place plan with monotonic remote Pending phases.

    Args:
        plan: Remote-complete FTP Hybrid plan approved by the user.
        config: Retry policy and stable project identity.
        state_store: Local State committed only after Remote Ownership.
        frozen: Immutable bytes captured before any remote connection.
        transport: Connected FTP adapter with a valid Capability Profile.
        progress: Shared upload progress reporter.

    Returns:
        ``None`` after State commit and best-effort internal cleanup.
    """

    hybrid = plan.hybrid
    if hybrid is None or hybrid.ftp is None or config.project_id is None:
        raise PlanError("FTP Hybrid execution requires a remote-complete FTP plan")
    ftp_plan = hybrid.ftp
    validate_remote_freshness(plan, config, transport)
    transport.ensure_root()
    if not plan.has_remote_work:
        state_store.save(
            new_state(plan.target.name, plan.target_fingerprint, plan.head, plan.output_manifest)
        )
        print("No file changes; deployment state advanced to HEAD.")
        return

    pending = ftp_plan.pending
    if pending is None:
        next_state = new_state(
            plan.target.name,
            plan.target_fingerprint,
            plan.head,
            plan.output_manifest,
        )
        deployment_id = uuid.uuid4().hex
        pending = FTPHybridPending(
            FTP_PENDING_SCHEMA,
            config.project_id,
            hybrid.local.mapping,
            hybrid.local.remote,
            plan.target_fingerprint,
            deployment_id,
            FTPPendingPhase.PREPARED,
            hybrid.expected_ownership_hash or ownership_hash(hybrid.ownership),
            ownership_hash(ftp_plan.next_ownership),
            pending_local_manifest_hash(hybrid.local, plan.output_manifest),
            plan.head,
            next_state,
            ftp_plan.next_ownership.updated_at,
            plan.non_hybrid_plan_hash,
            plan.previous_state_hash,
        )
        try:
            _ensure_ftp_internal_directories(transport, deployment_id)
            _write_ftp_pending(transport, pending)
        except BaseException as exc:
            stage_root = f".git-deploy/ftp-hybrid/stage/{deployment_id}"
            try:
                transport.remove_tree(stage_root)
            except BaseException as cleanup_error:
                exc.add_note(
                    "FTP Hybrid could not clean the Stage created before the initial "
                    f"Pending write for deployment {deployment_id}: {cleanup_error}"
                )
            try:
                transport.remove_directory(".git-deploy/ftp-hybrid/stage")
            except BaseException:
                pass
            raise
    else:
        _ensure_ftp_internal_directories(transport, pending.deployment_id)

    stage_root = f".git-deploy/ftp-hybrid/stage/{pending.deployment_id}"
    phase = pending.phase
    if phase is FTPPendingPhase.PREPARED:
        for operation in plan.operations:
            _execute_with_retry(
                operation,
                frozen,
                transport,
                progress,
                attempts=config.deploy.retries,
                delay=config.deploy.retry_delay,
            )
        if ftp_plan.uploads:
            # STAGE counts completed STOR+RETR units. Upload lines only cover STOR;
            # without this bar the last UPLOAD 100% is followed by silent RETR work.
            progress.start_phase("STAGE", len(ftp_plan.uploads))

            def stage_one(
                upload: FTPHybridFileUpload, worker: FTPTransport
            ) -> None:
                """Stage one file completely, then advance the STAGE counter."""

                _stage_ftp_hybrid_file(
                    upload,
                    frozen[upload.path],
                    stage_root,
                    worker,
                    progress,
                    attempts=config.deploy.retries,
                    delay=config.deploy.retry_delay,
                )
                progress.advance_phase(detail=upload.path)

            _run_ftp_hybrid_file_jobs(
                ftp_plan.uploads,
                transport,
                connections=config.deploy.ftp_connections,
                progress=progress,
                job=stage_one,
            )
            progress.finish_phase()
        reviewed = replace(
            plan,
            hybrid=replace(hybrid, ftp=replace(ftp_plan, pending=pending)),
        )
        progress.start_phase("VERIFY", 1)
        validate_remote_freshness(reviewed, config, transport)
        progress.advance_phase(detail="remote freshness")
        progress.finish_phase()
        if ftp_plan.create_directories:
            progress.start_phase("MKDIR", len(ftp_plan.create_directories))
            for directory in ftp_plan.create_directories:
                transport.make_directory(directory)
                progress.advance_phase(detail=directory)
            progress.finish_phase()
        if ftp_plan.uploads:
            progress.start_phase("PUBLISH", len(ftp_plan.uploads))

            def publish_batch(
                batch: tuple[FTPHybridFileUpload, ...], worker: FTPTransport
            ) -> None:
                """Publish and verify this worker's same-directory batch."""
                _publish_ftp_hybrid_batch(
                    batch, frozen, stage_root, worker, progress,
                    attempts=config.deploy.retries,
                    delay=config.deploy.retry_delay,
                    verify_final=config.deploy.ftp_verify_final,
                )

            _run_ftp_hybrid_file_jobs(
                _ftp_publish_batches(ftp_plan.uploads, config.deploy.ftp_connections),
                transport,
                connections=config.deploy.ftp_connections,
                progress=progress,
                job=publish_batch,
            )
            progress.finish_phase()
        progress.start_phase("PENDING", 1)
        pending = pending.with_phase(FTPPendingPhase.FILES_PUBLISHED)
        _write_ftp_pending(transport, pending)
        progress.advance_phase(detail="FILES_PUBLISHED")
        progress.finish_phase()
        phase = pending.phase

    if phase is FTPPendingPhase.FILES_PUBLISHED:
        prune_total = len(ftp_plan.delete_files) + len(ftp_plan.remove_directories)
        if prune_total:
            progress.start_phase("PRUNE", prune_total)
        for path in ftp_plan.delete_files:
            _retry_ftp_mutation(
                path,
                lambda path=path: transport.delete_typed(path),
                transport,
                attempts=config.deploy.retries,
                delay=config.deploy.retry_delay,
            )
            progress.note(f"DELETE {path}")
            if prune_total:
                progress.advance_phase(detail=path)
        for path in ftp_plan.remove_directories:
            _retry_ftp_mutation(
                path,
                lambda path=path: transport.remove_directory(path),
                transport,
                attempts=config.deploy.retries,
                delay=config.deploy.retry_delay,
            )
            progress.note(f"RMD {path}/")
            if prune_total:
                progress.advance_phase(detail=f"{path}/")
        if prune_total:
            progress.finish_phase()
        progress.start_phase("PENDING", 1)
        pending = pending.with_phase(FTPPendingPhase.PRUNED)
        _write_ftp_pending(transport, pending)
        progress.advance_phase(detail="PRUNED")
        progress.finish_phase()
        phase = pending.phase

    if phase is FTPPendingPhase.PRUNED:
        progress.start_phase("OWNERSHIP", 2)
        ownership_data = serialize_ownership(ftp_plan.next_ownership)
        current_hash = _ftp_remote_record_hash(
            transport,
            ownership_path(hybrid.local.mapping),
            max_bytes=MAX_REMOTE_RECORD_BYTES,
        )
        expected_hash = ownership_hash(ftp_plan.next_ownership)
        if current_hash != expected_hash:
            publish_verified_bytes(
                transport,
                stage_path=f"{stage_root}/.ownership.json",
                final_path=ownership_path(hybrid.local.mapping),
                data=ownership_data,
            )
        progress.advance_phase(detail="ownership")
        pending = pending.with_phase(FTPPendingPhase.OWNERSHIP_COMMITTED)
        _write_ftp_pending(transport, pending)
        progress.advance_phase(detail="OWNERSHIP_COMMITTED")
        progress.finish_phase()
        phase = pending.phase

    if phase is FTPPendingPhase.OWNERSHIP_COMMITTED:
        # The marker's frozen State is authoritative after Ownership commit;
        # current HEAD/build may only be used after this resume has completed.
        progress.start_phase("STATE", 2)
        state_store.save(pending.next_state)
        progress.advance_phase(detail="local state")
        pending = pending.with_phase(FTPPendingPhase.STATE_COMPLETE)
        _write_ftp_pending(transport, pending)
        progress.advance_phase(detail="STATE_COMPLETE")
        progress.finish_phase()
        phase = pending.phase

    if phase is FTPPendingPhase.STATE_COMPLETE:
        progress.start_phase("CLEANUP", 1)
        try:
            _cleanup_ftp_hybrid_pending(transport, pending)
            progress.advance_phase(detail="stage")
            progress.finish_phase()
        except Exception as exc:
            # Do not force 100% on a failed cleanup — Marker may still exist.
            progress.abort_phase(detail="pending")
            print(
                "WARNING: FTP Hybrid cleanup is pending; run Doctor and rerun the "
                f"deployment: {exc}",
                file=sys.stderr,
                flush=True,
            )
    progress.render_summary()


def _ensure_ftp_internal_directories(
    transport: FTPTransport,
    deployment_id: str,
) -> None:
    """Create only protected FTP Hybrid metadata and Stage directories."""

    for path in (
        ".git-deploy",
        ".git-deploy/hybrid",
        ".git-deploy/ftp-hybrid",
        ".git-deploy/ftp-hybrid/stage",
        f".git-deploy/ftp-hybrid/stage/{deployment_id}",
        ".git-deploy/ftp-hybrid/pending",
    ):
        transport.make_directory(path, mode=0o700)


def _write_ftp_pending(transport: FTPTransport, pending: FTPHybridPending) -> None:
    """Publish and re-read one Pending phase through its deployment Stage."""

    publish_verified_bytes(
        transport,
        stage_path=(
            f"{pending_stage_root(pending)}/.pending.json"
        ),
        final_path=pending_path(pending.mapping),
        data=serialize_pending(pending),
    )


def _cleanup_ftp_hybrid_pending(
    transport: FTPTransport,
    pending: FTPHybridPending,
) -> None:
    """Remove only the current Stage and marker, then best-effort the shared parent.

    Args:
        transport: Connected FTP adapter.
        pending: Frozen marker identifying the deployment-owned Stage and mapping.

    Returns:
        ``None`` after current protected state is gone. Sibling Stages are preserved.
    """

    stage_root = pending_stage_root(pending)
    transport.remove_tree(stage_root)
    transport.delete_typed(pending_path(pending.mapping))
    try:
        transport.remove_directory(".git-deploy/ftp-hybrid/stage")
    except Exception:
        # A sibling Stage belongs to another or interrupted deployment. Its
        # presence must not resurrect the marker that just completed.
        pass


def _run_ftp_hybrid_file_jobs(
    uploads: Sequence[_T],
    primary: FTPTransport,
    *,
    connections: int,
    progress: ProgressReporter,
    job: Callable[[_T, FTPTransport], None],
) -> int:
    """Run Stage or Publish jobs over one or more FTP control sessions.

    Establishes the full worker session pool **before** any job runs. When a
    sibling connect fails, the pool degrades to the sessions already open
    (always at least the primary) and emits a WARNING — never starts remote
    work with a half-open parallel pool.

    Args:
        uploads: Frozen Stage operations or same-directory Publish batches.
        primary: Already connected primary Hybrid transport (not closed here).
        connections: Desired parallel FTP sessions (clamped to job count, max 16).
        progress: Active phase reporter that keeps connection notices on separate lines.
        job: Action for one queue item on its worker-owned transport.

    Returns:
        Effective control-session count used for this batch.

    Raises:
        DeployError: When any worker fails; remaining queued jobs are skipped.
    """

    if not uploads:
        return 1
    desired = max(1, min(connections, len(uploads), 16))
    if desired == 1:
        for upload in uploads:
            job(upload, primary)
        return 1

    # Build the full session pool before enqueueing work or starting workers.
    # Only expected connection failures degrade; KeyboardInterrupt/SystemExit
    # must propagate with already-opened siblings closed and zero remote jobs.
    pool: list[tuple[FTPTransport, bool]] = [(primary, False)]
    extras: list[FTPTransport] = []
    for index in range(1, desired):
        try:
            sibling = _open_ftp_hybrid_worker(primary)
        except Exception as exc:
            progress.note(
                "WARNING: FTP Hybrid could not open parallel session "
                f"{index + 1}/{desired} ({exc}); continuing with {len(pool)} "
                "connection(s)"
            )
            break
        except BaseException:
            for transport in extras:
                try:
                    transport.close()
                except Exception:
                    pass
            extras.clear()
            raise
        extras.append(sibling)
        pool.append((sibling, True))

    workers = len(pool)
    if workers > 1:
        progress.note(
            f"FTP Hybrid effective connections: {workers}"
            + (f" (requested {desired})" if workers != desired else "")
        )
    if workers == 1:
        # Degraded to serial after sibling failures — still no remote work yet.
        for transport, owns in pool:
            if owns:
                try:
                    transport.close()
                except Exception:
                    pass
        for upload in uploads:
            job(upload, primary)
        return 1

    work: queue.Queue[_T | None] = queue.Queue()
    for upload in uploads:
        work.put(upload)
    for _ in range(workers):
        work.put(None)

    errors: list[BaseException] = []
    error_lock = threading.Lock()
    stop = threading.Event()

    def run_worker(transport: FTPTransport, *, owns_transport: bool) -> None:
        """Drain the shared job queue on one dedicated FTP session."""

        try:
            while not stop.is_set():
                item = work.get()
                try:
                    if item is None:
                        return
                    if stop.is_set():
                        return
                    job(item, transport)
                except BaseException as exc:
                    with error_lock:
                        if not errors:
                            errors.append(exc)
                    stop.set()
                    return
                finally:
                    work.task_done()
        finally:
            if owns_transport:
                try:
                    transport.close()
                except Exception:
                    pass

    threads: list[threading.Thread] = []

    def _stop_workers(*, join_timeout: float) -> None:
        """Signal workers to exit and wait up to ``join_timeout`` each."""

        stop.set()
        for _ in threads:
            try:
                work.put_nowait(None)
            except Exception:
                pass
        for thread in threads:
            thread.join(timeout=join_timeout)

    try:
        for index, (worker_transport, owns) in enumerate(pool):
            thread = threading.Thread(
                target=run_worker,
                args=(worker_transport,),
                kwargs={"owns_transport": owns},
                name=f"ftp-hybrid-{index}",
                daemon=True,
            )
            threads.append(thread)
        # Start only after every pool transport is ready.
        for thread in threads:
            thread.start()
        try:
            for thread in threads:
                thread.join()
        except BaseException:
            _stop_workers(join_timeout=primary.target.timeout + 5)
            raise
    finally:
        for transport in extras:
            try:
                transport.close()
            except Exception:
                pass

    if errors:
        raise DeployError(
            f"FTP Hybrid parallel transfer failed: {errors[0]}"
        ) from errors[0]
    return workers


def _open_ftp_hybrid_worker(primary: FTPTransport) -> FTPTransport:
    """Open one additional UTF-8 FTP session matching the primary Hybrid contract.

    On ``BaseException`` during connect/setup (including ``KeyboardInterrupt``),
    the partially constructed sibling is closed before re-raising so mid-connect
    interrupts do not leave an unclosed transport.

    Args:
        primary: Connected Hybrid transport whose target and UTF-8 policy to mirror.

    Returns:
        A connected sibling transport owned by the caller.

    Raises:
        DeployError: When connect or UTF-8 activation fails.
        BaseException: Propagated after closing the in-progress sibling.
    """

    sibling = FTPTransport(primary.target)
    # Inherit the Hybrid UTF-8 session contract before connect so login retry
    # paths re-apply OPTS/encoding the same way as the primary transport.
    sibling._require_utf8 = primary._require_utf8
    sibling._required_server_banner_hash = primary._required_server_banner_hash
    try:
        sibling.connect()
        if primary._require_utf8 and not sibling._require_utf8:
            sibling.enable_utf8()
        return sibling
    except BaseException:
        try:
            sibling.close()
        except Exception:
            pass
        raise


def _stage_ftp_hybrid_file(
    operation: FTPHybridFileUpload,
    local_path: Path,
    stage_root: str,
    transport: FTPTransport,
    progress: ProgressReporter,
    *,
    attempts: int,
    delay: float,
) -> None:
    """Upload and SHA256-verify one frozen file in the protected FTP Stage."""

    staged_path = f"{stage_root}/files/{operation.path}"

    def action() -> None:
        """Perform one complete idempotent STOR and RETR verification attempt."""

        transport.upload(
            local_path,
            staged_path,
            progress.callback(operation.path, operation.size),
        )
        # STOR progress ends here; RETR is often the silent gap users call "stuck".
        progress.update_phase(detail=f"verify {operation.path}", force=True)
        actual = transport.read_file(staged_path, max_bytes=operation.size)
        if len(actual) != operation.size or hashlib.sha256(actual).hexdigest() != operation.sha256:
            raise DeployError(f"FTP staged verification mismatch for {operation.path}")

    _retry_ftp_mutation(
        operation.path,
        action,
        transport,
        on_retry=lambda: progress.record_retry(operation.path),
        attempts=attempts,
        delay=delay,
    )


def _ftp_publish_batches(
    uploads: Sequence[FTPHybridFileUpload], connections: int
) -> list[tuple[FTPHybridFileUpload, ...]]:
    """Group uploads by parent, leaving enough batches to use the requested sessions."""
    groups: dict[str, list[FTPHybridFileUpload]] = defaultdict(list)
    for upload in uploads:
        groups[upload.path.rpartition("/")[0]].append(upload)
    batch_size = max(1, min(_FTP_PUBLISH_BATCH_SIZE, len(uploads) // connections))
    return [
        tuple(group[start : start + batch_size])
        for group in groups.values()
        for start in range(0, len(group), batch_size)
    ]


def _publish_ftp_hybrid_batch(
    uploads: tuple[FTPHybridFileUpload, ...],
    frozen: dict[str, Path],
    stage_root: str,
    transport: FTPTransport,
    progress: ProgressReporter,
    *,
    attempts: int,
    delay: float,
    verify_final: bool,
) -> None:
    """Publish a nonempty same-parent batch and count only verified files.

    Each worker owns its connection and its filenames. Directory snapshots may
    include other workers' changes; only this batch's exact names are checked.
    Failed or ambiguous renames go through the per-file retry/restage contract.
    """
    def publish_one(upload: FTPHybridFileUpload, error: Exception | None = None) -> None:
        """Finish one missing or uncertain file within its original retry budget."""
        _publish_ftp_hybrid_file(
            upload, frozen[upload.path], stage_root, transport, progress,
            attempts=attempts, delay=delay, verify_final=verify_final, first_error=error,
        )
        progress.advance_phase(detail=upload.path)

    if len(uploads) == 1:
        publish_one(uploads[0])
        return

    parent = PurePosixPath(uploads[0].path).parent
    staged_parent = (PurePosixPath(stage_root) / "files" / parent).as_posix()
    names = {PurePosixPath(upload.path).name for upload in uploads}

    def snapshot(directory: str) -> dict[str, RemotePathType]:
        """Read sibling types together, reconnecting if the listing fails."""
        return _retry_ftp_mutation(
            f"inspect {directory}", lambda: transport.child_types(directory, names),
            transport, attempts=attempts, delay=delay,
        )

    transport.refresh_remote_metadata()
    staged = snapshot(staged_parent)
    renamed: list[FTPHybridFileUpload] = []
    for upload in uploads:
        name = PurePosixPath(upload.path).name
        kind = staged.get(name, RemotePathType.MISSING)
        if kind is RemotePathType.MISSING:
            publish_one(upload)
            continue
        if kind is not RemotePathType.FILE:
            raise DeployError(f"FTP Stage is not a regular file for {upload.path}")
        progress.update_phase(detail=f"rename {upload.path}")
        try:
            transport.rename_replace(f"{staged_parent}/{name}", upload.path)
        except Exception as exc:
            # A lost reply proves neither failure nor success, even if a regular
            # file already exists at the destination. Reconcile on a fresh session.
            publish_one(upload, exc)
        else:
            renamed.append(upload)

    if not renamed:
        return
    transport.refresh_remote_metadata()
    staged = snapshot(staged_parent)
    published = snapshot(parent.as_posix())
    for upload in renamed:
        name = PurePosixPath(upload.path).name
        try:
            if name in staged:
                raise DeployError(f"FTP Stage was not consumed for {upload.path}")
            if published.get(name) is not RemotePathType.FILE:
                raise DeployError(f"FTP publish did not leave a regular file at {upload.path}")
            if verify_final:
                _verify_ftp_final(upload, transport, progress)
        except Exception as exc:
            publish_one(upload, exc)
        else:
            progress.advance_phase(detail=upload.path)


def _verify_ftp_final(
    upload: FTPHybridFileUpload, transport: FTPTransport, progress: ProgressReporter,
) -> None:
    """Read back a published file and raise if it differs from the frozen manifest."""
    progress.update_phase(detail=f"final-verify {upload.path}", force=True)
    final = transport.read_file(upload.path, max_bytes=upload.size)
    if len(final) != upload.size or hashlib.sha256(final).hexdigest() != upload.sha256:
        raise DeployError(f"FTP final-path verification mismatch for {upload.path}")


def _publish_ftp_hybrid_file(
    operation: FTPHybridFileUpload,
    local_path: Path,
    stage_root: str,
    transport: FTPTransport,
    progress: ProgressReporter,
    *,
    attempts: int,
    delay: float,
    verify_final: bool = False,
    first_error: Exception | None = None,
) -> None:
    """Rename-replace one stage-verified file; restage with RETR if Stage is gone.

    Content identity is proven on Stage (or restage) via full RETR SHA256.
    By default Publish trusts the probed Rename Replace contract plus Stage
    consumption and a final-path type check. When ``verify_final`` is true, also
    RETR SHA256 the final path. Pending/Ownership metadata still uses
    ``publish_verified_bytes`` (stage + final).
    """

    staged_path = f"{stage_root}/files/{operation.path}"
    upload_attempted = False
    restage_unverified = False

    def action() -> None:
        """Publish one stage-verified file and prove Stage consumption."""

        nonlocal upload_attempted, restage_unverified
        upload_attempted = False
        kind = transport.lstat(staged_path)
        if kind not in {RemotePathType.FILE, RemotePathType.MISSING}:
            raise DeployError(f"FTP Stage is not a regular file for {operation.path}")
        if restage_unverified or kind is RemotePathType.MISSING:
            # Retry/resume path: Stage bytes may be gone; restage and re-verify.
            upload_attempted = True
            # A failed STOR/RETR can leave an unverified regular file in Stage.
            restage_unverified = True
            transport.upload(
                local_path,
                staged_path,
                progress.callback(operation.path, operation.size),
            )
            progress.update_phase(detail=f"verify {operation.path}", force=True)
            staged = transport.read_file(staged_path, max_bytes=operation.size)
            if (
                len(staged) != operation.size
                or hashlib.sha256(staged).hexdigest() != operation.sha256
            ):
                raise DeployError(f"FTP restaged verification mismatch for {operation.path}")
            restage_unverified = False
        progress.update_phase(detail=f"rename {operation.path}", force=True)
        transport.rename_replace(staged_path, operation.path)
        if transport.lstat(staged_path) is not RemotePathType.MISSING:
            raise DeployError(f"FTP Stage was not consumed for {operation.path}")
        if transport.lstat(operation.path) is not RemotePathType.FILE:
            raise DeployError(
                f"FTP publish did not leave a regular file at {operation.path}"
            )
        if verify_final:
            _verify_ftp_final(operation, transport, progress)

    def record_upload_retry() -> None:
        """Close transfer timing only when this publish attempt restaged bytes."""

        if upload_attempted:
            progress.record_retry(operation.path)

    _retry_ftp_mutation(
        operation.path,
        action,
        transport,
        on_retry=record_upload_retry,
        first_error=first_error,
        attempts=attempts,
        delay=delay,
    )


def _retry_ftp_mutation(
    label: str,
    action: Callable[[], _T],
    transport: FTPTransport,
    *,
    on_retry: Callable[[], None] | None = None,
    first_error: Exception | None = None,
    attempts: int,
    delay: float,
) -> _T:
    """Retry one idempotent FTP Hybrid action with a clean listing cache.

    Args:
        label: User-facing operation path.
        action: Idempotent mutation attempt.
        transport: Connected FTP transport whose caches are invalidated on retry.
        on_retry: Optional upload-accounting hook run before the retry delay.
        first_error: Failure of the first attempt already made in a Publish batch.
        attempts: Maximum mutation attempts.
        delay: Retry delay in seconds.

    Returns:
        The result of the successful attempt.
    """

    for attempt in range(1, attempts + 1):
        try:
            if attempt == 1 and first_error is not None:
                raise first_error
            if attempt > 1:
                transport.invalidate_connection()
                _connect_with_retry(transport, attempts=1, delay=0, ensure_root=False)
            return action()
        except Exception as exc:
            if attempt >= attempts:
                raise DeployError(f"{label} failed after {attempts} attempt(s): {exc}") from exc
            print(
                f"Retry {attempt}/{attempts - 1} for {label} after error: {exc}",
                flush=True,
            )
            if on_retry is not None:
                on_retry()
            if delay:
                time.sleep(delay)
    raise ValueError("FTP retry attempts must be positive")


def _ftp_remote_record_hash(
    transport: FTPTransport,
    path: str,
    *,
    max_bytes: int,
) -> str | None:
    """Return SHA256 for one optional typed FTP record without mutating it."""

    kind = transport.lstat(path)
    if kind is RemotePathType.MISSING:
        return None
    if kind is not RemotePathType.FILE:
        raise DeployError(f"FTP Hybrid metadata path is not a file: {path}")
    return hashlib.sha256(transport.read_file(path, max_bytes=max_bytes)).hexdigest()


def execute_recovery_plan(
    plan: ExplicitRecoveryPlan,
    state_store: StateStore,
    transport: Transport,
    *,
    verbose: bool,
) -> None:
    """Execute one explicitly reviewed Recovery without new deployment writes.

    Args:
        plan: Frozen recovery-only plan.
        state_store: Local State store for conservative post-command advancement.
        transport: Connected transport whose facts just passed freshness checks.
        verbose: Whether to print remote command execution context.

    Returns:
        ``None`` after restore or committed command/state/cleanup continuation.
    """

    if isinstance(plan, FTPRecoveryPlan):
        if not isinstance(transport, FTPTransport):
            raise PlanError("FTP Hybrid recovery requires FTPTransport semantics")
        validate_recovery_freshness(plan, transport, state_store)
        pending = plan.pending
        # Frozen Pending State remains authoritative for every independent closeout.
        # Re-saving it makes cross-machine and deleted/stale local recovery converge.
        state_store.save(pending.next_state)
        if pending.phase in {
            FTPPendingPhase.PRUNED,
            FTPPendingPhase.OWNERSHIP_COMMITTED,
        }:
            pending = pending.with_phase(FTPPendingPhase.STATE_COMPLETE)
            _write_ftp_pending(transport, pending)
        try:
            _cleanup_ftp_hybrid_pending(transport, pending)
        except Exception as exc:
            print(
                "WARNING: FTP Hybrid cleanup is pending and requires another "
                f"--recover: {exc}",
                file=sys.stderr,
                flush=True,
            )
        return
    validate_recovery_freshness(plan, transport)
    record = plan.record
    outcome = reconcile_recovery(transport, record)
    if not outcome.ownership_committed:
        print("Hybrid Recovery restored the pre-deployment remote state.")
        return
    current = record
    if outcome.commands_pending:
        _execute_remote_commands(
            plan.target,
            plan.target.after_deploy,
            transport,
            verbose=verbose,
        )
        current = current.with_phase(RecoveryPhase.COMMANDS_COMPLETE)
        write_recovery(transport, current)
    if outcome.state_pending:
        # Recovery records from v1.4.0 do not contain the original output hashes.
        # Advancing with an empty output manifest is conservative: the next normal
        # deployment re-uploads current outputs instead of trusting unknown hashes.
        # The commit must come from committed Remote Ownership rather than today's
        # HEAD, otherwise commits created after the interruption could be skipped.
        if plan.ownership is None:
            raise PlanError("committed hybrid recovery lacks Remote Ownership")
        state_store.save(
            new_state(
                plan.target.name,
                plan.target_fingerprint,
                plan.ownership.last_commit,
                {},
            )
        )
        current = current.with_phase(RecoveryPhase.STATE_COMPLETE)
        write_recovery(transport, current)
    try:
        cleanup_committed_recovery(transport, current)
    except Exception as exc:
        print(
            f"WARNING: hybrid cleanup is pending and requires another --recover: {exc}",
            file=sys.stderr,
            flush=True,
        )


def _backup_current(
    transport: Transport,
    name: str,
    backup_root: str,
    expected_type: RemotePathType,
) -> None:
    """Move one path only when its current type equals the approved plan.

    Args:
        transport: Connected SFTP adapter.
        name: Direct Hybrid path about to be replaced or removed.
        backup_root: Deployment-owned Backup directory.
        expected_type: Exact type frozen in the reviewed Remote Plan.

    Returns:
        ``None`` after absence is reconfirmed or the expected path is backed up.
    """

    kind = transport.lstat(name)
    if kind is not expected_type:
        raise StaleRemotePlanError(
            f"remote path type changed before Hybrid swap: {name!r} "
            f"({expected_type.value} -> {kind.value})"
        )
    if expected_type is RemotePathType.MISSING:
        return
    if expected_type in {RemotePathType.SYMLINK, RemotePathType.OTHER}:
        raise DeployError(
            f"refusing to replace unsupported remote type {expected_type.value}: {name}"
        )
    destination = f"{backup_root}/{name}"
    if transport.lstat(destination) is not RemotePathType.MISSING:
        raise DeployError(f"hybrid backup destination already exists: {destination}")
    transport.rename_path(name, destination)


def _publish_staged(
    transport: Transport,
    staged_path: str,
    final_path: str,
    expected_type: RemotePathType,
) -> None:
    """Publish Stage with a fail-closed no-overwrite Missing-path contract.

    Args:
        transport: Connected SFTP adapter.
        staged_path: Deployment-owned staged file or directory.
        final_path: Reviewed direct Hybrid destination.
        expected_type: Destination type approved by the Remote Plan.

    Returns:
        ``None`` after the transport's no-overwrite rename succeeds.
    """

    try:
        transport.rename_path(staged_path, final_path)
    except DeployError as exc:
        if (
            expected_type is RemotePathType.MISSING
            and transport.lstat(staged_path) is not RemotePathType.MISSING
            and transport.lstat(final_path) is not RemotePathType.MISSING
        ):
            raise StaleRemotePlanError(
                f"remote path appeared during no-overwrite Hybrid publish: {final_path!r}"
            ) from exc
        raise


def _upload_with_retry(
    local_path: Path,
    remote_path: str,
    transport: Transport,
    progress: ProgressReporter,
    *,
    display_path: str | None = None,
    attempts: int,
    delay: float,
) -> None:
    """Retry one idempotent Hybrid upload without rebuilding local bytes.

    Args:
        local_path: Frozen bytes to upload.
        remote_path: Internal or final transport destination.
        transport: Connected upload transport.
        progress: Deployment-scoped transfer reporter.
        display_path: Optional logical final path hiding an internal Stage path.
        attempts: Maximum physical upload attempts.
        delay: Retry delay in seconds.

    Returns:
        ``None`` after one successful upload.
    """

    logical_path = display_path or remote_path

    for attempt in range(1, attempts + 1):
        try:
            if attempt > 1:
                transport.invalidate_connection()
                _connect_with_retry(transport, attempts=1, delay=0)
            transport.upload(
                local_path,
                remote_path,
                progress.callback(logical_path, local_path.stat().st_size),
            )
            return
        except Exception as exc:
            if attempt >= attempts:
                raise DeployError(
                    f"{remote_path} failed after {attempts} attempt(s): {exc}"
                ) from exc
            print(
                f"Retry {attempt}/{attempts - 1} for {remote_path} after error: {exc}",
                flush=True,
            )
            progress.record_retry(logical_path)
            if delay:
                time.sleep(delay)


def _execute_after_deploy(
    plan: DeploymentPlan,
    transport: Transport,
    *,
    verbose: bool,
) -> None:
    """Run reviewed commands once, without retry, before committing State.

    Args:
        plan: Frozen plan containing validated commands and working directory.
        transport: Still-connected SFTP transport used for file operations.
        verbose: Whether to print non-secret execution context.

    Returns:
        ``None`` only after every configured command exits successfully.
    """

    _execute_remote_commands(
        plan.target,
        plan.target.after_deploy,
        transport,
        verbose=verbose,
    )


def _execute_remote_commands(
    target: TargetConfig,
    commands: tuple[str, ...],
    transport: Transport,
    *,
    verbose: bool,
) -> None:
    """Execute one frozen command contract through a connected transport.

    Args:
        target: Frozen endpoint, root, and command timeout.
        commands: Exact reviewed command sequence.
        transport: Connected SFTP transport.
        verbose: Whether to print endpoint execution context.

    Returns:
        ``None`` only after all commands exit successfully.
    """

    for index, command in enumerate(commands, start=1):
        marker = f"[{index}/{len(commands)}]"
        print(f"REMOTE {marker} {command}", flush=True)
        if verbose:
            endpoint = (
                f"{target.username or ''}@{target.host or target.ssh_host_alias}:"
                f"{target.port}"
            )
            print(
                f"REMOTE CONTEXT {marker} endpoint={endpoint} "
                f"cwd={target.remote_root} timeout={target.command_timeout}",
                flush=True,
            )
        try:
            transport.run_command(
                command,
                cwd=target.remote_root,
                timeout=target.command_timeout,
            )
        except Exception as exc:
            print(f"REMOTE FAILED {marker} {exc}", file=sys.stderr, flush=True)
            raise
        print(f"REMOTE OK {marker}", flush=True)


def _connect_with_retry(
    transport: Transport,
    *,
    attempts: int,
    delay: float,
    ensure_root: bool = True,
) -> None:
    """Connect and optionally ensure the remote root with retry policy.

    Args:
        transport: Adapter to connect or reconnect.
        attempts: Maximum connection attempts.
        delay: Delay between failed attempts in seconds.
        ensure_root: Whether this post-confirmation call may create the root.

    Returns:
        ``None`` after connection and any requested root creation succeeds.
    """

    for attempt in range(1, attempts + 1):
        try:
            transport.connect()
            if ensure_root:
                transport.ensure_root()
            return
        except Exception as exc:
            transport.invalidate_connection()
            if attempt >= attempts:
                raise DeployError(
                    f"remote connection failed after {attempts} attempt(s): {exc}"
                ) from exc
            print(
                f"Retry {attempt}/{attempts - 1} for remote connection after error: {exc}",
                flush=True,
            )
            if delay:
                time.sleep(delay)


def freeze_uploads(
    plan: DeploymentPlan,
    repository: GitRepository,
    staging: Path,
) -> dict[str, Path]:
    """Materialize exact source blobs and verified outputs before connecting."""

    frozen: dict[str, Path] = {}
    for operation in plan.operations:
        if not isinstance(operation, UploadOperation):
            continue
        destination = _staging_path(staging, operation.remote_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if operation.origin == "source":
            if not operation.git_path:
                raise PlanError(
                    f"source upload lacks a Git path: {operation.remote_path}"
                )
            repository.export_file(plan.head, operation.git_path, destination)
            if operation.sha256 is not None:
                if operation.size is None:
                    raise PlanError(
                        f"source content identity is incomplete: {operation.git_path}"
                    )
                actual = hash_file(destination)
                if actual != ManifestEntry(operation.sha256, operation.size):
                    raise PlanError(
                        "source content does not match the frozen plan: "
                        f"{operation.git_path}"
                    )
        else:
            if operation.local_path is None:
                raise PlanError(
                    f"output upload lacks a local path: {operation.remote_path}"
                )
            try:
                shutil.copyfile(operation.local_path, destination)
            except OSError as exc:
                raise PlanError(
                    f"cannot freeze output {operation.local_path}: {exc}"
                ) from exc
            expected = plan.output_manifest.get(operation.remote_path)
            actual = hash_file(destination)
            if expected is None or actual != expected:
                raise PlanError(
                    f"output changed while the deployment plan was being frozen: {operation.local_path}"
                )
        frozen[operation.remote_path] = destination
    if plan.hybrid is not None:
        for item in plan.hybrid.local.root_files:
            _freeze_hybrid_file(item.name, item.local_path, item.entry, staging, frozen)
        for directory in plan.hybrid.local.directories:
            for relative, scanned in directory.files.items():
                remote = (PurePosixPath(directory.name) / relative).as_posix()
                _freeze_hybrid_file(
                    remote,
                    scanned.local_path,
                    scanned.entry,
                    staging,
                    frozen,
                )
    return frozen


def estimate_frozen_bytes(plan: DeploymentPlan, repository: GitRepository) -> int:
    """Estimate exact temporary storage needed by all planned uploads.

    Args:
        plan: Deployment operations whose upload bytes will be frozen.
        repository: Git reader used to size committed source blobs.

    Returns:
        Total bytes required, excluding small filesystem metadata overhead.
    """

    total = 0
    for operation in plan.operations:
        if not isinstance(operation, UploadOperation):
            continue
        if operation.origin == "source":
            if not operation.git_path:
                raise PlanError(f"source upload lacks a Git path: {operation.remote_path}")
            total += (
                operation.size
                if operation.size is not None
                else repository.blob_size(plan.head, operation.git_path)
            )
        elif operation.size is not None:
            total += operation.size
        elif operation.local_path is not None:
            total += operation.local_path.stat().st_size
    if plan.hybrid is not None:
        total += sum(item.entry.size for item in plan.hybrid.local.root_files)
        total += sum(item.total_size for item in plan.hybrid.local.directories)
    return total


def _staging_path(staging: Path, remote_path: str) -> Path:
    """Map a remote POSIX name to an opaque, portable local staging filename.

    Remote paths may contain Windows device names, colons, or case-distinct
    siblings. Never interpret them as local paths or collapse frozen content.
    """

    return staging / (hashlib.sha256(remote_path.encode("utf-8")).hexdigest() + ".blob")


def _freeze_hybrid_file(
    remote_path: str,
    local_path: Path,
    expected: ManifestEntry,
    staging: Path,
    frozen: dict[str, Path],
) -> None:
    """Copy and hash-verify one Hybrid byte source before remote preflight.

    Args:
        remote_path: Final relative path used as the frozen lookup key.
        local_path: Scanned aggregation file.
        expected: Immutable ``ManifestEntry`` captured during local planning.
        staging: Private local freeze root.
        frozen: Mutable frozen-path result map.

    Returns:
        ``None`` after verified bytes are bound to ``remote_path``.
    """

    destination = _staging_path(staging, remote_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(local_path, destination)
    except OSError as exc:
        raise PlanError(f"cannot freeze hybrid output {local_path}: {exc}") from exc
    if hash_file(destination) != expected:
        raise PlanError(f"hybrid output changed while being frozen: {local_path}")
    frozen[remote_path] = destination


def _execute_with_retry(
    operation: Operation,
    frozen: dict[str, Path],
    transport: Transport,
    progress: ProgressReporter,
    *,
    attempts: int,
    delay: float,
) -> None:
    """Retry one idempotent remote operation without rerunning the build."""

    for attempt in range(1, attempts + 1):
        try:
            if attempt > 1:
                transport.invalidate_connection()
                _connect_with_retry(transport, attempts=1, delay=0)
            if isinstance(operation, UploadOperation):
                local = frozen[operation.remote_path]
                transport.upload(
                    local,
                    operation.remote_path,
                    progress.callback(operation.remote_path, local.stat().st_size),
                    executable=operation.executable,
                )
            else:
                transport.delete(operation.remote_path)
                print(f"DELETE {operation.remote_path}")
            return
        except Exception as exc:
            if attempt >= attempts:
                raise DeployError(
                    f"{operation.remote_path} failed after {attempts} attempt(s): {exc}"
                ) from exc
            print(
                f"Retry {attempt}/{attempts - 1} for {operation.remote_path} after error: {exc}",
                flush=True,
            )
            if isinstance(operation, UploadOperation):
                progress.record_retry(operation.remote_path)
            if delay:
                time.sleep(delay)
