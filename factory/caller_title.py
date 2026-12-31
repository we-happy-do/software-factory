"""L4 best-effort Paseo caller agent title status-prefix synchronization."""

from __future__ import annotations

import contextlib
import hashlib
import os
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory import overview_store
from factory.models import RepoConfig, RunState
from factory.paseo_locks import exclusive_lock
from factory.runner import create_runner
from factory.states import ACTIVE_STATES, State
from factory.store import RunStore

ESCALATED_PREFIX: str = "🚨 "
WAITING_HUMAN_PREFIX: str = "⏸️ "
ACTIVE_PREFIX: str = "🔄 "
MANAGED_PREFIXES: tuple[str, ...] = (ESCALATED_PREFIX, WAITING_HUMAN_PREFIX, ACTIVE_PREFIX)

_RUNNING_OR_QUEUED_STATES: frozenset[State] = ACTIVE_STATES - frozenset(
    {State.INTAKE, State.DESIGNING, State.DESIGN_FROZEN}
)
_LOCK_DIR_ENV: str = "FACTORY_PASEO_LOCK_DIR"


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


def select_status_prefix(states: Iterable[State]) -> str:
    """Return the highest-priority single-icon prefix across all runs for a caller."""
    has_waiting_human = False
    has_active = False
    for st in states:
        if st == State.ESCALATED:
            return ESCALATED_PREFIX
        if st == State.WAITING_HUMAN:
            has_waiting_human = True
        elif st in _RUNNING_OR_QUEUED_STATES:
            has_active = True
    if has_waiting_human:
        return WAITING_HUMAN_PREFIX
    if has_active:
        return ACTIVE_PREFIX
    return ""


def compose_caller_title(current_name: str, prefix: str) -> str | None:
    """Compose the desired title by stripping managed prefixes and prepending `prefix`."""
    base_name = strip_managed_prefix(current_name)
    if not base_name.strip():
        return None
    return f"{prefix}{base_name}"


def extract_agent_name(raw: Mapping[str, Any] | None) -> str | None:
    """Extract the current Paseo agent display name from an `inspect` payload."""
    if not isinstance(raw, Mapping):
        return None
    for container in (raw, raw.get("agent"), raw.get("data")):
        if not isinstance(container, Mapping):
            continue
        for key in ("Name", "name"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return None


def _resolve_lock_dir(runner: Any) -> Path:
    runner_lock_dir = getattr(runner, "launch_lock_dir", None)
    if isinstance(runner_lock_dir, Path):
        return runner_lock_dir.expanduser()
    env_dir = os.environ.get(_LOCK_DIR_ENV, "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".config" / "software-factory" / "locks"


def _caller_title_lock_path(caller_id: str, runner: Any = None) -> Path:
    digest = hashlib.sha256(caller_id.encode("utf-8")).hexdigest()[:16]
    return _resolve_lock_dir(runner) / f"paseo-caller-title-{digest}.lock"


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


def _collect_caller_states(
    caller: str,
    *,
    current_state: RunState | None,
    current_run_dir: Path | None,
    config_path: Path | None,
) -> list[State]:
    states_by_key: dict[str, State] = {}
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
            states_by_key[resolved_dir] = st.state

    if current_state is not None and (current_state.caller_agent_id or "").strip() == caller:
        states_by_key[current_run_key or f"__current__:{current_state.run_id}"] = current_state.state

    return list(states_by_key.values())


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
    """Best-effort sync of the caller Paseo conversation title prefix.

    Returns True only when an actual rename request succeeded; never raises.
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

        inspect_fn = getattr(active_runner, "inspect", None)
        update_fn = getattr(active_runner, "update_agent_name", None)
        if not callable(inspect_fn) or not callable(update_fn):
            return False

        run_dir = current_run_dir if current_run_dir is not None else (store.run_dir if store is not None else None)
        with exclusive_lock(_caller_title_lock_path(caller, active_runner)):
            states = _collect_caller_states(
                caller,
                current_state=current_state,
                current_run_dir=run_dir,
                config_path=config_path,
            )
            prefix = select_status_prefix(states)
            inspected = inspect_fn(caller)
            current_name = extract_agent_name(getattr(inspected, "raw", None))
            if current_name is None:
                return False
            desired_name = compose_caller_title(current_name, prefix)
            if desired_name is None or desired_name == current_name:
                return False
            update_fn(caller, desired_name)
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
    """Refresh caller title(s) when a run's caller binding may have changed."""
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
