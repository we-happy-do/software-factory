"""Cross-process exclusion for heavy operations in a resource group."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from typing import Any

from factory.phase_locks import (
    PhaseLockManager,
    _probe_lock_file,
    _read_metadata_fd,
    _record_holders,
    _require_positive_int,
    _try_lock_fd,
    _utc_now_iso,
    _write_metadata_fd,
)
from factory.repo_identity import repo_identity_lock_key


def _group_metadata(meta: dict[str, Any]) -> dict[str, Any]:
    meta["kind"] = "group_lock"
    if not isinstance(meta.get("run_id"), str) or not meta["run_id"].strip():
        meta["run_id"] = "unknown"
    return meta


def probe_operation_locks(mgr: PhaseLockManager) -> list[dict[str, Any]]:
    """Only a contended flock is evidence of a live holder."""
    active = []
    for path in sorted(mgr.lock_dir.glob("group-*.lock")):
        meta = _probe_lock_file(path)
        if meta is not None:
            active.append(_group_metadata(meta))
    return active


@contextmanager
def acquire_operation(
    mgr: PhaseLockManager,
    *,
    group: str,
    operation: str,
    run_id: str,
    repo_name: str,
    repo_identity: str,
    max_slots: int,
    on_wait: Callable[[str, list[str]], None],
    sleep_fn: Callable[[float], None],
) -> Iterator[tuple[int, ...]]:
    """Borrow FDs for one operation. Close only, so child duplicates retain the locks."""
    if operation not in ("workspace_setup", "verify", "ui_evidence"):
        raise ValueError(f"unknown operation: {operation}")
    limit = _require_positive_int(max_slots, "max_slots")
    mgr.lock_dir.mkdir(parents=True, exist_ok=True)
    path = mgr.lock_dir / f"group-{repo_identity_lock_key(group)}.lock"
    while True:
        with ExitStack() as stack:
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            stack.callback(os.close, fd)
            if not _try_lock_fd(fd):
                kind = "WAITING_GROUP_LOCK"
                metas = [_group_metadata(_read_metadata_fd(fd))]
            else:
                _write_metadata_fd(fd, {
                    "kind": "group_lock",
                    "group": group,
                    "operation": operation,
                    "run_id": run_id,
                    "repo_name": repo_name,
                    "pid": os.getpid(),
                    "started_at": _utc_now_iso(),
                })
                if operation != "verify":
                    yield (fd,)
                    return
                _, slot_fd, metas = mgr._try_claim_verify_slot(
                    limit, run_id=run_id, repo_name=repo_name, repo_identity=repo_identity,
                )
                if slot_fd is not None:
                    stack.callback(os.close, slot_fd)
                    yield fd, slot_fd
                    return
                kind = "WAITING_VERIFY_SLOT"
        on_wait(kind, _record_holders([], metas))
        sleep_fn(0.25)
