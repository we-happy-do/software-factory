"""L4 zero-daemon cross-repo DAG queue relay, detached worker spawn, and dispatch coordinator."""

from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory import queue_scheduler as _qs
from factory import queue_store as _qst
from factory import watchdog
from factory.models import IntakeSpec, QueueConfig, RepoConfig, RunState
from factory.queue_models import (
    DispatchPlan,
    QueueRegistryEntry,
    QueueRunSnapshot,
    QueueValidationError,
)
from factory.queue_store import QueueStore, resolve_queue_dir
from factory.repo_registry import ConfigError, load_all_repo_configs, load_repo_config
from factory.states import PAUSED_STATES, TERMINAL_STATES, State
from factory.store import RunLockError, RunStore, StoreCorruptionError

__all__ = [
    "assert_foreground_dependencies_satisfied", "attach_dependencies_locked", "enqueue_and_dispatch",
    "get_queue_status", "handle_resume_dispatch", "on_worker_exit",
    "register_and_validate_dependencies", "spawn_detached_worker", "trigger_dispatch",
]

def _is_run_actively_locked(store: RunStore) -> bool:
    return _qst.probe_worker_lock(store.lock_path)[0] or watchdog.live_factory_pid_from_file(store.run_dir / watchdog.SUPERVISOR_PID_FILE, run_dir=store.run_dir) is not None


def _mark_live_supervisors(snapshots: Sequence[QueueRunSnapshot], *, exclude_run_ids: frozenset[str] = frozenset()) -> None:
    for snap in snapshots:
        if snap.run_id not in exclude_run_ids and not snap.is_locked and snap.dispatched_pid is None and _is_run_actively_locked(RunStore(Path(snap.run_dir))):
            snap.is_locked = True


def _clear_stale_pid_files(run_dir: Path) -> None:
    for name in (watchdog.WORKER_PID_FILE, watchdog.SUPERVISOR_PID_FILE):
        with contextlib.suppress(OSError):
            (run_dir / name).unlink()


def _slot_block_reason(repo: str, weight: int, group: str | None, busy_repos: set[str], busy_groups: set[str], used_w: int, max_c: int) -> str | None:
    if repo in busy_repos:
        return "REPO_BUSY"
    if group and group in busy_groups:
        return "CONCURRENCY_GROUP_BUSY"
    return None if ((used_w + weight <= max_c) or (used_w == 0 and weight > max_c)) else "CONCURRENCY_LIMIT"


@contextlib.contextmanager
def _acquire_worker_lock(store: RunStore) -> Iterator[None]:
    try:
        with store.acquire_lock():
            yield
    except RunLockError as exc:
        raise QueueValidationError(str(exc), code="RUN_ALREADY_LOCKED") from exc


def _assert_unique_run_id(
    run_id: str, run_dir: Path, runs_by_id: dict[str, QueueRunSnapshot], ambiguous_ids: dict[str, list[str]],
) -> None:
    resolved = str(run_dir.expanduser().resolve())
    if run_id in ambiguous_ids:
        raise QueueValidationError(f"Duplicate cross-repo run_id {run_id!r} found in: {', '.join(ambiguous_ids[run_id])}", code="AMBIGUOUS_RUN_ID")
    existing = runs_by_id.get(run_id)
    if existing is not None and str(Path(existing.run_dir).expanduser().resolve()) != resolved:
        raise QueueValidationError(f"Duplicate cross-repo run_id {run_id!r}: {existing.run_dir} vs {resolved}", code="AMBIGUOUS_RUN_ID")


@dataclass
class _PreparedEnqueueItem:
    store: RunStore
    intake: IntakeSpec
    state: RunState
    merged_deps: list[str]
    is_queueable: bool


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_stub_mode() -> bool:
    return os.environ.get("FACTORY_TEST_STUB_MODE", "").strip().lower() in {"1", "true", "yes"}


def _load_queue_context(config_path: Path | None) -> tuple[QueueConfig, dict[str, RepoConfig], QueueStore]:
    defaults_queue, repo_configs = load_all_repo_configs(user_config_path=config_path)
    if _is_stub_mode() and config_path is None:
        repo_configs = {}
        if not os.environ.get("FACTORY_QUEUE_DIR", "").strip() and not defaults_queue.state_dir:
            return defaults_queue, repo_configs, QueueStore(Path(tempfile.gettempdir()) / f"software-factory-stub-queue-{os.getuid()}")
    return defaults_queue, repo_configs, QueueStore(resolve_queue_dir(defaults_queue, config_path))


def _upsert_registry_preserving_dispatch(qstore: QueueStore, *, run_id: str, repo_name: str, run_dir: Path) -> None:
    entries, resolved_dir = qstore.load_registry(), str(run_dir.expanduser().resolve())
    if (existing := entries.get(run_id)) is not None and existing.run_dir == resolved_dir:
        existing.repo_name, existing.registered_at = repo_name, existing.registered_at or _utc_now_iso()
    else:
        entries[run_id] = QueueRegistryEntry(run_id=run_id, repo_name=repo_name, run_dir=resolved_dir, registered_at=_utc_now_iso())
    qstore.save_registry(entries)


def spawn_detached_worker(run_dir: Path, config_path: Path | None) -> tuple[int, Path]:
    """Spawn a detached supervised background worker and record `supervisor.pid`."""
    try:
        return watchdog.spawn_detached_supervisor(run_dir, config_path=config_path)
    except RuntimeError as exc:
        raise QueueValidationError(str(exc), code="DETACH_FAILED") from exc


def _resolve_after_refs(after_refs: Sequence[str]) -> tuple[list[str], list[tuple[str, str, Path, RunState]]]:
    """Parse `--after` values (run_id or run_dir path) without mutating `registry.json`."""
    resolved: list[str] = []
    pending: list[tuple[str, str, Path, RunState]] = []
    for raw in after_refs:
        if not isinstance(raw, str) or not raw.strip():
            raise QueueValidationError("Dependency reference must be a non-empty string", code="INVALID_DEPENDENCY")
        ref = raw.strip()
        cand = Path(ref).expanduser()
        if cand.is_dir() and (cand / "state.json").is_file():
            resolved_dir = cand.resolve()
            st = RunStore(resolved_dir).load_state()
            pending.append((st.run_id, st.repo_name, resolved_dir, st))
            resolved.append(st.run_id)
        else:
            resolved.append(ref)
    return resolved, pending


def _merge_pending_after(
    pending: Sequence[tuple[str, str, Path, RunState]], by_id: dict[str, QueueRunSnapshot], ambiguous_ids: dict[str, list[str]],
) -> None:
    for rid, rname, rdir, st in pending:
        rdir_str = str(rdir)
        if rid in ambiguous_ids:
            ambiguous_ids[rid] = sorted({*ambiguous_ids[rid], rdir_str})
        elif rid in by_id:
            existing_dir = str(Path(by_id[rid].run_dir).expanduser().resolve())
            if existing_dir != rdir_str:
                ambiguous_ids[rid] = sorted([existing_dir, rdir_str])
        else:
            by_id[rid] = QueueRunSnapshot(
                run_id=rid, repo_name=rname, run_dir=rdir_str, state=st.state,
                depends_on=list(st.depends_on), created_at=st.created_at, updated_at=st.updated_at,
                queued_at=st.queued_at, escalation_code=st.escalation.code if st.escalation else None,
                escalation_reason=st.escalation.reason if st.escalation else None,
            )


def _persist_pending_after(qstore: QueueStore, pending: Sequence[tuple[str, str, Path, RunState]]) -> None:
    for rid, rname, rdir, _ in pending:
        _upsert_registry_preserving_dispatch(qstore, run_id=rid, repo_name=rname, run_dir=rdir)


def _resolve_run_resources(
    repo_name: str, run_id: str, run_dir: Path, repo_configs: dict[str, RepoConfig],
    by_id: dict[str, QueueRunSnapshot], config_path: Path | None, intake: IntakeSpec | None = None,
) -> tuple[int, str | None]:
    if (rcfg := repo_configs.get(repo_name)) is not None:
        return max(1, rcfg.queue.weight), rcfg.queue.concurrency_group
    if (snap := by_id.get(run_id)) is not None:
        return max(1, snap.weight), snap.concurrency_group
    target: str | Path = repo_name
    try:
        spec = intake or RunStore(run_dir).load_intake()
        target = spec.target_repo.root or repo_name
    except (StoreCorruptionError, ValueError, OSError):
        pass
    try:
        loaded = load_repo_config(target, user_config_path=config_path)
        return max(1, loaded.queue.weight), loaded.queue.concurrency_group
    except (ConfigError, ValueError, OSError):
        return 1, None


def register_and_validate_dependencies(
    run_id: str, repo_name: str, run_dir: Path, existing_deps: Sequence[str],
    after_refs: Sequence[str], *, config_path: Path | None, register_entry: bool = True,
) -> list[str]:
    """Validate DAG dependencies under `scheduler.lock` and optionally register the run."""
    _, repo_configs, qstore = _load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        resolved_after, pending_after = _resolve_after_refs(after_refs)
        merged_deps = _qs.merge_depends_on(existing_deps, resolved_after)
        snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path)
        _mark_live_supervisors(snapshots)
        by_id = {s.run_id: s for s in snapshots}
        _merge_pending_after(pending_after, by_id, ambiguous_ids)
        _assert_unique_run_id(run_id, run_dir, by_id, ambiguous_ids)
        validated = _qs.validate_dag_dependencies(run_id, merged_deps, by_id, ambiguous_ids) if merged_deps else []
        if register_entry:
            _persist_pending_after(qstore, pending_after)
            _upsert_registry_preserving_dispatch(qstore, run_id=run_id, repo_name=repo_name, run_dir=run_dir)
        return validated


def _dispatch_locked(
    qstore: QueueStore, defaults_queue: QueueConfig, repo_configs: dict[str, RepoConfig], config_path: Path | None,
    *, exclude_run_ids: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], DispatchPlan]:
    """Evaluate queue and spawn eligible workers while holding `scheduler.lock`."""
    snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path)
    _mark_live_supervisors(snapshots, exclude_run_ids=exclude_run_ids)
    plan = _qs.evaluate_queue_and_plan(snapshots, max_concurrent_runs=defaults_queue.max_concurrent_runs, ambiguous_ids=ambiguous_ids, exclude_run_ids=exclude_run_ids)
    by_id = {snap.run_id: snap for snap in snapshots if snap.run_id not in ambiguous_ids}
    dispatched: list[dict[str, Any]] = []
    for run_id in dict.fromkeys(plan.dispatch_run_ids):
        if run_id in ambiguous_ids or run_id not in by_id:
            continue
        snap, run_dir = by_id[run_id], Path(by_id[run_id].run_dir)
        try:
            _upsert_registry_preserving_dispatch(qstore, run_id=snap.run_id, repo_name=snap.repo_name, run_dir=run_dir)
            pid, log_path = spawn_detached_worker(run_dir, config_path)
            qstore.mark_dispatched(run_id, pid, _utc_now_iso())
            dispatched.append({"run_id": snap.run_id, "repo": snap.repo_name, "pid": pid, "log_path": str(log_path), "run_dir": snap.run_dir})
        except (QueueValidationError, OSError) as exc:
            with contextlib.suppress(OSError):
                RunStore(run_dir).write_log("relay-error.log", f"dispatch spawn failed: {type(exc).__name__}: {exc}\n")
    return dispatched, plan


def _validate_enqueue_target(
    run_dir: Path, resolved_after: Sequence[str], runs_by_id: dict[str, QueueRunSnapshot],
    ambiguous_ids: dict[str, list[str]], repo_configs: dict[str, RepoConfig], config_path: Path | None,
) -> _PreparedEnqueueItem:
    store = RunStore(run_dir)
    intake, state = store.load_intake(), store.load_state()
    if state.state in {State.INTAKE, State.DESIGNING}:
        raise QueueValidationError(f"Cannot detach in state {state.state.value}; run freeze first", code="DESIGN_NOT_FROZEN")
    if state.state in PAUSED_STATES:
        raise QueueValidationError(f"Run is paused in {state.state.value}; use resume instead", code="RUN_PAUSED")
    if state.state in TERMINAL_STATES:
        raise QueueValidationError(f"Run already finished in {state.state.value}", code="RUN_ALREADY_TERMINAL")
    if _is_run_actively_locked(store):
        raise QueueValidationError(f"Run lock already held: {store.lock_path}", code="RUN_ALREADY_LOCKED")
    _assert_unique_run_id(state.run_id, run_dir, runs_by_id, ambiguous_ids)
    existing_snap = runs_by_id.get(state.run_id)
    if existing_snap is not None and existing_snap.dispatched_pid is not None:
        raise QueueValidationError(f"Run already dispatched with live worker pid={existing_snap.dispatched_pid}", code="RUN_ALREADY_LOCKED")
    merged_deps = _qs.merge_depends_on(state.depends_on, resolved_after)
    if merged_deps:
        _qs.validate_dag_dependencies(state.run_id, merged_deps, runs_by_id, ambiguous_ids)
    is_queueable = state.state in {State.DESIGN_FROZEN, State.QUEUED}
    rw, rg = _resolve_run_resources(state.repo_name, state.run_id, run_dir, repo_configs, runs_by_id, config_path, intake)
    runs_by_id[state.run_id] = QueueRunSnapshot(
        run_id=state.run_id, repo_name=state.repo_name, run_dir=str(run_dir),
        state=State.QUEUED if is_queueable else state.state, depends_on=list(merged_deps),
        created_at=state.created_at, updated_at=state.updated_at, queued_at=state.queued_at,
        weight=rw, concurrency_group=rg,
    )
    return _PreparedEnqueueItem(store, intake, state, merged_deps, is_queueable)


def enqueue_and_dispatch(
    run_dirs: Sequence[Path], *, after_refs: Sequence[str], config_path: Path | None, single_mode: bool = False,
) -> dict[str, Any]:
    """Validate, enqueue frozen/queued runs, and dispatch eligible workers under `scheduler.lock`."""
    resolved_dirs = list(dict.fromkeys(Path(d).expanduser().resolve() for d in run_dirs))
    if not resolved_dirs:
        raise QueueValidationError("At least one --run directory is required", code="INVALID_ARGUMENTS")

    defaults_queue, repo_configs, qstore = _load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        resolved_after, pending_after = _resolve_after_refs(after_refs)
        snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path)
        _mark_live_supervisors(snapshots)
        runs_by_id = {snap.run_id: snap for snap in snapshots}
        _merge_pending_after(pending_after, runs_by_id, ambiguous_ids)
        prepared = [_validate_enqueue_target(d, resolved_after, runs_by_id, ambiguous_ids, repo_configs, config_path) for d in resolved_dirs]
        direct_recovery = [item for item in prepared if not item.is_queueable]
        if direct_recovery:
            cur_plan = _qs.evaluate_queue_and_plan(snapshots, max_concurrent_runs=defaults_queue.max_concurrent_runs, ambiguous_ids=ambiguous_ids)
            used_w, busy_repos = cur_plan.status.used_weight, {r["repo"] for r in cur_plan.status.running}
            busy_groups = {r["concurrency_group"] for r in cur_plan.status.running if r.get("concurrency_group")}
            for item in direct_recovery:
                if item.merged_deps and _qs.trace_dependency_blockers(item.merged_deps, runs_by_id, self_run_id=item.state.run_id, ambiguous_ids=ambiguous_ids)[0] is not None:
                    raise QueueValidationError(f"upstream dependencies not MERGED for {item.state.run_id}", code="DEPENDENCY_NOT_SATISFIED")
                rw, rg = _resolve_run_resources(item.state.repo_name, item.state.run_id, item.store.run_dir, repo_configs, runs_by_id, config_path, item.intake)
                if (blk := _slot_block_reason(item.state.repo_name, rw, rg, busy_repos, busy_groups, used_w, defaults_queue.max_concurrent_runs)) is not None:
                    raise QueueValidationError(f"Direct recovery blocked ({blk}) for {item.state.repo_name}", code=blk)
                used_w += rw
                busy_repos.add(item.state.repo_name)
                if rg:
                    busy_groups.add(rg)

        _persist_pending_after(qstore, pending_after)
        now = _utc_now_iso()
        with contextlib.ExitStack() as lock_stack:
            for item in sorted(prepared, key=lambda it: it.state.run_id):
                lock_stack.enter_context(_acquire_worker_lock(item.store))
                cur_state = item.store.load_state()
                if cur_state.state != item.state.state or cur_state.updated_at != item.state.updated_at:
                    raise QueueValidationError(f"Run state changed concurrently during enqueue: {cur_state.state.value}", code="CONCURRENT_STATE_CHANGE")
                item.intake, item.state = item.store.load_intake(), cur_state
            for item in prepared:
                if item.is_queueable:
                    queued_state = _qs.enqueue_run(item.state, queued_at=now, depends_on=item.merged_deps)
                    if item.intake.depends_on != queued_state.depends_on:
                        item.intake.depends_on = list(queued_state.depends_on)
                        item.store.save_intake(item.intake)
                    item.store.save_state(queued_state)
                    _clear_stale_pid_files(item.store.run_dir)
                    item.state = queued_state
                elif item.merged_deps != item.state.depends_on:
                    item.state.depends_on = item.intake.depends_on = list(item.merged_deps)
                    item.store.save_intake(item.intake)
                    item.store.save_state(item.state)
                _upsert_registry_preserving_dispatch(qstore, run_id=item.state.run_id, repo_name=item.state.repo_name, run_dir=item.store.run_dir)

        dispatched: list[dict[str, Any]] = []
        for item in direct_recovery:
            pid, log_path = spawn_detached_worker(item.store.run_dir, config_path)
            qstore.mark_dispatched(item.state.run_id, pid, _utc_now_iso())
            dispatched.append({"run_id": item.state.run_id, "repo": item.state.repo_name, "pid": pid, "log_path": str(log_path), "run_dir": str(item.store.run_dir)})

        queued_dispatched, plan = _dispatch_locked(qstore, defaults_queue, repo_configs, config_path)
        dispatched.extend(queued_dispatched)
        dispatched_by_id = {d["run_id"]: d for d in dispatched}

        for item in prepared:
            rid = item.state.run_id
            if item.is_queueable and rid not in dispatched_by_id and rid in plan.blocked_reasons:
                reason = plan.blocked_reasons[rid]
                if item.state.queue_block_reason != reason:
                    with contextlib.suppress(RunLockError, StoreCorruptionError, OSError), item.store.acquire_lock():
                        cur_st = item.store.load_state()
                        if cur_st.state == State.QUEUED and cur_st.updated_at == item.state.updated_at:
                            cur_st.queue_block_reason, cur_st.updated_at = reason, _utc_now_iso()
                            item.store.save_state(cur_st)
                            item.state = cur_st

        queued_by_id = {q.run_id: q for q in plan.status.queued}
        if single_mode and len(prepared) == 1:
            target, rid = prepared[0], prepared[0].state.run_id
            if (rec := dispatched_by_id.get(rid)) is not None:
                return {"ok": True, "run_id": rid, "run_dir": str(target.store.run_dir), "pid": rec["pid"], "log_path": rec["log_path"], "state": target.state.state.value, "queued": False}
            qv = queued_by_id.get(rid)
            return {"ok": True, "run_id": rid, "run_dir": str(target.store.run_dir), "state": State.QUEUED.value, "queued": True, "blocking_reason": qv.blocking_reason if qv else plan.blocked_reasons.get(rid), "blocking_runs": qv.blocking_runs if qv else [], "dispatched": dispatched}

        enqueued_ids = [item.state.run_id for item in prepared]
        queued_summary = [
            {"run_id": q.run_id, "repo": q.repo, "blocking_reason": q.blocking_reason, "blocking_runs": q.blocking_runs}
            for q in plan.status.queued if q.run_id in set(enqueued_ids) and q.run_id not in dispatched_by_id
        ]
        return {"ok": True, "enqueued": enqueued_ids, "dispatched": dispatched, "queued": queued_summary}


def handle_resume_dispatch(paused_state: RunState, resumed_state: RunState, run_dir: Path, *, config_path: Path | None) -> dict[str, Any]:
    """Dispatch a resumed run immediately or park it in `QUEUED`; call AFTER releasing `worker.lock`."""
    defaults_queue, repo_configs, qstore = _load_queue_context(config_path)
    resolved_dir = Path(run_dir).expanduser().resolve()
    store = RunStore(resolved_dir)
    with qstore.acquire_scheduler_lock():
        if _is_run_actively_locked(store):
            raise QueueValidationError(f"Run lock already held: {store.lock_path}", code="RUN_ALREADY_LOCKED")
        current_state = store.load_state()
        if current_state.state != paused_state.state or current_state.updated_at != paused_state.updated_at:
            raise QueueValidationError(f"Run state changed concurrently during resume: {current_state.state.value}", code="CONCURRENT_STATE_CHANGE")
        snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path)
        _mark_live_supervisors(snapshots)
        by_id = {s.run_id: s for s in snapshots}
        _assert_unique_run_id(resumed_state.run_id, resolved_dir, by_id, ambiguous_ids)
        self_snap = by_id.get(resumed_state.run_id)
        if self_snap is not None and (self_snap.is_locked or self_snap.dispatched_pid is not None):
            raise QueueValidationError(f"Run already dispatched or locked: {resumed_state.run_id}", code="RUN_ALREADY_LOCKED")
        other_snaps = [s for s in snapshots if s.run_id != resumed_state.run_id]
        current_plan = _qs.evaluate_queue_and_plan(other_snaps, max_concurrent_runs=defaults_queue.max_concurrent_runs, ambiguous_ids=ambiguous_ids)
        used_weight, busy_repos = current_plan.status.used_weight, {r["repo"] for r in current_plan.status.running}
        busy_groups = {r["concurrency_group"] for r in current_plan.status.running if r.get("concurrency_group")}
        repo_weight, repo_group = _resolve_run_resources(resumed_state.repo_name, resumed_state.run_id, resolved_dir, repo_configs, by_id, config_path)
        block_reason, _, _ = _qs.trace_dependency_blockers(resumed_state.depends_on, by_id, self_run_id=resumed_state.run_id, ambiguous_ids=ambiguous_ids)
        if block_reason is None:
            block_reason = _slot_block_reason(resumed_state.repo_name, repo_weight, repo_group, busy_repos, busy_groups, used_weight, defaults_queue.max_concurrent_runs)

        now = _utc_now_iso()

        def _commit_resumed(next_st: RunState) -> None:
            with _acquire_worker_lock(store):
                cur = store.load_state()
                if cur.state != paused_state.state or cur.updated_at != paused_state.updated_at:
                    raise QueueValidationError(f"Run state changed concurrently during resume: {cur.state.value}", code="CONCURRENT_STATE_CHANGE")
                store.save_state(next_st)

        if block_reason is None:
            resumed_state.queued_at = resumed_state.queue_block_reason = None
            if resumed_state.state != State.QUEUED:
                resumed_state.resume_target_state = None
            resumed_state.updated_at = now
            _commit_resumed(resumed_state)
            _upsert_registry_preserving_dispatch(qstore, run_id=resumed_state.run_id, repo_name=resumed_state.repo_name, run_dir=resolved_dir)
            try:
                pid, log_path = spawn_detached_worker(resolved_dir, config_path)
            except Exception:
                with contextlib.suppress(RunLockError, StoreCorruptionError, OSError), store.acquire_lock():
                    cur = store.load_state()
                    if cur.state == resumed_state.state and cur.updated_at == now:
                        store.save_state(paused_state)
                raise
            qstore.mark_dispatched(resumed_state.run_id, pid, _utc_now_iso())
            return {"ok": True, "run_id": resumed_state.run_id, "state": resumed_state.state.value, "queued": False, "pid": pid, "log_path": str(log_path)}

        queued_state = _qs.park_resumed_in_queue(paused_state, resumed_state, queued_at=now, block_reason=block_reason)
        _commit_resumed(queued_state)
        _clear_stale_pid_files(resolved_dir)
        _upsert_registry_preserving_dispatch(qstore, run_id=queued_state.run_id, repo_name=queued_state.repo_name, run_dir=resolved_dir)
        return {"ok": True, "run_id": queued_state.run_id, "state": State.QUEUED.value, "queued": True, "resume_target_state": queued_state.resume_target_state.value if queued_state.resume_target_state else None, "blocking_reason": block_reason}


def on_worker_exit(run_dir: Path, final_state: RunState, repo_cfg: RepoConfig, *, config_path: Path | None) -> dict[str, Any]:
    """Post-exit auto-pull + zero-daemon relay dispatch; call AFTER releasing `worker.lock`."""
    auto_pull: dict[str, Any] | None = None
    if final_state.state == State.MERGED and repo_cfg.queue.auto_pull_on_merge:
        ok, detail = _qst.fast_forward_main_repo(Path(repo_cfg.root), repo_cfg.base_branch, log_path=Path(run_dir) / "logs" / "post-merge-pull.log")
        auto_pull = {"ok": ok, "detail": detail}

    defaults_queue, repo_configs, qstore = _load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        qstore.clear_dispatched(final_state.run_id)
        dispatched, _ = _dispatch_locked(qstore, defaults_queue, repo_configs, config_path)
    return {"auto_pull": auto_pull, "dispatched": dispatched}


def trigger_dispatch(*, config_path: Path | None, clear_run_id: str | None = None, clear_run_ids: Sequence[str] = ()) -> dict[str, Any]:
    """Manually reconcile the queue and dispatch any eligible runs under `scheduler.lock`."""
    defaults_queue, repo_configs, qstore = _load_queue_context(config_path)
    clear_ids = [rid for rid in dict.fromkeys((*( [clear_run_id] if clear_run_id else ()), *clear_run_ids)) if rid]
    with qstore.acquire_scheduler_lock():
        for rid in clear_ids:
            qstore.clear_dispatched(rid)
        dispatched, plan = _dispatch_locked(qstore, defaults_queue, repo_configs, config_path, exclude_run_ids=frozenset(clear_ids))
        return {"ok": True, "dispatched": dispatched, "queued_count": max(0, plan.status.queued_count - len(dispatched)), "running_count": plan.status.running_count + len(dispatched)}


def attach_dependencies_locked(store: RunStore, after_refs: Sequence[str], *, config_path: Path | None, expected_states: set[State] | None = None, require_satisfied: bool = False) -> list[str]:
    """Atomically validate DAG, persist `depends_on`, and register under `scheduler.lock`."""
    _, repo_configs, qstore = _load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        if _is_run_actively_locked(store):
            raise QueueValidationError(f"Run lock already held: {store.lock_path}", code="RUN_ALREADY_LOCKED")
        with _acquire_worker_lock(store):
            intake, state = store.load_intake(), store.load_state()
            if expected_states is not None and state.state not in expected_states:
                raise QueueValidationError(f"Cannot update dependencies in state {state.state.value}", code="INVALID_STATE")
            resolved_after, pending_after = _resolve_after_refs(after_refs)
            merged = _qs.merge_depends_on(state.depends_on, resolved_after)
            snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path)
            by_id = {snap.run_id: snap for snap in snapshots}
            _merge_pending_after(pending_after, by_id, ambiguous_ids)
            _assert_unique_run_id(state.run_id, store.run_dir, by_id, ambiguous_ids)
            if (self_snap := by_id.get(state.run_id)) is not None and self_snap.dispatched_pid is not None:
                raise QueueValidationError(f"Run already dispatched or locked: {state.run_id}", code="RUN_ALREADY_LOCKED")
            if merged:
                merged = _qs.validate_dag_dependencies(state.run_id, merged, by_id, ambiguous_ids)
            if require_satisfied and merged and (unsatisfied := [d for d in merged if d not in by_id or by_id[d].corrupt_error is not None or by_id[d].state != State.MERGED]):
                raise QueueValidationError(f"upstream dependencies not MERGED: {', '.join(unsatisfied)}", code="DEPENDENCY_NOT_SATISFIED")
            if merged != state.depends_on or merged != intake.depends_on:
                state.depends_on, intake.depends_on, state.updated_at = list(merged), list(merged), _utc_now_iso()
                store.save_intake(intake)
                store.save_state(state)
            _persist_pending_after(qstore, pending_after)
            _upsert_registry_preserving_dispatch(qstore, run_id=state.run_id, repo_name=state.repo_name, run_dir=store.run_dir)
            return merged


def get_queue_status(*, repo_filter: str | None = None, config_path: Path | None = None) -> dict[str, Any]:
    """Return global or repo-filtered queue status under `scheduler.lock`."""
    defaults_queue, repo_configs, qstore = _load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path)
        _mark_live_supervisors(snapshots)
        status = _qs.build_queue_status(snapshots, max_concurrent_runs=defaults_queue.max_concurrent_runs, repo_filter=repo_filter, ambiguous_ids=ambiguous_ids)
        return {"ok": True, **status.to_dict()}


def assert_foreground_dependencies_satisfied(run_dir: Path, state: RunState, *, config_path: Path | None) -> None:
    """Reject foreground execution if any upstream dependency is ambiguous or not `MERGED`."""
    del run_dir
    if not state.depends_on:
        return
    _, repo_configs, qstore = _load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path)
        by_id = {snap.run_id: snap for snap in snapshots if snap.run_id not in ambiguous_ids}
        if amb_deps := [d for d in state.depends_on if d in ambiguous_ids]:
            raise QueueValidationError(f"Ambiguous upstream dependencies: {', '.join(amb_deps)}", code="AMBIGUOUS_DEPENDENCY")
        if unsatisfied := [d for d in state.depends_on if d not in by_id or by_id[d].corrupt_error is not None or by_id[d].state != State.MERGED]:
            raise QueueValidationError(f"upstream dependencies not MERGED: {', '.join(unsatisfied)}", code="DEPENDENCY_NOT_SATISFIED")
