"""Committed PRUNED recovery and frozen-output safety tests."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any, cast

import pytest

import git_deploy.deployer as deployer_module
from git_deploy.config import TargetConfig
from git_deploy.deployer import execute_recovery_plan
from git_deploy.errors import PlanError
from git_deploy.ftp_hybrid import (
    FTP_PENDING_SCHEMA,
    FTPHybridPending,
    FTPPendingPhase,
    is_committed_pruned,
    pending_local_manifest_hash,
    pending_stage_root,
)
from git_deploy.hybrid import HybridOwnership
from git_deploy.manifest import ManifestEntry, StateStore, TargetState
from git_deploy.planner import (
    FTPRecoveryPlan,
    _remote_hybrid_manifest,
    _scan_ftp_recovery_structure,
    _validate_ftp_recovery_outputs,
)
from git_deploy.transports.base import RemotePathType
from git_deploy.transports.ftp import FTPRemoteEntry, FTPTransport


def _target() -> TargetConfig:
    """Return one deterministic FTP target."""

    return TargetConfig(
        "dev",
        "ftp",
        "ftp.example.invalid",
        "deploy",
        PurePosixPath("/root"),
        21,
        password_env="FTP_PASSWORD",
    )


def _entry(data: bytes) -> ManifestEntry:
    """Return the size/SHA256 identity for one frozen output."""

    return ManifestEntry(hashlib.sha256(data).hexdigest(), len(data))


def _pending(
    *,
    phase: FTPPendingPhase = FTPPendingPhase.PRUNED,
    schema: int = FTP_PENDING_SCHEMA,
) -> FTPHybridPending:
    """Return one valid marker for the deterministic target."""

    target = _target()
    outputs = {
        "index.html": _entry(b"index"),
        "assets/app.js": _entry(b"app"),
    }
    state = TargetState(1, target.name, target.fingerprint, "head", 1, outputs)
    return FTPHybridPending(
        schema,
        "github.com/acme/project",
        "frontend-root",
        ".",
        target.fingerprint,
        "a" * 32,
        phase,
        "1" * 64,
        "2" * 64,
        "3" * 64,
        "head",
        state,
        1,
        "4" * 64 if schema == FTP_PENDING_SCHEMA else None,
        "5" * 64 if schema == FTP_PENDING_SCHEMA else None,
    )


class FrozenOutputTransport:
    """Expose one in-memory managed Hybrid tree for read-only validation."""

    def __init__(self) -> None:
        """Seed exact root and Mirror file bytes."""

        self.files = {
            "index.html": b"index",
            "assets/app.js": b"app",
        }
        self.directories = {"assets", "assets/empty"}

    def lstat(self, remote_path: str) -> RemotePathType:
        """Return the synthetic path type."""

        if remote_path in self.directories:
            return RemotePathType.DIRECTORY
        if remote_path in self.files:
            return RemotePathType.FILE
        return RemotePathType.MISSING

    def list_directory_typed(
        self,
        remote_path: str,
        *,
        allow_case_collisions: bool = False,
    ) -> tuple[FTPRemoteEntry, ...]:
        """List one level below a managed directory."""

        del allow_case_collisions
        prefix = f"{remote_path}/"
        children: dict[str, RemotePathType] = {}
        for path in self.directories:
            if path.startswith(prefix) and "/" not in path[len(prefix) :]:
                children[path[len(prefix) :]] = RemotePathType.DIRECTORY
        for path in self.files:
            if path.startswith(prefix) and "/" not in path[len(prefix) :]:
                children[path[len(prefix) :]] = RemotePathType.FILE
        return tuple(
            FTPRemoteEntry(name, kind, None, None)
            for name, kind in sorted(children.items())
        )

    def read_file(
        self,
        remote_path: str,
        *,
        max_bytes: int,
        allow_case_collisions: bool = False,
    ) -> bytes:
        """Return bounded synthetic bytes."""

        del allow_case_collisions
        data = self.files[remote_path]
        if len(data) > max_bytes:
            raise PlanError("synthetic file exceeds bound")
        return data

    def hash_file(
        self,
        remote_path: str,
        *,
        max_bytes: int | None = None,
    ) -> ManifestEntry:
        """Return streamed-equivalent identity with the optional hard bound."""

        data = self.files[remote_path]
        if max_bytes is not None and len(data) > max_bytes:
            raise PlanError("synthetic file exceeds bound")
        return ManifestEntry(hashlib.sha256(data).hexdigest(), len(data))


def test_is_committed_pruned_requires_unambiguous_schema_two_next_ownership() -> None:
    """Only Schema 2 PRUNED with distinct previous/next and next bytes passes."""

    pending = _pending()
    assert is_committed_pruned(pending, "2" * 64)
    assert not is_committed_pruned(pending, "1" * 64)
    assert not is_committed_pruned(pending.with_phase(FTPPendingPhase.STATE_COMPLETE), "2" * 64)
    assert not is_committed_pruned(_pending(schema=1), "2" * 64)
    ambiguous = FTPHybridPending(
        pending.schema,
        pending.project_id,
        pending.mapping,
        pending.remote,
        pending.target_fingerprint,
        pending.deployment_id,
        pending.phase,
        "2" * 64,
        "2" * 64,
        pending.local_manifest_hash,
        pending.head,
        pending.next_state,
        pending.created_at,
        pending.non_hybrid_plan_hash,
        pending.previous_state_hash,
    )
    assert not is_committed_pruned(ambiguous, "2" * 64)


def test_pending_stage_root_rejects_non_tool_generated_ids() -> None:
    """Explicit recovery cannot traverse through a crafted Stage id."""

    pending = _pending()
    assert pending_stage_root(pending).endswith(f"/{'a' * 32}")
    for unsafe in ("../outside", "A" * 32, "a" * 31, "a" * 33):
        forged = FTPHybridPending(
            pending.schema,
            pending.project_id,
            pending.mapping,
            pending.remote,
            pending.target_fingerprint,
            unsafe,
            pending.phase,
            pending.previous_ownership_hash,
            pending.next_ownership_hash,
            pending.local_manifest_hash,
            pending.head,
            pending.next_state,
            pending.created_at,
            pending.non_hybrid_plan_hash,
            pending.previous_state_hash,
        )
        with pytest.raises(PlanError, match="safe tool-generated Stage id"):
            pending_stage_root(forged)


def test_frozen_outputs_verify_complete_modern_mirror_and_hashes() -> None:
    """Modern State paths must match the full Mirror tree and every byte hash."""

    pending = _pending()
    ownership = HybridOwnership(
        1,
        pending.project_id,
        pending.mapping,
        pending.remote,
        ("assets",),
        ("index.html",),
        pending.head,
        1,
    )
    transport = FrozenOutputTransport()
    trees = _scan_ftp_recovery_structure(cast(Any, transport), pending, ownership)
    remote_manifest = _remote_hybrid_manifest(
        cast(Any, transport),
        pending,
        ownership,
        trees,
    )
    pending = replace(
        pending,
        local_manifest_hash=pending_local_manifest_hash(
            remote_manifest,
            pending.next_state.outputs,
        ),
    )
    _validate_ftp_recovery_outputs(cast(Any, transport), pending, ownership)

    transport.files["assets/app.js"] = b"bad"
    with pytest.raises(PlanError, match="frozen output changed after PRUNED"):
        _validate_ftp_recovery_outputs(cast(Any, transport), pending, ownership)


def test_legacy_schema_two_mirror_manifest_is_not_assumed_complete() -> None:
    """Old markers without Mirror keys still validate from Next Ownership paths."""

    pending = _pending()
    legacy_state = TargetState(
        pending.next_state.schema,
        pending.next_state.target,
        pending.next_state.target_fingerprint,
        pending.next_state.last_commit,
        pending.next_state.deployed_at,
        {"index.html": pending.next_state.outputs["index.html"]},
    )
    legacy = FTPHybridPending(
        pending.schema,
        pending.project_id,
        pending.mapping,
        pending.remote,
        pending.target_fingerprint,
        pending.deployment_id,
        pending.phase,
        pending.previous_ownership_hash,
        pending.next_ownership_hash,
        pending.local_manifest_hash,
        pending.head,
        legacy_state,
        pending.created_at,
        pending.non_hybrid_plan_hash,
        pending.previous_state_hash,
    )
    ownership = HybridOwnership(
        1,
        pending.project_id,
        pending.mapping,
        pending.remote,
        ("assets",),
        ("index.html",),
        pending.head,
        1,
    )
    transport = FrozenOutputTransport()
    trees = _scan_ftp_recovery_structure(cast(Any, transport), legacy, ownership)
    remote_manifest = _remote_hybrid_manifest(
        cast(Any, transport),
        legacy,
        ownership,
        trees,
    )
    legacy = replace(
        legacy,
        local_manifest_hash=pending_local_manifest_hash(
            remote_manifest,
            legacy.next_state.outputs,
        ),
    )
    _validate_ftp_recovery_outputs(cast(Any, transport), legacy, ownership)
    transport.files["assets/legacy-only.js"] = b"legacy"
    with pytest.raises(PlanError, match="does not match the frozen Pending"):
        _validate_ftp_recovery_outputs(cast(Any, transport), legacy, ownership)


def test_incremental_html_is_retr_verified_against_frozen_bytes() -> None:
    """Non-Hybrid frozen outputs are content-checked instead of hash-reused."""

    pending = _pending()
    html = b"<html>v1</html>"
    state = replace(
        pending.next_state,
        outputs={
            **pending.next_state.outputs,
            "public/index.html": _entry(html),
        },
    )
    pending = replace(pending, next_state=state)
    ownership = HybridOwnership(
        1,
        pending.project_id,
        pending.mapping,
        pending.remote,
        ("assets",),
        ("index.html",),
        pending.head,
        1,
    )
    transport = FrozenOutputTransport()
    transport.files["public/index.html"] = html
    trees = _scan_ftp_recovery_structure(cast(Any, transport), pending, ownership)
    remote_manifest = _remote_hybrid_manifest(
        cast(Any, transport), pending, ownership, trees
    )
    pending = replace(
        pending,
        local_manifest_hash=pending_local_manifest_hash(remote_manifest, state.outputs),
    )
    _validate_ftp_recovery_outputs(cast(Any, transport), pending, ownership)

    transport.files["public/index.html"] = b"<html>v2</html>"
    with pytest.raises(PlanError, match="frozen output changed after PRUNED"):
        _validate_ftp_recovery_outputs(cast(Any, transport), pending, ownership)


def test_pruned_explicit_recovery_saves_frozen_state_then_advances(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PRUNED uses existing State and Pending phases and performs no business write."""

    pending = _pending()
    plan = FTPRecoveryPlan(
        _target(),
        pending.target_fingerprint,
        pending.project_id,
        pending.mapping,
        pending.remote,
        pending.next_ownership_hash,
        pending,
    )
    store = StateStore(tmp_path)
    transport = FTPTransport(_target())
    written: list[FTPHybridPending] = []
    cleaned: list[FTPHybridPending] = []
    monkeypatch.setattr("git_deploy.deployer.validate_recovery_freshness", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        deployer_module,
        "_write_ftp_pending",
        lambda _transport, record: written.append(record),
    )
    monkeypatch.setattr(
        deployer_module,
        "_cleanup_ftp_hybrid_pending",
        lambda _transport, record: cleaned.append(record),
    )

    execute_recovery_plan(plan, store, transport, verbose=False)

    assert store.load("dev") == pending.next_state
    assert written == [pending.with_phase(FTPPendingPhase.STATE_COMPLETE)]
    assert cleaned == [pending.with_phase(FTPPendingPhase.STATE_COMPLETE)]
