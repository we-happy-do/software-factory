"""Terminal delivery and independently retryable Paseo / Git cleanup."""

from __future__ import annotations

import contextlib
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

from factory import git_ops, repo_registry, watchdog
from factory.engine_concurrency import finalize_interrupted_phase_wait
from factory.engine_dispatch import _check_inspection, _reconcile, _utc_now_iso
from factory.engine_helpers import slugify_run_id
from factory.engine_workspace import _checkout, _project, verify_binding
from factory.machine import on_aborted
from factory.models import IntakeSpec, RepoConfig, RunState
from factory.paseo_locks import exclusive_lock
from factory.repo_identity import WorktreeOwner, cleanup_fingerprint
from factory.runner import AgentRunner
from factory.runner.paseo import PaseoRunner
from factory.runner.paseo_payloads import Agent
from factory.states import TERMINAL_STATES, State
from factory.store import RunStore

_SETTLED = {"idle", "closed", "error"}
_REQUEST = "abort-request.json"


def load_run_repo_config(intake: IntakeSpec, config_path: Path | None) -> RepoConfig:
    try:
        cfg = repo_registry.load_repo_config(
            intake.target_repo.root or intake.target_repo.name, user_config_path=config_path
        )
    except repo_registry.ConfigError:
        cfg = repo_registry.load_repo_config(intake.target_repo.name, user_config_path=config_path)
    if intake.target_repo.base_branch:
        cfg.base_branch = intake.target_repo.base_branch
    return cfg


def _inventory(state: RunState, runner: PaseoRunner) -> list[Agent]:
    binding = state.paseo_workspace
    return sorted(
        (
            a
            for a in runner.list_agents()
            if a.id in binding.agent_ids
            or a.workspace_id == binding.workspace_id
            or Path(a.cwd).resolve().is_relative_to(binding.path)
        ),
        key=lambda a: a.id,
    )


def _check_activity(agent: Agent, raw: dict[str, Any], *, archived: bool, attention: bool) -> None:
    # An individual stage may already be archived before its workspace.
    closed = bool(agent.archived_at)
    expected = {
        "id": agent.id,
        "agentId": agent.id,
        "workspaceId": agent.workspace_id,
        "cwd": agent.cwd,
        "status": agent.status,
        "background": False,
        "pendingPermissions": [],
        "archived": closed,
        "archivedAt": agent.archived_at,
        "waitingOn": agent.waiting_on,
        "backgroundWork": agent.background_work,
    }
    for key, value in raw.items():
        field = key[:1].lower() + key[1:]
        if field in expected and (
            type(value) is not type(expected[field]) or value != expected[field]
        ):
            raise ValueError("Conflicting inspection evidence")
    if agent.background_work is not None:
        if (
            not agent.background_work
            or any(agent.background_work.values())
            or agent.waiting_on != 0
        ):
            raise ValueError("Unsafe activity counters")
        if not attention:
            return
    # Paseo 0.23 omits zero background work and, once archived, the waiting count.
    if (
        not {"PendingPermissions", "Archived", "ArchivedAt"} <= raw.keys()
        or (archived and not closed)
        or agent.status != ("closed" if closed else "idle")
        or agent.waiting_on != (None if closed else 0)
    ):
        raise ValueError("Incomplete activity evidence")


def _members(state: RunState, runner: PaseoRunner, *, attention: bool = False) -> list[Agent]:
    binding = state.paseo_workspace
    expected = set(binding.agent_ids)
    seen = set()
    members = _inventory(state, runner)
    if attention and not members:
        raise ValueError("Unexplained workspace attention")
    for agent in members:
        if (
            agent.id not in expected
            or agent.id in seen
            or agent.workspace_id != binding.workspace_id
            or agent.cwd != binding.path
            or agent.labels.get("factory_run") != state.run_id
            or not agent.labels.get("factory_dispatch")
            or agent.background
            or agent.status.lower() not in _SETTLED
        ):
            raise ValueError("Unsafe workspace member")
        inspected = runner.inspect(agent.id)
        _check_inspection(state, inspected, agent.id, agent.labels)
        if inspected.status.lower() != agent.status.lower():
            raise ValueError("Agent status changed")
        _check_activity(
            agent, inspected.raw, archived=binding.archive_status == "archived", attention=attention
        )
        seen.add(agent.id)
    if seen != expected or len(seen) != len(binding.agent_ids):
        raise ValueError("Incomplete membership")
    return members


def _stop_owned(state: RunState, cfg: RepoConfig, runner: AgentRunner) -> None:
    if not state.active_agent and not state.pending_dispatch:
        return
    binding = state.paseo_workspace
    if not binding or not isinstance(runner, PaseoRunner):
        raise ValueError("Missing Paseo ownership")
    verify_binding(state, cfg, runner)
    active, inspected = _reconcile(state, runner)
    aid = active.agent_id
    if inspected.status.lower() in {"initializing", "running"}:
        runner.stop(aid)
        stopped, inspected = _reconcile(state, runner)
        if stopped.agent_id != aid:
            raise ValueError("Agent changed during stop")
    if inspected.status.lower() not in _SETTLED:
        raise ValueError("Unconfirmed stop")
    if state.pending_dispatch:
        binding.agent_ids.append(aid)
    state.active_agent = state.pending_dispatch = None


def _capture_baseline(store: RunStore, state: RunState, cfg: RepoConfig) -> None:
    """Only the first cleanup can establish evidence, before daemon operations."""
    binding = state.paseo_workspace
    if (
        not state.created_worktree_by_factory
        or binding.archive_status != "pending"
        or binding.cleanup_head is not None
        or binding.cleanup_fingerprint is not None
    ):
        return
    main, wt = _checkout(state, cfg)
    if str(main) != binding.root or state.branch != f"factory/{slugify_run_id(state.run_id)}":
        raise ValueError("Unexpected factory checkout identity")
    binding.cleanup_head, binding.cleanup_fingerprint = (
        git_ops.current_head_sha(wt),
        cleanup_fingerprint(wt),
    )
    store.save_state(state)


def _git_cleanup(state: RunState, cfg: RepoConfig) -> None:
    root = Path(cfg.root)
    if state.worktree_path and state.created_worktree_by_factory:
        wt = Path(state.worktree_path)
        expected = None
        owner = WorktreeOwner(root.resolve(), state.run_id, state.branch or "")
        if state.paseo_workspace:
            if (
                wt != root.resolve() / ".worktrees" / f"factory-{state.run_id}"
                or wt.resolve() != wt
                or state.branch != f"factory/{slugify_run_id(state.run_id)}"
            ):
                raise ValueError("Redirected worktree")
            binding = state.paseo_workspace
            if not binding.cleanup_head or not binding.cleanup_fingerprint:
                raise ValueError("Missing cleanup baseline")
            expected = binding.cleanup_head, binding.cleanup_fingerprint
            if wt.exists():
                _checkout(state, cfg)
                if state.state == State.MERGED and git_ops.current_head_sha(wt) != state.head_sha:
                    raise ValueError("Worktree advanced after merge")
        git_ops.cleanup_worktree(root, wt, created_by_factory=True, expected=expected, owner=owner)
    if (
        state.state == State.MERGED
        and cfg.delete_branch_on_merge
        and state.branch
        and (state.created_worktree_by_factory or not state.paseo_workspace)
    ):
        if state.paseo_workspace and not state.head_sha:
            raise ValueError("Missing merged head")
        git_ops.delete_merged_branch(
            root,
            state.branch,
            expected_head=state.head_sha,
            preserve_remote=bool(state.paseo_workspace),
        )


def _failed(store: RunStore, state: RunState, step: str, exc: Exception) -> RunState:
    binding = state.paseo_workspace
    code = f"PASEO_{step}_FAILED"
    if binding:
        if binding.archive_status == "done":
            binding.archive_status = "archived"
        if binding.archive_status in {"archiving", "uncertain"}:
            binding.archive_status = "uncertain"
        elif binding.archive_status != "archived":
            binding.archive_status = "failed"
        binding.error = code
        binding.recovery = (
            "核对原 daemon、归属、成员和归档结果后执行 python3 -m factory.cli retry-cleanup --run "
            + shlex.quote(str(store.run_dir))
        )
        if step in {"IDENTITY", "RECHECK"}:
            binding.recovery = "无法确认归属、工作树路径或活动状态，保留现场。" + binding.recovery
        if (
            step == "GIT"
            and state.created_worktree_by_factory
            and (not binding.cleanup_head or not binding.cleanup_fingerprint)
        ):
            binding.recovery = "缺少首次清理基线，保留工作树，请人工核查，重试不会补录基线。"
        elif step == "GIT":
            binding.recovery = (
                "在工作树中运行 git ls-files --others 列出所有未跟踪文件（含忽略项），"
                "用 git ls-files -v 核查小写标记（assume-unchanged）和 S（skip-worktree），"
                "核对 HEAD，先备份用户改动再人工处理。" + binding.recovery
            )
        if step == "GIT" and state.state == State.MERGED:
            binding.recovery = (
                "请人工核对合入分支，首次清理与重试均保留尚存的远端分支。" + binding.recovery
            )
        with contextlib.suppress(OSError):
            store.save_state(state)
    with contextlib.suppress(OSError):
        store.write_log("paseo-cleanup.log", f"{code} ({type(exc).__name__})\n")
    return state


def _check_run(store: RunStore, state: RunState, cfg: RepoConfig, runner: AgentRunner) -> None:
    intake = store.load_intake()
    binding = state.paseo_workspace
    if (
        not binding
        or not isinstance(runner, PaseoRunner)
        or intake.run_id != state.run_id
        or store.run_dir.name != state.run_id
        or Path(intake.target_repo.root).resolve() != Path(cfg.root).resolve()
        or binding.run_id != state.run_id
        or binding.path != state.worktree_path
        or binding.target_key != runner.target_key()
        or binding.phase != "bound"
        or not binding.workspace_id
        or binding.workspace_id != binding.receipt_id
    ):
        raise ValueError("Invalid cleanup identity")


def finish_cleanup(
    store: RunStore, cfg: RepoConfig, state: RunState, runner: AgentRunner, *, retry: bool = False
) -> RunState:
    """Caller owns worker.lock. Never turn a cleanup fault into an escalation."""
    binding = state.paseo_workspace
    if state.state not in TERMINAL_STATES or (binding and binding.archive_status == "done"):
        return state
    step = "IDENTITY"
    try:
        if binding:
            _check_run(store, state, cfg, runner)
            if not retry and state.state == State.MERGED:
                _capture_baseline(store, state, cfg)
            if binding.archive_status != "archived":
                if binding.archive_status not in {"pending", "failed", "uncertain", "archiving"}:
                    raise ValueError("Unknown archive state")
                if state.state == State.ABORTED:
                    _stop_owned(state, cfg, runner)
                if state.active_agent or state.pending_dispatch:
                    raise ValueError("Unresolved dispatch")
                ws = verify_binding(state, cfg, runner)
                step = "MEMBERS"
                if ws.status not in {"done", "failed", "attention"}:
                    raise ValueError("Workspace not settled")
                members = _members(state, runner, attention=ws.status == "attention")

                def preflight() -> None:
                    if ws != verify_binding(state, cfg, runner) or members != _inventory(
                        state, runner
                    ):
                        raise ValueError("Membership changed during inspection")
                    _checkout(state, cfg)

                step = "ARCHIVE"
                binding.archive_status = "archiving"
                store.save_state(state)
                runner.archive_workspace(binding.workspace_id, preflight=preflight)
                binding.archive_status = "archived"
                store.save_state(state)
            step = "RECHECK"
            if state.pending_dispatch or state.active_agent:
                raise ValueError("Unresolved dispatch")
            project = _project(runner.list_projects(), Path(binding.root))
            if not project or project.id != binding.project_id:
                raise ValueError("Project identity changed")
            if Path(binding.path).exists() and str(_checkout(state, cfg)[0]) != binding.root:
                raise ValueError("Checkout identity changed")
            members = _members(state, runner)
            if any(
                w.id == binding.workspace_id or str(Path(w.path).resolve()) == binding.path
                for w in runner.list_workspaces()
            ):
                raise ValueError("Workspace still visible")
            if _inventory(state, runner) != members:
                raise ValueError("Membership changed before cleanup")
        elif state.pending_dispatch:
            raise ValueError("Missing dispatch binding")
        elif isinstance(runner, PaseoRunner) and state.created_worktree_by_factory:
            _checkout(state, cfg)
            # A creation receipt proves ownership, but cannot replace a cleanup baseline.
            step = "GIT"
            raise ValueError("Unbound Paseo worktree has no cleanup baseline")
        step = "GIT"
        _git_cleanup(state, cfg)
        if binding:
            binding.archive_status = "done"
            binding.error = binding.recovery = None
            store.save_state(state)
    except Exception as exc:
        return _failed(store, state, step, exc)
    return state


def abort_locked(
    store: RunStore, cfg: RepoConfig, runner: AgentRunner, reason: str
) -> tuple[RunState, bool]:
    state = store.load_state()
    if state.state in TERMINAL_STATES:
        return state, False
    failure = None
    step = "STOP"
    try:
        if state.paseo_workspace:
            step = "IDENTITY"
            _check_run(store, state, cfg, runner)
            _capture_baseline(store, state, cfg)
            step = "STOP"
            _stop_owned(state, cfg, runner)
        elif state.active_agent and isinstance(runner, PaseoRunner):
            raise ValueError("Legacy active session has no ownership evidence")
        elif (
            state.active_agent
            and not isinstance(runner, PaseoRunner)
            and not state.pending_dispatch
        ):
            runner.stop(state.active_agent.agent_id)
    except Exception as exc:
        failure = exc
    finalize_interrupted_phase_wait(
        state, now_iso=_utc_now_iso(), max_pre_verify_wait_sec=cfg.queue.pre_verify_merge_wait_sec,
    )
    aborted = on_aborted(state, reason=reason)
    if failure:
        aborted.active_agent = state.active_agent
    aborted.updated_at = _utc_now_iso()
    store.save_state(aborted)
    if failure:
        return _failed(store, aborted, step, failure), True
    return finish_cleanup(store, cfg, aborted, runner), True


def retry_cleanup(
    run_dir: Path, config_path: Path | None, adapters: Callable
) -> dict[str, Any]:
    store = RunStore(run_dir.expanduser().resolve())
    with store.acquire_lock():
        state = store.load_state()
        if state.state not in TERMINAL_STATES:
            raise ValueError("retry-cleanup requires MERGED or ABORTED")
        binding = state.paseo_workspace
        if binding and binding.archive_status != "done":
            cfg = load_run_repo_config(store.load_intake(), config_path)
            finish_cleanup(store, cfg, state, adapters(cfg)[0], retry=True)
        return {
            "ok": binding.archive_status == "done"
            if binding
            else not (state.active_agent or state.pending_dispatch),
            "run_id": state.run_id,
            "state": state.state.value,
            "archive_status": binding.archive_status if binding else None,
            "recovery": binding.recovery if binding else None,
        }


def abort_run(
    store: RunStore,
    config_path: Path | None,
    adapters: Callable,
    relay: Callable,
    reason: str | None = None,
) -> dict[str, Any]:
    """Serialize CLI callers. The supervisor never takes the caller's coordination lock."""
    request = store.run_dir / _REQUEST
    pid = None
    lock = (
        exclusive_lock(store.run_dir / "abort.lock")
        if reason is not None
        else contextlib.nullcontext()
    )
    with lock:
        state = store.load_state()
        dispatched = []
        if state.state not in TERMINAL_STATES:
            cfg = load_run_repo_config(store.load_intake(), config_path)
            if reason is not None:
                store.write_json_atomic(request, {"reason": reason})
                pid = watchdog.terminate_run_processes(store, timeout_sec=30)
            elif request.is_file():
                reason = store.read_json_strict(request)["reason"]
            with store.acquire_lock():
                state, changed = abort_locked(
                    store, cfg, adapters(cfg)[0], reason or "aborted by user"
                )
            if changed:
                for name in (watchdog.WORKER_PID_FILE, watchdog.SUPERVISOR_PID_FILE, _REQUEST):
                    with contextlib.suppress(OSError):
                        (store.run_dir / name).unlink()
                dispatched = relay(store, state, cfg, config_path).get("dispatched", [])
        return {
            "ok": True,
            "run_id": state.run_id,
            "state": state.state.value,
            "reason": reason,
            "terminated_pid": pid,
            "dispatched": dispatched,
        }
