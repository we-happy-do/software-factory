"""L4 best-effort Paseo workspace title status-prefix synchronization."""

from __future__ import annotations

import contextlib
import hashlib
import os
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory import overview_store
from factory.models import RepoConfig, RunState
from factory.paseo_locks import exclusive_lock
from factory.runner import create_runner
from factory.runner.paseo_payloads import Agent
from factory.states import ACTIVE_STATES, State
from factory.store import RunStore

ESCALATED_PREFIX: str = "🚨 "
WAITING_HUMAN_PREFIX: str = "⏸️ "
ACTIVE_PREFIX: str = "🔄 "
MERGED_PREFIX: str = "✅ "
MANAGED_PREFIXES: tuple[str, ...] = (
    ESCALATED_PREFIX,
    WAITING_HUMAN_PREFIX,
    ACTIVE_PREFIX,
    MERGED_PREFIX,
)

_PRE_EXECUTION_STATES: frozenset[State] = frozenset(
    {State.INTAKE, State.DESIGNING, State.DESIGN_FROZEN}
)
_RUNNING_OR_QUEUED_STATES: frozenset[State] = ACTIVE_STATES - _PRE_EXECUTION_STATES
_LOCK_DIR_ENV: str = "FACTORY_PASEO_LOCK_DIR"


def _parse_iso_ts(value: str | None) -> float | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _run_created_ts(run: RunState) -> float | None:
    ts = _parse_iso_ts(run.created_at)
    return ts if ts is not None else _parse_iso_ts(run.updated_at)


def _run_updated_ts(run: RunState) -> float | None:
    ts = _parse_iso_ts(run.updated_at)
    return ts if ts is not None else _parse_iso_ts(run.created_at)


def strip_managed_prefix(name: str) -> str:
    """Repeatedly strip fixed managed status prefixes from the start of a title."""
    result = name
    while True:
        for prefix in MANAGED_PREFIXES:
            if result.startswith(prefix):
                result = result[len(prefix) :]
                break
        else:
            return result


def resolve_first_tab_agent_id(agents: Iterable[Agent], workspace_id: str) -> str | None:
    """Return the first tab's agent ID for `workspace_id` by earliest `created_at`.

    Prefers non-archived agents (`archived_at is None`), falling back to all agents
    in the workspace, and tie-breaks deterministically by agent `id`.
    """
    ws_agents = [a for a in agents if a.workspace_id == workspace_id]
    if not ws_agents:
        return None
    non_archived = [a for a in ws_agents if a.archived_at is None]
    candidates = non_archived if non_archived else ws_agents

    def _sort_key(agent: Agent) -> tuple[bool, float, str]:
        ts = _parse_iso_ts(agent.created_at)
        return (ts is None, ts if ts is not None else 0.0, agent.id)

    return min(candidates, key=_sort_key).id


def select_status_prefix(
    runs: Iterable[RunState],
    *,
    current_state: RunState | None = None,
) -> str:
    """Return the workspace status prefix across executed runs for a caller.

    When active/queued runs exist, recent/same-batch alerts (`updated_at >= earliest_active.created_at`)
    prioritize `🚨 ` > `⏸️ ` > `🔄 `, while stale historical alerts are ignored.
    When no active/queued runs exist, uses the most recently updated executed run
    (tie-breaking with `current_state`): `MERGED` → `✅ `, `ESCALATED` → `🚨 `,
    `WAITING_HUMAN` → `⏸️ `, `ABORTED` / none → `""`.
    """
    executed = [r for r in runs if r.state not in _PRE_EXECUTION_STATES]
    if not executed:
        return ""

    active_runs = [r for r in executed if r.state in _RUNNING_OR_QUEUED_STATES]
    if active_runs:
        active_ts = [ts for r in active_runs if (ts := _run_created_ts(r)) is not None]
        earliest_active_ts = min(active_ts) if active_ts else None
        has_recent_waiting = False
        for run in executed:
            if run.state not in {State.ESCALATED, State.WAITING_HUMAN}:
                continue
            alert_ts = _run_updated_ts(run)
            is_recent = earliest_active_ts is None or (
                alert_ts is not None and alert_ts >= earliest_active_ts
            )
            if not is_recent:
                continue
            if run.state == State.ESCALATED:
                return ESCALATED_PREFIX
            has_recent_waiting = True
        return WAITING_HUMAN_PREFIX if has_recent_waiting else ACTIVE_PREFIX

    def _latest_key(run: RunState) -> tuple[bool, float, int, str]:
        ts = _run_updated_ts(run)
        is_current = (
            1
            if current_state is not None
            and (run is current_state or run.run_id == current_state.run_id)
            else 0
        )
        return (ts is not None, ts if ts is not None else 0.0, is_current, run.run_id)

    latest = max(executed, key=_latest_key)
    if latest.state == State.MERGED:
        return MERGED_PREFIX
    if latest.state == State.ESCALATED:
        return ESCALATED_PREFIX
    if latest.state == State.WAITING_HUMAN:
        return WAITING_HUMAN_PREFIX
    return ""


def compose_caller_title(current_name: str, prefix: str) -> str | None:
    """Compose the desired title by stripping managed prefixes and prepending `prefix`."""
    base_name = strip_managed_prefix(current_name)
    if not base_name.strip():
        return None
    return f"{prefix}{base_name}"


def _resolve_lock_dir(runner: Any) -> Path:
    runner_lock_dir = getattr(runner, "launch_lock_dir", None)
    if isinstance(runner_lock_dir, Path):
        return runner_lock_dir.expanduser()
    env_dir = os.environ.get(_LOCK_DIR_ENV, "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".config" / "software-factory" / "locks"


def _workspace_title_lock_path(workspace_id: str, runner: Any = None) -> Path:
    digest = hashlib.sha256(workspace_id.encode("utf-8")).hexdigest()[:16]
    return _resolve_lock_dir(runner) / f"paseo-workspace-title-{digest}.lock"


def _log_title_sync_error(store: RunStore | None, caller_id: str, exc: Exception) -> None:
    if store is None:
        return
    with contextlib.suppress(Exception):
        store.logs_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with (store.logs_dir / "notify.log").open("a", encoding="utf-8") as fh:
            fh.write(
                f"[{ts}] event=TITLE_SYNC caller_agent_id={caller_id} "
                f"error={type(exc).__name__}: {exc}\n"
            )


def _is_stub_mode() -> bool:
    return os.environ.get("FACTORY_TEST_STUB_MODE", "").strip().lower() in {"1", "true", "yes"}


def _collect_caller_runs(
    caller: str,
    *,
    current_state: RunState | None,
    current_run_dir: Path | None,
    config_path: Path | None,
) -> list[RunState]:
    runs_by_key: dict[str, RunState] = {}
    current_run_key = (
        str(current_run_dir.expanduser().resolve()) if current_run_dir is not None else None
    )
    for st, _intake, _cfg, run_dir_str in overview_store.iter_managed_runs(config_path, None):
        if st is None:
            continue
        resolved_dir = str(Path(run_dir_str).expanduser().resolve())
        if current_state is not None:
            if current_run_key is not None and resolved_dir == current_run_key:
                continue
            if current_run_key is None and st.run_id == current_state.run_id:
                continue
        if (st.caller_agent_id or "").strip() == caller:
            runs_by_key[resolved_dir] = st

    if current_state is not None and (current_state.caller_agent_id or "").strip() == caller:
        runs_by_key[current_run_key or f"__current__:{current_state.run_id}"] = current_state

    return list(runs_by_key.values())


def sync_caller_title(
    caller_agent_id: str | None,
    *,
    repo_cfg: RepoConfig | None = None,
    runner: Any = None,
    current_state: RunState | None = None,
    current_run_dir: Path | None = None,
    store: RunStore | None = None,
    config_path: Path | None = None,
) -> bool:
    """Best-effort sync of the caller's Paseo workspace title prefix (first tab only).

    Returns True only when an actual workspace rename succeeded; never raises.
    """
    caller = (caller_agent_id or "").strip()
    if not caller:
        return False
    if repo_cfg is not None and not repo_cfg.sync_caller_title:
        return False

    try:
        active_runner = runner
        if active_runner is None:
            if _is_stub_mode() or repo_cfg is None:
                return False
            active_runner = create_runner(repo_cfg.runner.type)

        list_agents_fn = getattr(active_runner, "list_agents", None)
        list_workspaces_fn = getattr(active_runner, "list_workspaces", None)
        rename_fn = getattr(active_runner, "rename_workspace", None)
        if not callable(list_agents_fn) or not callable(list_workspaces_fn) or not callable(rename_fn):
            return False

        agents = list_agents_fn()
        caller_agent = next((a for a in agents if a.id == caller), None)
        if caller_agent is None or not caller_agent.workspace_id:
            return False
        workspace_id = caller_agent.workspace_id
        if resolve_first_tab_agent_id(agents, workspace_id) != caller:
            return False

        run_dir = current_run_dir if current_run_dir is not None else (store.run_dir if store is not None else None)
        with exclusive_lock(_workspace_title_lock_path(workspace_id, active_runner)):
            runs = _collect_caller_runs(
                caller,
                current_state=current_state,
                current_run_dir=run_dir,
                config_path=config_path,
            )
            prefix = select_status_prefix(runs, current_state=current_state)
            workspaces = list_workspaces_fn()
            workspace = next(
                (ws for ws in workspaces if ws.id == workspace_id and not ws.background),
                None,
            )
            if workspace is None:
                return False
            desired_title = compose_caller_title(workspace.title, prefix)
            if desired_title is None or desired_title == workspace.title:
                return False
            rename_fn(workspace_id, desired_title)
            return True
    except Exception as exc:
        _log_title_sync_error(store, caller, exc)
        return False


def sync_caller_title_transition(
    old_caller_agent_id: str | None,
    new_caller_agent_id: str | None,
    *,
    repo_cfg: RepoConfig | None = None,
    runner: Any = None,
    current_state: RunState | None = None,
    current_run_dir: Path | None = None,
    store: RunStore | None = None,
    config_path: Path | None = None,
) -> None:
    """Refresh workspace title(s) when a run's caller binding may have changed."""
    old_id = (old_caller_agent_id or "").strip()
    new_id = (new_caller_agent_id or "").strip()
    for cid in dict.fromkeys(cid for cid in (old_id, new_id) if cid):
        sync_caller_title(
            cid,
            repo_cfg=repo_cfg,
            runner=runner,
            current_state=current_state,
            current_run_dir=current_run_dir,
            store=store,
            config_path=config_path,
        )
