"""Terminal delivery and independently retryable Paseo / Git cleanup."""

from __future__ import annotations

import contextlib
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

from factory import git_ops, repo_registry, watchdog
from factory.caller_title import sync_caller_title
from factory.engine_dispatch import _utc_now_iso, stop_bound_agent
from factory.engine_helpers import slugify_run_id
from factory.engine_workspace import verify_binding
from factory.machine import on_aborted
from factory.models import IntakeSpec, RepoConfig, RunState
from factory.paseo_locks import exclusive_lock
from factory.post_merge import run_post_merge_wrapup
from factory.reporting import render_delivery_report, write_report
from factory.runner import AgentRunner
from factory.runner.paseo import PaseoRunner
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


def _stop_owned(state: RunState, cfg: RepoConfig, runner: AgentRunner) -> None:
    if not state.active_agent and not state.pending_dispatch:
        return
    if not state.paseo_workspace or not isinstance(runner, PaseoRunner):
        raise ValueError("Missing Paseo ownership")
    aid = stop_bound_agent(
        state, cfg, runner, stop_if={"initializing", "running"}, settled=_SETTLED
    )
    if state.pending_dispatch:
        state.paseo_workspace.agent_ids.append(aid)
        state.paseo_workspace.dispatch_tokens[aid] = state.pending_dispatch.token
    state.active_agent = state.pending_dispatch = None


def _stop_unbound(state: RunState, runner: AgentRunner) -> None:
    if not state.active_agent:
        return
    aid = state.active_agent.agent_id
    if not state.protects(aid):
        runner.stop(aid)
        if isinstance(runner, PaseoRunner):
            inspected = runner.inspect(aid)
            if inspected.status.lower() not in _SETTLED:
                raise ValueError("Unconfirmed stop")
    state.active_agent = None


def _git_cleanup(state: RunState, cfg: RepoConfig) -> None:
    root = Path(cfg.root).expanduser().resolve()
    if state.worktree_path and state.created_worktree_by_factory:
        wt = Path(state.worktree_path)
        if state.paseo_workspace:
            expected_wt = root / ".worktrees" / f"factory-{state.run_id}"
            if (
                wt != expected_wt
                or wt.resolve() != wt
                or state.branch != f"factory/{slugify_run_id(state.run_id)}"
            ):
                raise ValueError("Redirected worktree")
        git_ops.cleanup_worktree(root, wt, created_by_factory=True, expected_branch=state.branch)
    if (
        state.state == State.MERGED
        and cfg.delete_branch_on_merge
        and state.branch
        and (state.created_worktree_by_factory or not state.paseo_workspace)
    ):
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
            "清理未完成，请核对日志后执行 python3 -m factory.cli retry-cleanup --run "
            + shlex.quote(str(store.run_dir))
        )
        with contextlib.suppress(OSError):
            store.save_state(state)
    with contextlib.suppress(OSError):
        store.write_log("paseo-cleanup.log", f"{code} ({type(exc).__name__}: {exc})\n")
    return state


def _run_cleanup(
    store: RunStore, cfg: RepoConfig, state: RunState, runner: AgentRunner
) -> tuple[RunState, bool]:
    binding = state.paseo_workspace
    if state.state not in TERMINAL_STATES or (binding and binding.archive_status == "done"):
        return state, True
    step = "IDENTITY"
    try:
        if binding:
            _check_run(store, state, cfg, runner)
            if binding.archive_status != "archived":
                if binding.archive_status not in {"pending", "failed", "uncertain", "archiving"}:
                    raise ValueError("Unknown archive state")
                if state.state == State.ABORTED:
                    step = "STOP"
                    _stop_owned(state, cfg, runner)
                if state.active_agent or state.pending_dispatch:
                    raise ValueError("Unresolved dispatch")
                step = "ARCHIVE"
                verify_binding(state, cfg, runner)
                binding.archive_status = "archiving"
                store.save_state(state)
                runner.archive_workspace(binding.workspace_id)
                binding.archive_status = "archived"
                store.save_state(state)
        elif state.pending_dispatch:
            raise ValueError("Missing dispatch binding")
        elif state.active_agent:
            step = "STOP"
            _stop_unbound(state, runner)
            store.save_state(state)
        step = "GIT"
        _git_cleanup(state, cfg)
        if binding:
            binding.archive_status = "done"
            binding.error = binding.recovery = None
            store.save_state(state)
    except Exception as exc:
        return _failed(store, state, step, exc), False
    return state, True


run_cleanup_step = _run_cleanup


def finish_cleanup(
    store: RunStore, cfg: RepoConfig, state: RunState, runner: AgentRunner, *, retry: bool = False
) -> RunState:
    """Caller owns worker.lock. Never turn a cleanup fault into an escalation."""
    return _run_cleanup(store, cfg, state, runner)[0]


def abort_locked(
    store: RunStore,
    cfg: RepoConfig,
    runner: AgentRunner,
    reason: str,
    *,
    config_path: Path | None = None,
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
            step = "STOP"
            _stop_owned(state, cfg, runner)
        elif state.active_agent and not state.pending_dispatch:
            _stop_unbound(state, runner)
    except Exception as exc:
        failure = exc
    aborted = on_aborted(state, reason=reason)
    if failure:
        aborted.active_agent = state.active_agent
    aborted.updated_at = _utc_now_iso()
    store.save_state(aborted)
    result_state = (
        _failed(store, aborted, step, failure)
        if failure
        else finish_cleanup(store, cfg, aborted, runner)
    )
    sync_caller_title(
        repo_cfg=cfg,
        runner=runner,
        current_state=result_state,
        store=store,
        config_path=config_path,
    )
    return result_state, True


def _retry_merged_wrapup(
    store: RunStore, state: RunState, config_path: Path | None, adapters: Callable
) -> dict[str, Any]:
    intake = store.load_intake()
    cfg = load_run_repo_config(intake, config_path)
    runner = adapters(cfg)[0]
    state = run_post_merge_wrapup(
        store, cfg, state, runner, retry_only=True, cleanup_fn=_run_cleanup
    )
    write_report(
        store.run_dir / "delivery-report.md",
        render_delivery_report(intake, state, repo_cfg=cfg),
    )
    binding = state.paseo_workspace
    pm = state.post_merge or {"overall": "ok", "steps": []}
    overall_ok = pm.get("overall") == "ok"
    recovery = (
        None
        if overall_ok
        else (
            (binding.recovery if binding and binding.recovery else None)
            or "合入后收尾存在未完成项，请核对 delivery-report.md 及相关日志后执行 python3 -m factory.cli retry-cleanup --run "
            + shlex.quote(str(store.run_dir))
        )
    )
    return {
        "ok": overall_ok,
        "run_id": state.run_id,
        "state": state.state.value,
        "archive_status": binding.archive_status if binding else None,
        "post_merge": pm,
        "recovery": recovery,
    }


def retry_cleanup(run_dir: Path, config_path: Path | None, adapters: Callable) -> dict[str, Any]:
    store = RunStore(run_dir.expanduser().resolve())
    with store.acquire_lock():
        state = store.load_state()
        if state.state not in TERMINAL_STATES:
            raise ValueError("retry-cleanup requires MERGED or ABORTED")
        if state.state == State.MERGED:
            return _retry_merged_wrapup(store, state, config_path, adapters)
        binding = state.paseo_workspace
        cfg = None if binding else load_run_repo_config(store.load_intake(), config_path)
        needs_cleanup = bool(
            (binding and binding.archive_status != "done")
            or (
                not binding
                and (
                    state.active_agent
                    or state.pending_dispatch
                    or (
                        state.created_worktree_by_factory
                        and state.worktree_path
                        and Path(state.worktree_path).exists()
                    )
                    or (
                        state.state == State.MERGED
                        and cfg is not None
                        and cfg.delete_branch_on_merge
                        and state.branch
                    )
                )
            )
        )
        cleaned_ok = True
        if needs_cleanup:
            cfg = cfg or load_run_repo_config(store.load_intake(), config_path)
            runner = adapters(cfg)[0]
            state, cleaned_ok = _run_cleanup(store, cfg, state, runner)
            binding = state.paseo_workspace
        retained = (
            not binding
            and state.created_worktree_by_factory
            and (bool(state.worktree_path) and Path(state.worktree_path).exists())
        )
        unbound_ok = cleaned_ok and not (retained or state.active_agent or state.pending_dispatch)
        return {
            "ok": binding.archive_status == "done" if binding else unbound_ok,
            "run_id": state.run_id,
            "state": state.state.value,
            "archive_status": binding.archive_status if binding else None,
            "recovery": binding.recovery
            if binding
            else (None if unbound_ok else "清理未完成，请核对 logs/paseo-cleanup.log 后重试。"),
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
                    store,
                    cfg,
                    adapters(cfg)[0],
                    reason or "aborted by user",
                    config_path=config_path,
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
