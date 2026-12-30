"""Disposable worker observations. Never used as scheduling or ownership authority."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory.context_pack import stage_config_key
from factory.execution import Observation, describe_execution
from factory.models import AgentStatus, RunState
from factory.runner import paseo_payloads as payloads
from factory.store import RunStore

_COMMANDS = {"verify", "ui_evidence", "gates", "comments"}


def _process(pid: int) -> dict[str, Any]:
    if type(pid) is not int or pid <= 0:
        raise ValueError("invalid pid")
    stat = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
    if stat[0] in (b"Z", b"X", b"x"):
        raise ValueError("process exited")
    return {"pid": pid, "starttime": int(stat[19]),
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}


def _worker(store: RunStore, pid: int, dir_fd: int | None = None) -> dict[str, Any]:
    identity = _process(pid)
    lock = store.lock_path.stat() if dir_fd is None else os.stat(
        "worker.lock", dir_fd=dir_fd, follow_symlinks=False)
    if not stat.S_ISREG(lock.st_mode):
        raise ValueError("invalid worker lock")
    key = f"{os.major(lock.st_dev):02x}:{os.minor(lock.st_dev):02x}:{lock.st_ino}"
    # A stale PID in worker.lock and an unrelated lock holder cannot prove ownership.
    with Path("/proc/locks").open() as locks:
        if not any(line.split()[1:6] == ["FLOCK", "ADVISORY", "WRITE", str(pid), key] for line in locks):
            raise ValueError("worker lock not held")
    return dict(identity, lock=key, generation=lock.st_ctime_ns)


def _scope(st: RunState) -> dict[str, Any]:
    cp = st.ui_checkpoint or {}
    refs = [ref.to_dict() if ref else None for ref in (st.active_agent, st.pending_dispatch, st.paseo_workspace)]
    return dict(
        run=st.run_id, repo=st.repo_name, state=st.state, history=len(st.history),
        step=st.verify_substep, origin=st.reverify_origin, head=st.head_sha, pr=st.pr_number,
        wait=st.phase_wait.kind if st.phase_wait else None,
        ui={k: cp.get(k) for k in ("run_id", "stage", "origin", "cycle", "phase", "sequence", "closed", "head_sha")},
        reference=hashlib.sha256(json.dumps([refs, st.origin_agent_id], sort_keys=True).encode()).hexdigest(),
    )


def _metadata(st: RunState, inspected: AgentStatus | None) -> dict[str, str | None]:
    # Only use the reconciled inspection already obtained by dispatch. Never store raw payloads.
    active, binding = st.active_agent, st.paseo_workspace
    if (not inspected or not active or not binding or not binding.server_id
            or binding.phase != "bound" or binding.run_id != st.run_id or binding.error
            or not binding.workspace_id or binding.receipt_id != binding.workspace_id
            or binding.path != st.worktree_path or binding.agent_ids.count(active.agent_id) != 1
            or not active.dispatch_token or not inspected.observed_at):
        return {}
    raw = inspected.raw
    labels = payloads.field_value(raw, "Labels", "labels")
    if (payloads.server_identity(raw) != binding.server_id
            or payloads.field_value(raw, "Id", "id", "AgentId", "agentId", "agent_id") != active.agent_id
            or payloads.field_value(raw, "Cwd", "cwd") != binding.path
            or payloads.field_value(raw, "WorkspaceId", "workspaceId", "workspace_id") != binding.workspace_id
            or not isinstance(labels, dict) or labels.get("factory_dispatch") != active.dispatch_token
            or labels.get("factory_stage") != stage_config_key(active.state, active.substep)
            or labels.get("factory_run") != st.run_id or labels.get("factory_round") != str(active.round_num)
            or not payloads.active_inspection(raw, inspected.status)):
        return {}
    return {"parent": payloads.native_parent(raw, st.origin_agent_id), "title": payloads.native_title(raw)}


class ExecutionProbe:
    def __init__(self, store: RunStore):
        self.store = store
        self.path = store.run_dir / "execution.json"

        self.observer: Callable[[RunState, Observation], None] | None = None
        self.invalidate: Callable[[], None] | None = None

    def notify(self, st: RunState) -> None:
        if self.observer:
            with suppress(Exception):
                self.observer(st, read_observation(self.store, st))

    def clear(self) -> None:
        if self.invalidate:
            with suppress(Exception):
                self.invalidate()
        with suppress(OSError):
            self.path.unlink(missing_ok=True)

    def record(self, st: RunState, action: str, *, pid: int | None = None,
               inspected: AgentStatus | None = None, observed_at: str | None = None) -> None:
        try:
            stamp = observed_at or (inspected and inspected.observed_at) or datetime.now(timezone.utc).isoformat()
            if action == "agent" and (not inspected or not st.active_agent
                                      or inspected.agent_id != st.active_agent.agent_id):
                raise ValueError("unmatched agent")
            child = _process(pid) if pid is not None else None
            if action in _COMMANDS and not child:
                raise ValueError("missing child")
            self.store.write_json_atomic(self.path, dict(
                scope=_scope(st), action=action, metadata=_metadata(st, inspected), worker=_worker(self.store, os.getpid()),
                child=child, status=inspected.status if inspected else None, observed_at=stamp,
            ))
            self.notify(st)
        except Exception:
            self.clear()


def read_observation(store: RunStore, st: RunState, *, dir_fd: int | None = None,
                     data: dict | None = None) -> Observation:
    try:
        if dir_fd is None:
            exec_path = store.run_dir / "execution.json"
            if exec_path.is_symlink():
                return Observation()
            data = RunStore.read_json_strict(exec_path)
        if not data:
            return Observation()
        if data["scope"] != _scope(st):
            return Observation()
        action, status, worker, child = data["action"], data["status"], data["worker"], data["child"]
        if not isinstance(action, str) or (status is not None and not isinstance(status, str)):
            return Observation()
        stamp = datetime.fromisoformat(data["observed_at"])
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        fresh = age >= 0 and (action not in {"agent", "ci_pending"} or age <= 15)
        if action in _COMMANDS or child is not None:
            fresh = fresh and child == _process(child["pid"])
        live = worker == _worker(store, worker["pid"], dir_fd)
        obs = Observation(worker="alive" if live else None, action=action, agent_status=status,
                          fresh=fresh, consistent=True, observed_at=stamp.isoformat())
        if describe_execution(st, obs).agent_id:
            metadata = data.get("metadata", {})
            parent = metadata.get("parent")
            if parent in ("verified", "unknown", "conflict"):
                return replace(obs, parent=parent, agent_name=payloads.native_title(metadata))
        return obs
    except Exception:
        return Observation()


@contextmanager
def operation(
    probe: ExecutionProbe | None, st: RunState, action: str, *, observed_at: str | None = None,
) -> Iterator[None]:
    if probe:
        probe.record(st, action, observed_at=observed_at)
    try:
        yield
    finally:
        if probe:
            probe.clear()
