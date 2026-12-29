"""L2 pure deterministic cross-repo DAG queue scheduler (zero IO / zero subprocess)."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any

from factory.models import RunState
from factory.queue_models import (
    DependencyBlocker,
    DispatchPlan,
    PausedOrFailedBlockerView,
    QueueItemView,
    QueueRunSnapshot,
    QueueStatusSnapshot,
    QueueValidationError,
)
from factory.queue_policy import (
    CapacityTracker,
    RepoPolicyEntry,
    effective_repo_key,
    fifo_key,
)
from factory.states import (
    PAUSED_STATES,
    InvalidTransitionError,
    State,
    assert_transition,
)

_BLOCK_SEVERITY: dict[str, int] = {
    "WAITING_DEPENDENCY": 1,
    "BLOCKED_UPSTREAM_PAUSED": 2,
    "BLOCKED_UPSTREAM_ESCALATED": 3,
    "BLOCKED_UPSTREAM_ABORTED": 4,
}
_AGGREGATED_BLOCKER_STATES: frozenset[str] = frozenset(
    {State.WAITING_HUMAN.value, State.ESCALATED.value, State.ABORTED.value, "CORRUPT", "MISSING", "AMBIGUOUS"}
)
_TERMINAL_OR_PAUSED_BLOCKER: dict[State, tuple[str, str, str]] = {
    State.ABORTED: ("BLOCKED_UPSTREAM_ABORTED", "ABORTED", "Upstream run aborted"),
    State.ESCALATED: ("BLOCKED_UPSTREAM_ESCALATED", "ESCALATED", "Upstream run escalated"),
    State.WAITING_HUMAN: (
        "BLOCKED_UPSTREAM_PAUSED",
        "WAITING_HUMAN",
        "Upstream run waiting for human decision",
    ),
}


def _require_non_empty(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def merge_depends_on(existing: Sequence[str], additions: Sequence[str]) -> list[str]:
    """Merge and deduplicate dependency run IDs while preserving order."""
    merged: list[str] = []
    seen: set[str] = set()
    for raw in (*existing, *additions):
        if not isinstance(raw, str) or not raw.strip():
            raise QueueValidationError(
                "Dependency run_id must be a non-empty string", code="INVALID_DEPENDENCY"
            )
        dep = raw.strip()
        if dep not in seen:
            seen.add(dep)
            merged.append(dep)
    return merged


def validate_dag_dependencies(
    target_run_id: str,
    depends_on: Sequence[str],
    all_runs: Mapping[str, QueueRunSnapshot],
    ambiguous_ids: Mapping[str, list[str]] | None = None,
) -> list[str]:
    """Validate dependency existence, uniqueness, self-reference, and DAG acyclicity."""
    if not isinstance(target_run_id, str) or not target_run_id.strip():
        raise QueueValidationError(
            "target_run_id must be a non-empty string", code="INVALID_DEPENDENCY"
        )
    target_id = target_run_id.strip()
    deps = merge_depends_on([], depends_on)

    for dep in deps:
        if dep == target_id:
            raise QueueValidationError(
                f"Self-dependency detected: {target_id} -> {target_id}", code="CYCLIC_DEPENDENCY"
            )
        if ambiguous_ids and dep in ambiguous_ids:
            repos = ", ".join(sorted(ambiguous_ids[dep]))
            raise QueueValidationError(
                f"Ambiguous dependency run_id {dep!r} found in multiple repos: {repos}",
                code="AMBIGUOUS_DEPENDENCY",
            )
        if dep not in all_runs:
            raise QueueValidationError(
                f"Dependency run_id {dep!r} not found in any configured repository",
                code="DEPENDENCY_NOT_FOUND",
            )

    adj: dict[str, list[str]] = {rid: list(snap.depends_on) for rid, snap in all_runs.items()}
    adj[target_id] = list(deps)
    color: dict[str, int] = {}

    def dfs(node: str, trail: list[str]) -> None:
        color[node] = 1
        for nxt in adj.get(node, ()):
            st = color.get(nxt, 0)
            if st == 1:
                cycle = " -> ".join([*trail[trail.index(nxt) :], nxt])
                raise QueueValidationError(
                    f"Cyclic dependency detected: {cycle}", code="CYCLIC_DEPENDENCY"
                )
            if st == 0:
                dfs(nxt, [*trail, nxt])
        color[node] = 2

    dfs(target_id, [target_id])
    return deps


def enqueue_run(
    state: RunState,
    *,
    queued_at: str,
    depends_on: Sequence[str] | None = None,
    block_reason: str | None = None,
) -> RunState:
    """Transition an eligible run into State.QUEUED (or update an already-queued run)."""
    ts = _require_non_empty(queued_at, "queued_at")
    if state.state != State.QUEUED:
        assert_transition(state.state, State.QUEUED)
    nxt = copy.deepcopy(state)
    nxt.state, nxt.active_agent, nxt.phase_wait = State.QUEUED, None, None
    if depends_on is not None:
        nxt.depends_on = merge_depends_on(state.depends_on, depends_on)
    nxt.queued_at = state.queued_at if (state.state == State.QUEUED and state.queued_at) else ts
    nxt.queue_block_reason, nxt.updated_at = block_reason, ts
    entry: dict[str, Any] = {
        "from": state.state.value,
        "to": State.QUEUED.value,
        "event": "enqueue_run",
    }
    if block_reason is not None:
        entry["block_reason"] = block_reason
    nxt.history.append(entry)
    return nxt


def park_resumed_in_queue(
    paused_state: RunState,
    resumed_state: RunState,
    *,
    queued_at: str,
    block_reason: str | None = None,
) -> RunState:
    """Park a resumed run in State.QUEUED while preserving its resume_target_state."""
    ts = _require_non_empty(queued_at, "queued_at")
    if paused_state.state not in PAUSED_STATES:
        raise InvalidTransitionError(
            paused_state.state,
            State.QUEUED,
            "park_resumed_in_queue requires paused_state in WAITING_HUMAN or ESCALATED",
        )
    assert_transition(paused_state.state, State.QUEUED)
    if resumed_state.state == State.QUEUED:
        target_state: State | None = resumed_state.resume_target_state
    elif resumed_state.state == State.DESIGN_FROZEN:
        target_state = None
    else:
        target_state = resumed_state.state
    if target_state is not None:
        assert_transition(State.QUEUED, target_state)

    nxt = copy.deepcopy(resumed_state)
    nxt.state = State.QUEUED
    nxt.resume_target_state = target_state
    nxt.queued_at, nxt.queue_block_reason, nxt.active_agent, nxt.phase_wait, nxt.updated_at = ts, block_reason, None, None, ts
    entry: dict[str, Any] = {
        "from": paused_state.state.value,
        "to": State.QUEUED.value,
        "event": "park_resumed_in_queue",
        "resume_target_state": target_state.value if target_state is not None else None,
    }
    if block_reason is not None:
        entry["block_reason"] = block_reason
    nxt.history.append(entry)
    return nxt


def activate_queued_resume(state: RunState) -> RunState:
    """Activate a QUEUED run that was parked on resume back into its resume_target_state."""
    if state.state != State.QUEUED:
        raise InvalidTransitionError(
            state.state,
            state.resume_target_state or State.WORKSPACE_READY,
            "activate_queued_resume requires QUEUED",
        )
    if state.resume_target_state is None:
        raise InvalidTransitionError(
            state.state,
            State.WORKSPACE_READY,
            "activate_queued_resume requires non-null resume_target_state",
        )
    target = state.resume_target_state
    assert_transition(State.QUEUED, target)
    nxt = copy.deepcopy(state)
    nxt.state = target
    nxt.resume_target_state = nxt.queued_at = nxt.queue_block_reason = nxt.active_agent = nxt.phase_wait = None
    nxt.history.append(
        {"from": State.QUEUED.value, "to": target.value, "event": "activate_queued_resume"}
    )
    return nxt


def trace_dependency_blockers(
    depends_on: Sequence[str],
    by_id: Mapping[str, QueueRunSnapshot],
    *,
    self_run_id: str = "",
    ambiguous_ids: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str | None, list[str], list[DependencyBlocker]]:
    """Recursively trace direct and transitive dependency blockers."""
    direct_unsatisfied: list[str] = []
    for dep_id in depends_on:
        if ambiguous_ids and dep_id in ambiguous_ids:
            if dep_id not in direct_unsatisfied:
                direct_unsatisfied.append(dep_id)
            continue
        dep = by_id.get(dep_id)
        if dep is not None and dep.corrupt_error is None and dep.state == State.MERGED:
            continue
        if dep_id not in direct_unsatisfied:
            direct_unsatisfied.append(dep_id)
    if not direct_unsatisfied:
        return None, [], []

    reason = "WAITING_DEPENDENCY"
    root_blockers: list[DependencyBlocker] = []
    seen_roots: set[str] = set()

    def add_root(blocker: DependencyBlocker, severity: str) -> None:
        nonlocal reason
        if _BLOCK_SEVERITY[severity] > _BLOCK_SEVERITY[reason]:
            reason = severity
        if blocker.run_id not in seen_roots:
            seen_roots.add(blocker.run_id)
            root_blockers.append(blocker)

    def inspect(dep_id: str, via_run_id: str | None, visited: set[str]) -> None:
        if dep_id in visited:
            return
        visited.add(dep_id)
        if ambiguous_ids and dep_id in ambiguous_ids:
            dirs = ", ".join(sorted(ambiguous_ids[dep_id]))
            add_root(
                DependencyBlocker(
                    dep_id, "", "AMBIGUOUS", "AMBIGUOUS_DEPENDENCY",
                    f"Ambiguous upstream run_id {dep_id!r}: {dirs}", via_run_id,
                ),
                "BLOCKED_UPSTREAM_ESCALATED",
            )
            return
        dep = by_id.get(dep_id)
        if dep is None:
            add_root(
                DependencyBlocker(
                    dep_id, "", "MISSING", "DEPENDENCY_NOT_FOUND",
                    f"Upstream run {dep_id} not found", via_run_id,
                ),
                "BLOCKED_UPSTREAM_ESCALATED",
            )
            return
        if dep.corrupt_error is not None:
            add_root(
                DependencyBlocker(
                    dep.run_id, dep.repo_name, "CORRUPT", "CORRUPT_STATE",
                    dep.corrupt_error, via_run_id,
                ),
                "BLOCKED_UPSTREAM_ESCALATED",
            )
            return
        if dep.state == State.MERGED:
            return
        if dep.state in _TERMINAL_OR_PAUSED_BLOCKER:
            sev, default_code, default_reason = _TERMINAL_OR_PAUSED_BLOCKER[dep.state]
            add_root(
                DependencyBlocker(
                    dep.run_id, dep.repo_name, dep.state.value,
                    dep.escalation_code or default_code,
                    dep.escalation_reason or default_reason, via_run_id,
                ),
                sev,
            )
            return
        next_via = via_run_id or dep_id
        for upstream_id in dep.depends_on:
            inspect(upstream_id, next_via, visited)

    for direct_id in direct_unsatisfied:
        inspect(direct_id, None, {self_run_id} if self_run_id else set())
    return reason, direct_unsatisfied, root_blockers


def _trace_dependency_blockers(
    cand: QueueRunSnapshot,
    by_id: Mapping[str, QueueRunSnapshot],
    ambiguous_ids: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str | None, list[str], list[DependencyBlocker]]:
    return trace_dependency_blockers(
        cand.depends_on, by_id, self_run_id=cand.run_id, ambiguous_ids=ambiguous_ids
    )


def evaluate_queue_and_plan(
    runs: Sequence[QueueRunSnapshot],
    *,
    max_concurrent_runs: int,
    max_concurrent_runs_per_repo: int = 2,
    max_concurrent_verifications: int = 2,
    pre_verify_merge_wait_sec: int = 60,
    registered_policies: Sequence[RepoPolicyEntry] = (),
    ambiguous_ids: Mapping[str, Sequence[str]] | None = None,
    exclude_run_ids: Sequence[str] | set[str] | frozenset[str] = (),
    phase_resources: Mapping[str, Any] | None = None,
    group_policies: Mapping[str, str] | None = None,
) -> DispatchPlan:
    """Evaluate queue state and compute deterministic admission plan."""
    tracker = CapacityTracker.from_runs(
        runs, max_concurrent_runs=max_concurrent_runs,
        registered_policies=registered_policies, exclude_run_ids=exclude_run_ids,
        group_policies=group_policies,
    )
    amb_set, excl_set = set(ambiguous_ids or ()), set(exclude_run_ids)
    by_id: dict[str, QueueRunSnapshot] = {r.run_id: r for r in runs}

    running_views: list[dict[str, Any]] = []
    for r in tracker.running_runs:
        entry: dict[str, Any] = {
            "run_id": r.run_id, "repo": r.repo_name, "repo_identity": effective_repo_key(r),
            "state": r.state.value, "weight": max(1, r.weight),
            "concurrency_group": r.concurrency_group, "run_dir": r.run_dir,
        }
        if r.phase_wait is not None:
            entry["phase_wait"] = r.phase_wait.to_dict()
        running_views.append(entry)

    candidates = sorted(
        (
            r for r in runs
            if r.corrupt_error is None and r.state == State.QUEUED
            and not r.is_locked and r.dispatched_pid is None and r.run_id not in excl_set
        ),
        key=fifo_key,
    )

    dispatch_run_ids: list[str] = []
    blocked_reasons: dict[str, str] = {}
    queued_views: list[QueueItemView] = []
    blocker_meta: dict[str, DependencyBlocker] = {}
    blocker_affected: dict[str, set[str]] = {}

    for cand in candidates:
        cand_weight = max(1, cand.weight)
        dep_reason, dep_blocking_runs, root_blockers = _trace_dependency_blockers(cand, by_id, ambiguous_ids)
        for rb in root_blockers:
            if rb.state in _AGGREGATED_BLOCKER_STATES:
                blocker_meta.setdefault(rb.run_id, rb)
                blocker_affected.setdefault(rb.run_id, set()).add(cand.run_id)

        eligible, blocking_reason, blocking_runs = tracker.check_admission(
            cand, dep_reason=dep_reason, dep_blockers=dep_blocking_runs, ambiguous=(cand.run_id in amb_set),
        )
        if eligible:
            dispatch_run_ids.append(cand.run_id)
            tracker.reserve(cand)
        elif blocking_reason is not None:
            blocked_reasons[cand.run_id] = blocking_reason

        queued_views.append(
            QueueItemView(
                run_id=cand.run_id, repo=cand.repo_name, state=cand.state.value,
                depends_on=list(cand.depends_on), weight=cand_weight,
                concurrency_group=cand.concurrency_group, eligible=eligible,
                blocking_reason=blocking_reason, blocking_runs=blocking_runs,
                root_blockers=root_blockers, queued_at=cand.queued_at,
                run_dir=cand.run_dir, repo_identity=effective_repo_key(cand),
            )
        )

    paused_or_failed = [
        PausedOrFailedBlockerView(
            run_id=rb.run_id, repo=rb.repo, state=rb.state, code=rb.code,
            reason=rb.reason, affected_runs=sorted(blocker_affected[rb.run_id]),
        )
        for rb in (blocker_meta[rid] for rid in sorted(blocker_meta))
    ]
    status = QueueStatusSnapshot(
        max_concurrent_runs=max_concurrent_runs, used_weight=tracker.initial_used_weight,
        running_count=len(running_views), queued_count=len(queued_views),
        blocked_count=sum(1 for item in queued_views if not item.eligible),
        running=running_views, queued=queued_views, paused_or_failed_blockers=paused_or_failed,
        max_concurrent_runs_per_repo=max_concurrent_runs_per_repo,
        max_concurrent_verifications=max_concurrent_verifications,
        pre_verify_merge_wait_sec=pre_verify_merge_wait_sec,
        repo_usage=tracker.build_repo_usage(runs),
        phase_resources=dict(phase_resources or {}),
        config_conflicts=tracker.config_conflicts_list(),
    )
    return DispatchPlan(dispatch_run_ids=dispatch_run_ids, blocked_reasons=blocked_reasons, status=status)


def build_queue_status(
    runs: Sequence[QueueRunSnapshot],
    *,
    max_concurrent_runs: int,
    max_concurrent_runs_per_repo: int = 2,
    max_concurrent_verifications: int = 2,
    pre_verify_merge_wait_sec: int = 60,
    repo_filter: str | None = None,
    ambiguous_ids: Mapping[str, Sequence[str]] | None = None,
    registered_policies: Sequence[RepoPolicyEntry] = (),
    phase_resources: Mapping[str, Any] | None = None,
    group_policies: Mapping[str, str] | None = None,
) -> QueueStatusSnapshot:
    """Build queue status snapshot with optional repo filtering preserving global metrics."""
    plan = evaluate_queue_and_plan(
        runs, max_concurrent_runs=max_concurrent_runs,
        max_concurrent_runs_per_repo=max_concurrent_runs_per_repo,
        max_concurrent_verifications=max_concurrent_verifications,
        pre_verify_merge_wait_sec=pre_verify_merge_wait_sec,
        registered_policies=registered_policies, ambiguous_ids=ambiguous_ids,
        phase_resources=phase_resources, group_policies=group_policies,
    )
    if repo_filter is None or not repo_filter.strip():
        return plan.status
    target = repo_filter.strip()
    running = [item for item in plan.status.running if item["repo"] == target]
    queued = [item for item in plan.status.queued if item.repo == target]
    queued_ids = {item.run_id for item in queued}
    blockers = [
        b for b in plan.status.paused_or_failed_blockers
        if b.repo == target or any(aid in queued_ids for aid in b.affected_runs)
    ]
    return QueueStatusSnapshot(
        max_concurrent_runs=plan.status.max_concurrent_runs, used_weight=plan.status.used_weight,
        running_count=len(running), queued_count=len(queued),
        blocked_count=sum(1 for item in queued if not item.eligible),
        running=running, queued=queued, paused_or_failed_blockers=blockers,
        max_concurrent_runs_per_repo=plan.status.max_concurrent_runs_per_repo,
        max_concurrent_verifications=plan.status.max_concurrent_verifications,
        pre_verify_merge_wait_sec=plan.status.pre_verify_merge_wait_sec,
        repo_usage={k: v for k, v in plan.status.repo_usage.items() if target in v.get("repos", [])},
        phase_resources=dict(plan.status.phase_resources),
        config_conflicts=[c for c in plan.status.config_conflicts if target in c.get("repos", [])],
    )
