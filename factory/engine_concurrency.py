"""L4 phase-aware concurrency coordination: pre-verify merge wait, verify slots, serial merge, metrics."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory.concurrency_models import PhaseWaitState
from factory.models import RepoConfig, RunState, group_scope
from factory.operation_locks import acquire_operation
from factory.phase_locks import (
    MergeLockAcquisition,
    PhaseLockManager,
    PreVerifyWaitResult,
    VerifySlotAcquisition,
)
from factory.queue_store import resolve_queue_dir
from factory.repo_identity import resolve_repo_identity

__all__ = [
    "finalize_interrupted_phase_wait",
    "hold_merge_lock",
    "hold_operation",
    "hold_verify_slot",
    "record_auto_rebase",
    "record_baseline_rereview",
    "record_baseline_reverify",
    "record_conflict_escalation",
    "record_queued_wait",
    "resolve_engine_phase_locks",
    "run_pre_verify_merge_wait",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _record_event_once(state: RunState, event_key: str) -> bool:
    keys = state.concurrency_metrics.counted_event_keys
    if event_key in keys:
        return False
    keys.append(event_key)
    return True


def resolve_engine_phase_locks(
    repo_cfg: RepoConfig,
    *,
    queue_dir: Path | None = None,
    phase_locks: PhaseLockManager | None = None,
) -> PhaseLockManager:
    """Resolve PhaseLockManager from explicit injection, queue_dir, or repo queue defaults."""
    if phase_locks is not None:
        return phase_locks
    effective_dir = queue_dir if queue_dir is not None else resolve_queue_dir(repo_cfg.queue)
    return PhaseLockManager(effective_dir)


def record_queued_wait(state: RunState, *, now_iso: str) -> None:
    """Accumulate queued wait duration once per queued_at timestamp."""
    if not state.queued_at:
        return
    if not _record_event_once(state, f"queued_wait:{state.queued_at}"):
        return
    start_dt = _parse_iso_utc(state.queued_at)
    end_dt = _parse_iso_utc(now_iso)
    if start_dt is None or end_dt is None:
        return
    elapsed = max(0.0, (end_dt - start_dt).total_seconds())
    state.concurrency_metrics.queued_wait_sec += elapsed


def _save_wait(ctx: Any, state: RunState) -> None:
    ctx.save_state(state)
    if probe := getattr(ctx, "probe", None):
        if state.phase_wait:
            probe.record(state, state.phase_wait.kind)
        else:
            probe.clear()


def run_pre_verify_merge_wait(
    ctx: Any,
    wt: Path,
    base: str,
    state: RunState,
) -> PreVerifyWaitResult:
    """Wait at most once for an active same-repo merge before acquiring a verify slot (RF-3)."""
    metrics = state.concurrency_metrics
    if metrics.pre_verify_merge_wait_completed:
        return PreVerifyWaitResult(
            waited=False, waited_sec=0.0, reason="already_completed", target_holder=None
        )
    if ctx.phase_locks is None:
        return PreVerifyWaitResult(
            waited=False, waited_sec=0.0, reason="no_phase_locks", target_holder=None
        )
    repo_id, _ = resolve_repo_identity(wt)
    if repo_id is None:
        return PreVerifyWaitResult(
            waited=False, waited_sec=0.0, reason="identity_unresolved", target_holder=None
        )

    entered_wait = False
    wait_t0 = 0.0
    finalized = False

    def _on_wait_start(holders: list[str]) -> None:
        nonlocal entered_wait, wait_t0
        entered_wait = True
        wait_t0 = ctx.clock_fn()
        metrics.pre_verify_merge_wait_completed = True
        metrics.pre_verify_merge_waited = True
        metrics.pre_verify_merge_wait_reason = "waiting"
        state.phase_wait = PhaseWaitState(
            kind="PRE_VERIFY_MERGE_WAIT",
            started_at=_utc_now_iso(),
            holders=list(holders),
            resource_key=repo_id,
            reason="waiting_for_active_merge",
        )
        _save_wait(ctx, state)

    try:
        res: PreVerifyWaitResult = ctx.phase_locks.wait_for_active_merge(
            repo_id,
            base,
            max_wait_sec=ctx.repo_cfg.queue.pre_verify_merge_wait_sec,
            self_run_id=state.run_id,
            on_wait_start=_on_wait_start,
            clock_fn=ctx.clock_fn,
            sleep_fn=ctx.sleep_fn,
        )
        if res.waited or entered_wait:
            state.phase_wait = None
            metrics.pre_verify_merge_wait_completed = True
            metrics.pre_verify_merge_waited = True
            metrics.pre_verify_merge_wait_reason = res.reason
            metrics.pre_verify_merge_wait_sec += res.waited_sec
            finalized = True
            _save_wait(ctx, state)
        elif not metrics.pre_verify_merge_waited:
            metrics.pre_verify_merge_wait_reason = res.reason
        return res
    finally:
        if entered_wait and not finalized:
            state.phase_wait = None
            metrics.pre_verify_merge_wait_sec += max(0.0, ctx.clock_fn() - wait_t0)
            metrics.pre_verify_merge_wait_reason = "interrupted"
            with contextlib.suppress(Exception):
                _save_wait(ctx, state)


@contextmanager
def hold_verify_slot(
    ctx: Any,
    wt: Path,
    state: RunState,
) -> Iterator[VerifySlotAcquisition | None]:
    """Acquire a global verification slot while persisting/clearing phase_wait and wait metrics."""
    if ctx.phase_locks is None:
        yield None
        return
    repo_id, _ = resolve_repo_identity(wt)
    wait_started = False
    wait_t0 = 0.0
    recorded = False

    def _on_wait_start(holders: list[str]) -> None:
        nonlocal wait_started, wait_t0
        wait_started = True
        wait_t0 = ctx.clock_fn()
        state.phase_wait = PhaseWaitState(
            kind="WAITING_VERIFY_SLOT",
            started_at=_utc_now_iso(),
            holders=list(holders),
            resource_key="verify_slot",
            reason="waiting_for_verify_slot",
        )
        _save_wait(ctx, state)

    def _on_wait_poll(holders: list[str]) -> None:
        if state.phase_wait is not None and state.phase_wait.holders != list(holders):
            state.phase_wait.holders = list(holders)
            _save_wait(ctx, state)

    try:
        with ctx.phase_locks.acquire_verify_slot(
            ctx.repo_cfg.queue.max_concurrent_verifications,
            run_id=state.run_id,
            repo_name=state.repo_name,
            repo_identity=repo_id or str(wt),
            on_wait_start=_on_wait_start,
            on_wait_poll=_on_wait_poll,
            clock_fn=ctx.clock_fn,
            sleep_fn=ctx.sleep_fn,
        ) as acq:
            if wait_started or state.phase_wait is not None:
                state.phase_wait = None
                state.concurrency_metrics.verify_slot_wait_sec += acq.waited_sec
                recorded = True
                _save_wait(ctx, state)
            yield acq
    finally:
        if wait_started and not recorded:
            state.phase_wait = None
            state.concurrency_metrics.verify_slot_wait_sec += max(0.0, ctx.clock_fn() - wait_t0)
            with contextlib.suppress(Exception):
                _save_wait(ctx, state)


def _record_operation_wait(state: RunState, kind: str, elapsed: float) -> None:
    if kind == "WAITING_GROUP_LOCK":
        state.concurrency_metrics.group_lock_wait_sec += max(0.0, elapsed)
    elif kind == "WAITING_VERIFY_SLOT":
        state.concurrency_metrics.verify_slot_wait_sec += max(0.0, elapsed)


@contextmanager
def hold_operation(ctx: Any, wt: Path, state: RunState, operation: str) -> Iterator[tuple[int, ...]]:
    """Keep each wait segment and its metric in the same atomic state update."""
    queue = ctx.repo_cfg.queue
    group = (queue.concurrency_group or "").strip()
    if group_scope(group, queue.group_policies) != "operation":
        if operation == "verify":
            with hold_verify_slot(ctx, wt, state):
                yield ()
        else:
            yield ()
        return
    if ctx.phase_locks is None:
        raise ValueError("operation scope requires a phase lock manager")

    repo_id, _ = resolve_repo_identity(wt)
    started: float | None = None

    def settle(now: float) -> None:
        nonlocal started
        if started is not None and state.phase_wait is not None:
            _record_operation_wait(state, state.phase_wait.kind, now - started)
            state.phase_wait = None
            started = None

    def on_wait(kind: str, holders: list[str]) -> None:
        nonlocal started
        pw = state.phase_wait
        if started is not None and pw is not None and pw.kind == kind:
            if pw.holders == holders:
                return
            pw.holders = list(holders)
        else:
            now = ctx.clock_fn()
            settle(now)
            is_group = kind == "WAITING_GROUP_LOCK"
            state.phase_wait = PhaseWaitState(
                kind=kind, started_at=_utc_now_iso(), holders=list(holders),
                resource_key=group if is_group else "verify_slot",
                reason="waiting_for_group_lock" if is_group else "waiting_for_verify_slot",
                group=group, operation=operation,
            )
            started = now
        _save_wait(ctx, state)

    try:
        with acquire_operation(
            ctx.phase_locks, group=group, operation=operation, run_id=state.run_id,
            repo_name=state.repo_name, repo_identity=repo_id or str(wt),
            max_slots=queue.max_concurrent_verifications, on_wait=on_wait, sleep_fn=ctx.sleep_fn,
        ) as fds:
            if started is not None:
                settle(ctx.clock_fn())
                _save_wait(ctx, state)
            yield fds
    finally:
        if started is not None:
            settle(ctx.clock_fn())
            with contextlib.suppress(Exception):
                _save_wait(ctx, state)


@contextmanager
def hold_merge_lock(
    ctx: Any,
    wt: Path,
    base: str,
    state: RunState,
) -> Iterator[MergeLockAcquisition | None]:
    """Acquire per-repo serial MERGING lock; fail closed with ValueError if identity unresolved."""
    repo_id, err = resolve_repo_identity(wt)
    if repo_id is None:
        raise ValueError(err or f"Unable to resolve canonical repo identity for {wt}")
    if ctx.phase_locks is None:
        yield None
        return

    wait_started = False
    wait_t0 = 0.0
    recorded = False

    def _on_wait_start(holders: list[str]) -> None:
        nonlocal wait_started, wait_t0
        wait_started = True
        wait_t0 = ctx.clock_fn()
        state.phase_wait = PhaseWaitState(
            kind="WAITING_MERGE_LOCK",
            started_at=_utc_now_iso(),
            holders=list(holders),
            resource_key=repo_id,
            reason="waiting_for_merge_lock",
        )
        _save_wait(ctx, state)

    def _on_wait_poll(holders: list[str]) -> None:
        if state.phase_wait is not None and state.phase_wait.holders != list(holders):
            state.phase_wait.holders = list(holders)
            _save_wait(ctx, state)

    try:
        with ctx.phase_locks.acquire_merge_lock(
            repo_id,
            run_id=state.run_id,
            repo_name=state.repo_name,
            base_branch=base,
            on_wait_start=_on_wait_start,
            on_wait_poll=_on_wait_poll,
            clock_fn=ctx.clock_fn,
            sleep_fn=ctx.sleep_fn,
        ) as acq:
            if wait_started or state.phase_wait is not None:
                state.phase_wait = None
                state.concurrency_metrics.merge_lock_wait_sec += acq.waited_sec
                recorded = True
                _save_wait(ctx, state)
            yield acq
    finally:
        if wait_started and not recorded:
            state.phase_wait = None
            state.concurrency_metrics.merge_lock_wait_sec += max(0.0, ctx.clock_fn() - wait_t0)
            with contextlib.suppress(Exception):
                _save_wait(ctx, state)


def record_auto_rebase(state: RunState, *, old_sha: str, new_sha: str, kind: str) -> bool:
    """Count a real auto-rebase once (no-op rebases where old_sha == new_sha never count)."""
    before, after = old_sha.strip(), new_sha.strip()
    if not before or not after or before == after:
        return False
    if not _record_event_once(state, f"auto_rebase:{kind}:{before}:{after}"):
        return False
    state.concurrency_metrics.auto_rebase_count += 1
    return True


def record_baseline_reverify(state: RunState, *, head_sha: str) -> bool:
    """Count a post-MERGING_REBASE baseline reverify once per HEAD SHA."""
    sha = head_sha.strip()
    if not sha or not _record_event_once(state, f"baseline_reverify:{sha}"):
        return False
    state.concurrency_metrics.baseline_reverify_count += 1
    return True


def record_baseline_rereview(state: RunState, *, head_sha: str) -> bool:
    """Count a fresh baseline re-review once per HEAD SHA and clear awaiting_baseline_rereview."""
    sha = head_sha.strip()
    state.concurrency_metrics.awaiting_baseline_rereview = False
    if not sha or not _record_event_once(state, f"baseline_rereview:{sha}"):
        return False
    state.concurrency_metrics.baseline_rereview_count += 1
    return True


def record_conflict_escalation(state: RunState, *, key: str) -> bool:
    """Count a real merge/rebase conflict escalation once per dedup key."""
    clean = key.strip()
    if not clean or not _record_event_once(state, f"conflict:{clean}"):
        return False
    state.concurrency_metrics.conflict_escalation_count += 1
    return True


def finalize_interrupted_phase_wait(
    state: RunState,
    *,
    now_iso: str,
    max_pre_verify_wait_sec: int,
) -> None:
    """Recover unfinished waits from persisted UTC timestamps under the worker lock."""
    metrics = state.concurrency_metrics
    pw = state.phase_wait
    if pw is not None and pw.kind in {"WAITING_GROUP_LOCK", "WAITING_VERIFY_SLOT"}:
        start_dt = _parse_iso_utc(pw.started_at)
        end_dt = _parse_iso_utc(now_iso)
        if start_dt is not None and end_dt is not None:
            _record_operation_wait(state, pw.kind, (end_dt - start_dt).total_seconds())
        state.phase_wait = None
        return
    is_pre_wait = (
        metrics.pre_verify_merge_wait_reason == "waiting"
        or (pw is not None and pw.kind == "PRE_VERIFY_MERGE_WAIT")
    )
    if not is_pre_wait:
        return
    metrics.pre_verify_merge_wait_completed = True
    metrics.pre_verify_merge_waited = True
    metrics.pre_verify_merge_wait_reason = "interrupted"
    if pw is not None and pw.kind == "PRE_VERIFY_MERGE_WAIT" and pw.started_at:
        start_dt = _parse_iso_utc(pw.started_at)
        end_dt = _parse_iso_utc(now_iso)
        if start_dt is not None and end_dt is not None:
            elapsed = max(0.0, (end_dt - start_dt).total_seconds())
            cap = float(max(0, max_pre_verify_wait_sec))
            metrics.pre_verify_merge_wait_sec += min(elapsed, cap)
