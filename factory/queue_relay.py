"""L4 zero-daemon cross-repo DAG queue relay, detached worker spawn, and dispatch coordinator."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from factory import queue_relay_helpers as _qrh
from factory import queue_scheduler as _qs
from factory import queue_store as _qst
from factory import watchdog
from factory.caller_title import sync_caller_title
from factory.models import IntakeSpec, QueueConfig, RepoConfig, RunState
from factory.queue_models import (
    QueueRegistryEntry,
    QueueRunSnapshot,
    QueueStatusSnapshot,
    QueueValidationError,
)
from factory.queue_policy import CapacityTracker
from factory.queue_store import QueueStore, resolve_queue_dir
from factory.states import PAUSED_STATES, TERMINAL_STATES, State
from factory.store import RunLockError, RunStore, StoreCorruptionError

__all__ = [
    "QueueRegistryEntry", "assert_foreground_dependencies_satisfied", "attach_dependencies_locked",
    "enqueue_and_dispatch", "get_queue_status", "handle_resume_dispatch", "on_worker_exit",
    "register_and_validate_dependencies", "resolve_queue_dir", "spawn_detached_worker", "trigger_dispatch",
]


def _clear_stale_pid_files(run_dir: Path) -> None:
    for name in (watchdog.WORKER_PID_FILE, watchdog.SUPERVISOR_PID_FILE):
        with contextlib.suppress(OSError):
            (run_dir / name).unlink()


@contextlib.contextmanager
def _acquire_worker_lock(store: RunStore) -> Iterator[None]:
    try:
        with store.acquire_lock():
            yield
    except RunLockError as exc:
        raise QueueValidationError(str(exc), code="RUN_ALREADY_LOCKED") from exc


def _assert_unique_run_id(run_id: str, run_dir: Path, runs_by_id: dict[str, QueueRunSnapshot], ambiguous_ids: dict[str, list[str]]) -> None:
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
    snapshot: QueueRunSnapshot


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


def _merge_pending_after(pending: Sequence[tuple[str, str, Path, RunState]], by_id: dict[str, QueueRunSnapshot], ambiguous_ids: dict[str, list[str]]) -> None:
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
        _qrh.upsert_registry_preserving_dispatch(qstore, run_id=rid, repo_name=rname, run_dir=rdir)


def register_and_validate_dependencies(
    run_id: str, repo_name: str, run_dir: Path, existing_deps: Sequence[str],
    after_refs: Sequence[str], *, config_path: Path | None, register_entry: bool = True,
) -> list[str]:
    """Validate DAG dependencies under `scheduler.lock` and optionally register the run."""
    defaults_queue, repo_configs, qstore = _qrh.load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        resolved_after, pending_after = _resolve_after_refs(after_refs)
        merged_deps = _qs.merge_depends_on(existing_deps, resolved_after)
        snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path, default_max_per_repo=defaults_queue.max_concurrent_runs_per_repo)
        _qrh.mark_live_supervisors(snapshots)
        by_id = {s.run_id: s for s in snapshots}
        _merge_pending_after(pending_after, by_id, ambiguous_ids)
        _assert_unique_run_id(run_id, run_dir, by_id, ambiguous_ids)
        validated = _qs.validate_dag_dependencies(run_id, merged_deps, by_id, ambiguous_ids) if merged_deps else []
        if register_entry:
            _persist_pending_after(qstore, pending_after)
            _qrh.upsert_registry_preserving_dispatch(qstore, run_id=run_id, repo_name=repo_name, run_dir=run_dir)
        return validated


def _dispatch_locked(
    qstore: QueueStore, defaults_queue: QueueConfig, repo_configs: dict[str, RepoConfig], config_path: Path | None,
    *, exclude_run_ids: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], QueueStatusSnapshot, dict[str, Exception]]:
    """Evaluate queue and spawn eligible workers while holding `scheduler.lock`."""
    snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path, default_max_per_repo=defaults_queue.max_concurrent_runs_per_repo)
    _qrh.mark_live_supervisors(snapshots, exclude_run_ids=exclude_run_ids)
    status = _qs.evaluate_queue_and_plan(
        snapshots, max_concurrent_runs=defaults_queue.max_concurrent_runs,
        max_concurrent_runs_per_repo=defaults_queue.max_concurrent_runs_per_repo,
        ambiguous_ids=ambiguous_ids, exclude_run_ids=exclude_run_ids,
    ).status
    dispatched: list[dict[str, Any]] = []
    dispatch_errors: dict[str, Exception] = {}
    for item in status.queued:
        if not item.eligible or item.run_id in ambiguous_ids:
            continue
        run_dir = Path(item.run_dir)
        try:
            _qrh.upsert_registry_preserving_dispatch(qstore, run_id=item.run_id, repo_name=item.repo, run_dir=run_dir)
            pid, log_path = spawn_detached_worker(run_dir, config_path)
            qstore.mark_dispatched(item.run_id, pid, _qrh.utc_now_iso())
            dispatched.append({"run_id": item.run_id, "repo": item.repo, "pid": pid, "log_path": str(log_path), "run_dir": item.run_dir})
        except (QueueValidationError, OSError) as exc:
            dispatch_errors[item.run_id] = exc
            with contextlib.suppress(OSError):
                RunStore(run_dir).write_log("relay-error.log", f"dispatch spawn failed: {type(exc).__name__}: {exc}\n")
    return dispatched, status, dispatch_errors


def _validate_enqueue_target(
    run_dir: Path, resolved_after: Sequence[str], runs_by_id: dict[str, QueueRunSnapshot],
    ambiguous_ids: dict[str, list[str]], repo_configs: dict[str, RepoConfig], config_path: Path | None, default_max_per_repo: int,
) -> _PreparedEnqueueItem:
    store = RunStore(run_dir)
    intake, state = store.load_intake(), store.load_state()
    if state.state in {State.INTAKE, State.DESIGNING}:
        raise QueueValidationError(f"Cannot detach in state {state.state.value}; run freeze first", code="DESIGN_NOT_FROZEN")
    if state.state in PAUSED_STATES:
        raise QueueValidationError(f"Run is paused in {state.state.value}; use resume instead", code="RUN_PAUSED")
    if state.state in TERMINAL_STATES:
        raise QueueValidationError(f"Run already finished in {state.state.value}", code="RUN_ALREADY_TERMINAL")
    if _qrh.is_run_actively_locked(store):
        raise QueueValidationError(f"Run lock already held: {store.lock_path}", code="RUN_ALREADY_LOCKED")
    _assert_unique_run_id(state.run_id, run_dir, runs_by_id, ambiguous_ids)
    existing_snap = runs_by_id.get(state.run_id)
    if existing_snap is not None and existing_snap.dispatched_pid is not None:
        raise QueueValidationError(f"Run already dispatched with live worker pid={existing_snap.dispatched_pid}", code="RUN_ALREADY_LOCKED")
    merged_deps = _qs.merge_depends_on(state.depends_on, resolved_after)
    if merged_deps:
        _qs.validate_dag_dependencies(state.run_id, merged_deps, runs_by_id, ambiguous_ids)
    is_queueable = state.state in {State.DESIGN_FROZEN, State.QUEUED}
    snap = _qrh.build_candidate_snapshot(
        store, state, repo_configs, config_path=config_path, default_max_per_repo=default_max_per_repo,
        intake=intake, override_state=State.QUEUED if is_queueable else state.state, override_deps=merged_deps,
    )
    runs_by_id[state.run_id] = snap
    return _PreparedEnqueueItem(store, intake, state, merged_deps, is_queueable, snap)


def enqueue_and_dispatch(run_dirs: Sequence[Path], *, after_refs: Sequence[str], config_path: Path | None, single_mode: bool = False) -> dict[str, Any]:
    """Validate, enqueue frozen/queued runs, and dispatch eligible workers under `scheduler.lock`."""
    resolved_dirs = list(dict.fromkeys(Path(d).expanduser().resolve() for d in run_dirs))
    if not resolved_dirs:
        raise QueueValidationError("At least one --run directory is required", code="INVALID_ARGUMENTS")

    defaults_queue, repo_configs, qstore = _qrh.load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        resolved_after, pending_after = _resolve_after_refs(after_refs)
        snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path, default_max_per_repo=defaults_queue.max_concurrent_runs_per_repo)
        _qrh.mark_live_supervisors(snapshots)
        runs_by_id = {snap.run_id: snap for snap in snapshots}
        _merge_pending_after(pending_after, runs_by_id, ambiguous_ids)
        prepared = [_validate_enqueue_target(d, resolved_after, runs_by_id, ambiguous_ids, repo_configs, config_path, defaults_queue.max_concurrent_runs_per_repo) for d in resolved_dirs]
        direct_recovery = [item for item in prepared if not item.is_queueable]
        if direct_recovery:
            tracker = CapacityTracker.from_runs(
                snapshots, max_concurrent_runs=defaults_queue.max_concurrent_runs,
            )
            for item in direct_recovery:
                if item.merged_deps and _qs.trace_dependency_blockers(item.merged_deps, runs_by_id, self_run_id=item.state.run_id, ambiguous_ids=ambiguous_ids)[0] is not None:
                    raise QueueValidationError(f"upstream dependencies not MERGED for {item.state.run_id}", code="DEPENDENCY_NOT_SATISFIED")
                eligible, blk, _ = tracker.check_admission(item.snapshot, dep_reason=None, dep_blockers=[], ambiguous=(item.state.run_id in ambiguous_ids))
                if not eligible:
                    raise QueueValidationError(f"Direct recovery blocked ({blk}) for {item.state.repo_name}", code=blk or "CONCURRENCY_LIMIT")
                tracker.reserve(item.snapshot)

        _persist_pending_after(qstore, pending_after)
        now = _qrh.utc_now_iso()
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
                _qrh.upsert_registry_preserving_dispatch(qstore, run_id=item.state.run_id, repo_name=item.state.repo_name, run_dir=item.store.run_dir)

        seen_callers: set[str] = set()
        for item in prepared:
            cid = (item.state.caller_agent_id or "").strip()
            if cid and cid not in seen_callers:
                seen_callers.add(cid)
                sync_caller_title(
                    repo_cfg=repo_configs.get(item.state.repo_name)
                    or RepoConfig(name=item.state.repo_name, root=item.intake.target_repo.root),
                    current_state=item.state,
                    store=item.store,
                    config_path=config_path,
                )

        dispatched: list[dict[str, Any]] = []
        for item in direct_recovery:
            pid, log_path = spawn_detached_worker(item.store.run_dir, config_path)
            qstore.mark_dispatched(item.state.run_id, pid, _qrh.utc_now_iso())
            dispatched.append({"run_id": item.state.run_id, "repo": item.state.repo_name, "pid": pid, "log_path": str(log_path), "run_dir": str(item.store.run_dir)})

        queued_dispatched, status, dispatch_errors = _dispatch_locked(qstore, defaults_queue, repo_configs, config_path)
        dispatched.extend(queued_dispatched)
        dispatched_by_id = {d["run_id"]: d for d in dispatched}
        queued_by_id = {q.run_id: q for q in status.queued}

        for item in prepared:
            rid = item.state.run_id
            qv = queued_by_id.get(rid)
            reason = None if qv is None or qv.eligible else qv.blocking_reason
            if item.is_queueable and rid not in dispatched_by_id and reason is not None and item.state.queue_block_reason != reason:
                with contextlib.suppress(RunLockError, StoreCorruptionError, OSError), item.store.acquire_lock():
                    cur_st = item.store.load_state()
                    if cur_st.state == State.QUEUED and cur_st.updated_at == item.state.updated_at:
                        cur_st.queue_block_reason, cur_st.updated_at = reason, _qrh.utc_now_iso()
                        item.store.save_state(cur_st)
                        item.state = cur_st

        if single_mode and len(prepared) == 1:
            target, rid = prepared[0], prepared[0].state.run_id
            if (dispatch_exc := dispatch_errors.get(rid)) is not None:
                raise dispatch_exc
            if (rec := dispatched_by_id.get(rid)) is not None:
                return {"ok": True, "run_id": rid, "run_dir": str(target.store.run_dir), "pid": rec["pid"], "log_path": rec["log_path"], "state": target.state.state.value, "queued": False}
            qv = queued_by_id.get(rid)
            return {"ok": True, "run_id": rid, "run_dir": str(target.store.run_dir), "state": State.QUEUED.value, "queued": True, "blocking_reason": qv.blocking_reason if qv else None, "blocking_runs": qv.blocking_runs if qv else [], "dispatched": dispatched}

        enqueued_ids = [item.state.run_id for item in prepared]
        enqueued_set = set(enqueued_ids)
        queued_summary = [
            {"run_id": q.run_id, "repo": q.repo, "blocking_reason": q.blocking_reason, "blocking_runs": q.blocking_runs}
            for q in status.queued if q.run_id in enqueued_set and q.run_id not in dispatched_by_id
        ]
        return {"ok": True, "enqueued": enqueued_ids, "dispatched": dispatched, "queued": queued_summary}


def handle_resume_dispatch(paused_state: RunState, resumed_state: RunState, run_dir: Path, *, config_path: Path | None) -> dict[str, Any]:
    """Dispatch a resumed run immediately or park it in `QUEUED`; call AFTER releasing `worker.lock`."""
    defaults_queue, repo_configs, qstore = _qrh.load_queue_context(config_path)
    resolved_dir = Path(run_dir).expanduser().resolve()
    store = RunStore(resolved_dir)
    with qstore.acquire_scheduler_lock():
        if _qrh.is_run_actively_locked(store):
            raise QueueValidationError(f"Run lock already held: {store.lock_path}", code="RUN_ALREADY_LOCKED")
        current_state = store.load_state()
        if current_state.state != paused_state.state or current_state.updated_at != paused_state.updated_at:
            raise QueueValidationError(f"Run state changed concurrently during resume: {current_state.state.value}", code="CONCURRENT_STATE_CHANGE")
        snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path, default_max_per_repo=defaults_queue.max_concurrent_runs_per_repo)
        _qrh.mark_live_supervisors(snapshots)
        by_id = {s.run_id: s for s in snapshots}
        _assert_unique_run_id(resumed_state.run_id, resolved_dir, by_id, ambiguous_ids)
        self_snap = by_id.get(resumed_state.run_id)
        if self_snap is not None and (self_snap.is_locked or self_snap.dispatched_pid is not None):
            raise QueueValidationError(f"Run already dispatched or locked: {resumed_state.run_id}", code="RUN_ALREADY_LOCKED")

        tracker = CapacityTracker.from_runs(
            [s for s in snapshots if s.run_id != resumed_state.run_id],
            max_concurrent_runs=defaults_queue.max_concurrent_runs,
        )
        cand = _qrh.build_candidate_snapshot(store, resumed_state, repo_configs, config_path=config_path, default_max_per_repo=defaults_queue.max_concurrent_runs_per_repo)
        dep_reason, dep_blockers, _ = _qs.trace_dependency_blockers(resumed_state.depends_on, by_id, self_run_id=resumed_state.run_id, ambiguous_ids=ambiguous_ids)
        eligible, block_reason, _ = tracker.check_admission(cand, dep_reason=dep_reason, dep_blockers=dep_blockers, ambiguous=(resumed_state.run_id in ambiguous_ids))
        now = _qrh.utc_now_iso()

        def _commit_resumed(next_st: RunState) -> None:
            with _acquire_worker_lock(store):
                cur = store.load_state()
                if cur.state != paused_state.state or cur.updated_at != paused_state.updated_at:
                    raise QueueValidationError(f"Run state changed concurrently during resume: {cur.state.value}", code="CONCURRENT_STATE_CHANGE")
                store.save_state(next_st)

        if eligible:
            resumed_state.queued_at = resumed_state.queue_block_reason = None
            if resumed_state.state != State.QUEUED:
                resumed_state.resume_target_state = None
            resumed_state.updated_at = now
            _commit_resumed(resumed_state)
            _qrh.upsert_registry_preserving_dispatch(qstore, run_id=resumed_state.run_id, repo_name=resumed_state.repo_name, run_dir=resolved_dir)
            try:
                pid, log_path = spawn_detached_worker(resolved_dir, config_path)
            except Exception:
                with contextlib.suppress(RunLockError, StoreCorruptionError, OSError), store.acquire_lock():
                    cur = store.load_state()
                    if cur.state == resumed_state.state and cur.updated_at == now:
                        store.save_state(paused_state)
                raise
            qstore.mark_dispatched(resumed_state.run_id, pid, _qrh.utc_now_iso())
            return {"ok": True, "run_id": resumed_state.run_id, "state": resumed_state.state.value, "queued": False, "pid": pid, "log_path": str(log_path)}

        queued_state = _qs.park_resumed_in_queue(paused_state, resumed_state, queued_at=now, block_reason=block_reason)
        _commit_resumed(queued_state)
        _clear_stale_pid_files(resolved_dir)
        _qrh.upsert_registry_preserving_dispatch(qstore, run_id=queued_state.run_id, repo_name=queued_state.repo_name, run_dir=resolved_dir)
        return {"ok": True, "run_id": queued_state.run_id, "state": State.QUEUED.value, "queued": True, "resume_target_state": queued_state.resume_target_state.value if queued_state.resume_target_state else None, "blocking_reason": block_reason}


def _extract_post_merge_pull(state: RunState) -> dict[str, Any] | None:
    pm = state.post_merge
    if not isinstance(pm, dict) or not isinstance(pm.get("steps"), list):
        return None
    for item in pm["steps"]:
        if isinstance(item, dict) and item.get("name") == "pull":
            return item
    return None


def on_worker_exit(run_dir: Path, final_state: RunState, repo_cfg: RepoConfig, *, config_path: Path | None) -> dict[str, Any]:
    """Post-exit auto-pull + zero-daemon relay dispatch; call AFTER releasing `worker.lock`."""
    auto_pull: dict[str, Any] | None = None
    if final_state.state == State.MERGED and repo_cfg.queue.auto_pull_on_merge:
        if (pm_pull := _extract_post_merge_pull(final_state)) is not None:
            auto_pull = {"ok": pm_pull.get("status") == "ok", "detail": str(pm_pull.get("detail") or "")}
        else:
            ok, detail = _qst.fast_forward_main_repo(Path(repo_cfg.root), repo_cfg.base_branch, log_path=Path(run_dir) / "logs" / "post-merge-pull.log")
            auto_pull = {"ok": ok, "detail": detail}

    defaults_queue, repo_configs, qstore = _qrh.load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        qstore.clear_dispatched(final_state.run_id)
        dispatched, _, _ = _dispatch_locked(qstore, defaults_queue, repo_configs, config_path)
    return {"auto_pull": auto_pull, "dispatched": dispatched}


def trigger_dispatch(*, config_path: Path | None, clear_run_id: str | None = None, clear_run_ids: Sequence[str] = ()) -> dict[str, Any]:
    """Manually reconcile the queue and dispatch any eligible runs under `scheduler.lock`."""
    defaults_queue, repo_configs, qstore = _qrh.load_queue_context(config_path)
    clear_ids = [rid for rid in dict.fromkeys((*([clear_run_id] if clear_run_id else ()), *clear_run_ids)) if rid]
    with qstore.acquire_scheduler_lock():
        for rid in clear_ids:
            qstore.clear_dispatched(rid)
        dispatched, status, _ = _dispatch_locked(qstore, defaults_queue, repo_configs, config_path, exclude_run_ids=frozenset(clear_ids))
        return {"ok": True, "dispatched": dispatched, "queued_count": max(0, status.queued_count - len(dispatched)), "running_count": status.running_count + len(dispatched)}


def attach_dependencies_locked(store: RunStore, after_refs: Sequence[str], *, config_path: Path | None, expected_states: set[State] | None = None, require_satisfied: bool = False) -> list[str]:
    """Atomically validate DAG, persist `depends_on`, and register under `scheduler.lock`."""
    defaults_queue, repo_configs, qstore = _qrh.load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        if _qrh.is_run_actively_locked(store):
            raise QueueValidationError(f"Run lock already held: {store.lock_path}", code="RUN_ALREADY_LOCKED")
        with _acquire_worker_lock(store):
            intake, state = store.load_intake(), store.load_state()
            if expected_states is not None and state.state not in expected_states:
                raise QueueValidationError(f"Cannot update dependencies in state {state.state.value}", code="INVALID_STATE")
            resolved_after, pending_after = _resolve_after_refs(after_refs)
            merged = _qs.merge_depends_on(state.depends_on, resolved_after)
            snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path, default_max_per_repo=defaults_queue.max_concurrent_runs_per_repo)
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
                state.depends_on, intake.depends_on, state.updated_at = list(merged), list(merged), _qrh.utc_now_iso()
                store.save_intake(intake)
                store.save_state(state)
            _persist_pending_after(qstore, pending_after)
            _qrh.upsert_registry_preserving_dispatch(qstore, run_id=state.run_id, repo_name=state.repo_name, run_dir=store.run_dir)
            return merged


def get_queue_status(*, repo_filter: str | None = None, config_path: Path | None = None) -> dict[str, Any]:
    """Return global or repo-filtered queue status under `scheduler.lock`."""
    defaults_queue, repo_configs, qstore = _qrh.load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path, default_max_per_repo=defaults_queue.max_concurrent_runs_per_repo)
        _qrh.mark_live_supervisors(snapshots)
        status = _qs.build_queue_status(
            snapshots, max_concurrent_runs=defaults_queue.max_concurrent_runs,
            max_concurrent_runs_per_repo=defaults_queue.max_concurrent_runs_per_repo,
            repo_filter=repo_filter, ambiguous_ids=ambiguous_ids,
        )
        return {"ok": True, **status.to_dict()}


def assert_foreground_dependencies_satisfied(run_dir: Path, state: RunState, *, config_path: Path | None) -> None:
    """Reject foreground execution if any upstream dependency is ambiguous or not `MERGED`."""
    del run_dir
    if not state.depends_on:
        return
    defaults_queue, repo_configs, qstore = _qrh.load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        snapshots, ambiguous_ids = qstore.discover_runs(repo_configs, config_path=config_path, default_max_per_repo=defaults_queue.max_concurrent_runs_per_repo)
        by_id = {snap.run_id: snap for snap in snapshots if snap.run_id not in ambiguous_ids}
        if amb_deps := [d for d in state.depends_on if d in ambiguous_ids]:
            raise QueueValidationError(f"Ambiguous upstream dependencies: {', '.join(amb_deps)}", code="AMBIGUOUS_DEPENDENCY")
        if unsatisfied := [d for d in state.depends_on if d not in by_id or by_id[d].corrupt_error is not None or by_id[d].state != State.MERGED]:
            raise QueueValidationError(f"upstream dependencies not MERGED: {', '.join(unsatisfied)}", code="DEPENDENCY_NOT_SATISFIED")
