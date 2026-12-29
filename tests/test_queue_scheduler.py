"""Unit, invariant, and adversarial tests for L2 pure queue scheduler."""

from __future__ import annotations

import unittest

from factory.concurrency_models import PhaseWaitState
from factory.machine import apply_resume, escalate, on_workspace_ready
from factory.models import QueueConfig, RepoConfig, RunState
from factory.queue_models import QueueRunSnapshot, QueueValidationError
from factory.queue_scheduler import (
    activate_queued_resume,
    build_queue_status,
    enqueue_run,
    evaluate_queue_and_plan,
    merge_depends_on,
    park_resumed_in_queue,
    validate_dag_dependencies,
)
from factory.states import InvalidTransitionError, State


def _snap(
    run_id: str,
    *,
    repo: str = "repo-a",
    state: State = State.QUEUED,
    depends_on: list[str] | None = None,
    created_at: str = "2026-12-29T00:00:00Z",
    queued_at: str | None = "2026-12-29T00:01:00Z",
    weight: int = 1,
    concurrency_group: str | None = None,
    is_locked: bool = False,
    dispatched_pid: int | None = None,
    escalation_code: str | None = None,
    escalation_reason: str | None = None,
    corrupt_error: str | None = None,
    repo_identity: str | None = None,
    repo_identity_resolved: bool = True,
    max_concurrent_runs_per_repo: int = 2,
    worktree_path: str | None = None,
    branch: str | None = None,
    phase_wait: PhaseWaitState | None = None,
    resume_target_state: State | None = None,
) -> QueueRunSnapshot:
    resolved_identity = (
        f"/git/{repo}/.git"
        if (repo_identity is None and repo_identity_resolved)
        else (repo_identity or "")
    )
    return QueueRunSnapshot(
        run_id=run_id,
        repo_name=repo,
        run_dir=f"/tmp/{repo}/.factory/runs/{run_id}",
        state=state,
        depends_on=list(depends_on or []),
        created_at=created_at,
        updated_at=created_at,
        queued_at=queued_at,
        resume_target_state=resume_target_state,
        weight=weight,
        concurrency_group=concurrency_group,
        is_locked=is_locked,
        dispatched_pid=dispatched_pid,
        escalation_code=escalation_code,
        escalation_reason=escalation_reason,
        corrupt_error=corrupt_error,
        repo_identity=resolved_identity,
        repo_identity_resolved=repo_identity_resolved,
        max_concurrent_runs_per_repo=max_concurrent_runs_per_repo,
        worktree_path=worktree_path,
        branch=branch,
        phase_wait=phase_wait,
    )


class TestQueueScheduler(unittest.TestCase):
    def test_weight_and_scope_matrix(self) -> None:
        ids = [f"run-{i}" for i in range(7)]
        default_limit = QueueConfig().max_concurrent_runs

        def plan(weights, group="heavy-web", limit=default_limit, **opts):
            runs = [
                _snap(ids[i], repo=f"repo-{i}", weight=w, concurrency_group=group if i < 2 else None,
                      queued_at=f"2026-12-29T00:0{i}:00Z")
                for i, w in enumerate(weights)
            ]
            return evaluate_queue_and_plan(list(reversed(runs)), max_concurrent_runs=limit, **opts)

        default = plan([1] * 7)
        self.assertEqual(default.dispatch_run_ids, ids[:6])
        self.assertEqual(default.blocked_reasons, {ids[6]: "CONCURRENCY_LIMIT"})
        self.assertEqual(plan([1] * 7, limit=2).dispatch_run_ids, ids[:2])
        self.assertEqual(plan([2, 3, 1, 1]).dispatch_run_ids, ids[:3])
        self.assertEqual(plan([7, 1]).dispatch_run_ids, ids[:1])
        for group, policies in (("heavy-web", {"heavy-web": "run"}), ("custom", {})):
            blocked = plan([1, 1], group, group_policies=policies)
            self.assertEqual(blocked.blocked_reasons, {ids[1]: "CONCURRENCY_GROUP_BUSY"})
        self.assertEqual(plan([1, 1], "custom", group_policies={"custom": "operation"}).dispatch_run_ids, ids[:2])
        self.assertEqual(plan([1, 1], None).dispatch_run_ids, ids[:2])

        same_repo = [_snap(rid, concurrency_group="heavy-web") for rid in ids[:3]]
        same_repo.append(_snap(ids[3], repo="downstream", depends_on=[ids[0]], concurrency_group="heavy-web"))
        blocked = evaluate_queue_and_plan(same_repo, max_concurrent_runs=default_limit)
        self.assertEqual(blocked.dispatch_run_ids, ids[:2])
        self.assertEqual(blocked.blocked_reasons, {ids[2]: "REPO_BUSY", ids[3]: "WAITING_DEPENDENCY"})

    def test_dag_validation_rejects_self_cycle_missing_and_ambiguous(self) -> None:
        # merge_depends_on deduplicates, strips whitespace, preserves order, rejects blank
        self.assertEqual(
            merge_depends_on([" r1 ", "r2"], ["r2", " r3", "r1"]),
            ["r1", "r2", "r3"],
        )
        with self.assertRaises(QueueValidationError) as ctx_blank:
            merge_depends_on(["r1"], ["   "])
        self.assertEqual(ctx_blank.exception.code, "INVALID_DEPENDENCY")

        all_runs = {
            "A": _snap("A", repo="repo-a"),
            "B": _snap("B", repo="repo-b", depends_on=["A"]),
            "C": _snap("C", repo="repo-c", depends_on=["B"]),
            "D": _snap("D", repo="repo-d"),
        }

        # Self-dependency
        with self.assertRaises(QueueValidationError) as ctx_self:
            validate_dag_dependencies("A", ["A"], all_runs)
        self.assertEqual(ctx_self.exception.code, "CYCLIC_DEPENDENCY")

        # 2-node cycle: B -> A already exists, adding A -> B creates A -> B -> A
        with self.assertRaises(QueueValidationError) as ctx_2:
            validate_dag_dependencies("A", ["B"], all_runs)
        self.assertEqual(ctx_2.exception.code, "CYCLIC_DEPENDENCY")
        self.assertIn("A", str(ctx_2.exception))
        self.assertIn("B", str(ctx_2.exception))

        # 3-node cycle: C -> B -> A already exists, adding A -> C creates A -> C -> B -> A
        with self.assertRaises(QueueValidationError) as ctx_3:
            validate_dag_dependencies("A", ["C"], all_runs)
        self.assertEqual(ctx_3.exception.code, "CYCLIC_DEPENDENCY")
        self.assertIn("A -> C -> B -> A", str(ctx_3.exception))

        # Unknown dependency
        with self.assertRaises(QueueValidationError) as ctx_missing:
            validate_dag_dependencies("D", ["NO_SUCH_RUN"], all_runs)
        self.assertEqual(ctx_missing.exception.code, "DEPENDENCY_NOT_FOUND")

        # Ambiguous dependency across repos
        with self.assertRaises(QueueValidationError) as ctx_ambig:
            validate_dag_dependencies(
                "D",
                ["DUP_RUN"],
                all_runs,
                ambiguous_ids={"DUP_RUN": ["repo-a", "repo-b"]},
            )
        self.assertEqual(ctx_ambig.exception.code, "AMBIGUOUS_DEPENDENCY")

        # Valid diamond DAG: A -> B, A -> C, B+C -> D
        diamond_runs = {
            "A": _snap("A", repo="repo-a"),
            "B": _snap("B", repo="repo-b", depends_on=["A"]),
            "C": _snap("C", repo="repo-c", depends_on=["A"]),
            "D": _snap("D", repo="repo-d"),
        }
        validated = validate_dag_dependencies("D", ["B", "C", "B"], diamond_runs)
        self.assertEqual(validated, ["B", "C"])

    def test_enqueue_park_resume_and_activate_transitions(self) -> None:
        # 1) DESIGN_FROZEN -> QUEUED -> WORKSPACE_READY clears queued_at & queue_block_reason
        frozen = RunState(run_id="r1", repo_name="traceboard", state=State.DESIGN_FROZEN)
        queued = enqueue_run(
            frozen,
            queued_at="2026-12-29T01:00:00Z",
            depends_on=["dep-1", "dep-1"],
            block_reason="WAITING_DEPENDENCY",
        )
        self.assertEqual(frozen.state, State.DESIGN_FROZEN)  # immutable input
        self.assertEqual(queued.state, State.QUEUED)
        self.assertEqual(queued.depends_on, ["dep-1"])
        self.assertEqual(queued.queued_at, "2026-12-29T01:00:00Z")
        self.assertEqual(queued.queue_block_reason, "WAITING_DEPENDENCY")
        self.assertIsNone(queued.resume_target_state)

        ready = on_workspace_ready(queued, worktree_path="/tmp/wt", branch="factory/r1")
        self.assertEqual(ready.state, State.WORKSPACE_READY)
        self.assertIsNone(ready.queued_at)
        self.assertIsNone(ready.queue_block_reason)

        # Illegal enqueue from INTAKE or MERGED
        with self.assertRaises(InvalidTransitionError):
            enqueue_run(
                RunState(run_id="r0", repo_name="traceboard", state=State.INTAKE),
                queued_at="2026-12-29T01:00:00Z",
            )
        with self.assertRaises(InvalidTransitionError):
            enqueue_run(
                RunState(run_id="r-done", repo_name="traceboard", state=State.MERGED),
                queued_at="2026-12-29T01:00:00Z",
            )

        # 2) WAITING_HUMAN -> apply_resume -> park_resumed_in_queue -> activate_queued_resume
        cfg = RepoConfig(name="traceboard", root="/tmp/traceboard")
        reviewing = RunState(
            run_id="r2",
            repo_name="traceboard",
            state=State.REVIEWING,
            worktree_path="/tmp/wt2",
            branch="factory/r2",
        )
        paused = escalate(reviewing, "NEEDS_HUMAN", "Confirm review scope", [])
        paused.state = State.WAITING_HUMAN
        resumed = apply_resume(paused, cfg, decision_note="Proceed with P0 fix")
        self.assertEqual(resumed.state, State.REVIEWING)

        parked = park_resumed_in_queue(
            paused,
            resumed,
            queued_at="2026-12-29T01:05:00Z",
            block_reason="REPO_BUSY",
        )
        self.assertEqual(parked.state, State.QUEUED)
        self.assertEqual(parked.resume_target_state, State.REVIEWING)
        self.assertEqual(parked.queued_at, "2026-12-29T01:05:00Z")
        self.assertEqual(parked.queue_block_reason, "REPO_BUSY")
        self.assertEqual(parked.pending_human_decision, "Proceed with P0 fix")

        # Queued resume MUST NOT enter on_workspace_ready
        with self.assertRaises(InvalidTransitionError):
            on_workspace_ready(parked, worktree_path="/tmp/wt2", branch="factory/r2")

        # activate_queued_resume restores REVIEWING and clears queue fields
        activated = activate_queued_resume(parked)
        self.assertEqual(activated.state, State.REVIEWING)
        self.assertIsNone(activated.resume_target_state)
        self.assertIsNone(activated.queued_at)
        self.assertIsNone(activated.queue_block_reason)
        self.assertEqual(activated.pending_human_decision, "Proceed with P0 fix")

        # activate_queued_resume rejects normal QUEUED (without resume_target_state)
        with self.assertRaises(InvalidTransitionError):
            activate_queued_resume(queued)

    def test_concurrency_invariants_fifo_repo_mutex_group_mutex_and_antistarvation(self) -> None:
        # 1) Same-repo mutex, concurrency_group mutex, FIFO tie-breaking, and non-running states
        runs = [
            # Running in traceboard (heavy-web, weight=1, explicit per-repo cap=1)
            _snap(
                "run-active",
                repo="traceboard",
                state=State.IMPLEMENTING,
                weight=1,
                concurrency_group="heavy-web",
                is_locked=True,
                max_concurrent_runs_per_repo=1,
            ),
            # Non-running states (and idle DESIGN_FROZEN) must NOT consume slots or block repos/groups
            _snap("run-designing", repo="repo-x", state=State.DESIGNING, is_locked=True, max_concurrent_runs_per_repo=1),
            _snap("run-frozen-idle", repo="repo-y", state=State.DESIGN_FROZEN, is_locked=False, max_concurrent_runs_per_repo=1),
            _snap("run-paused", repo="repo-z", state=State.WAITING_HUMAN, is_locked=True, max_concurrent_runs_per_repo=1),
            _snap("run-merged", repo="repo-m", state=State.MERGED, is_locked=True, max_concurrent_runs_per_repo=1),
            # QUEUED with dispatched_pid (launching lease) consumes slot and is NOT re-dispatched
            _snap(
                "run-launching",
                repo="software-factory",
                state=State.QUEUED,
                weight=1,
                dispatched_pid=99999,
                max_concurrent_runs_per_repo=1,
            ),
            # Queued candidates:
            _snap("q-same-repo", repo="traceboard", queued_at="2026-12-29T00:01:00Z", concurrency_group="heavy-web", max_concurrent_runs_per_repo=1),
            _snap(
                "q-same-group",
                repo="winwin",
                concurrency_group="heavy-web",
                queued_at="2026-12-29T00:01:00Z",
                max_concurrent_runs_per_repo=1,
            ),
            _snap("q-ok-b", repo="code-swarm-review", queued_at="2026-12-29T00:02:00Z", max_concurrent_runs_per_repo=1),
            _snap("q-ok-a", repo="repo-x", queued_at="2026-12-29T00:02:00Z", max_concurrent_runs_per_repo=1),
            _snap("q-limit", repo="repo-y", queued_at="2026-12-29T00:03:00Z", max_concurrent_runs_per_repo=1),
        ]
        self.assertEqual(evaluate_queue_and_plan(runs, max_concurrent_runs=3).dispatch_run_ids, ["q-same-group"])
        plan = evaluate_queue_and_plan(runs, max_concurrent_runs=3, group_policies={"heavy-web": "run"})
        # used_weight = 2 (run-active + run-launching), remaining capacity = 1
        self.assertEqual(plan.status.used_weight, 2)
        self.assertEqual(plan.status.running_count, 2)
        # FIFO tie-breaker between q-ok-a and q-ok-b (same queued_at) picks q-ok-a first
        self.assertEqual(plan.dispatch_run_ids, ["q-ok-a"])
        self.assertEqual(plan.blocked_reasons["q-same-repo"], "REPO_BUSY")
        self.assertEqual(plan.blocked_reasons["q-same-group"], "CONCURRENCY_GROUP_BUSY")
        self.assertEqual(plan.blocked_reasons["q-ok-b"], "CONCURRENCY_LIMIT")
        self.assertEqual(plan.blocked_reasons["q-limit"], "CONCURRENCY_LIMIT")
        self.assertNotIn("run-launching", plan.dispatch_run_ids)

        # 2) Anti-starvation: used_weight == 0 and weight=3 > max_concurrent_runs=2
        heavy_runs = [
            _snap("heavy-1", repo="repo-a", weight=3, queued_at="2026-12-29T00:01:00Z"),
            _snap("light-2", repo="repo-b", weight=1, queued_at="2026-12-29T00:02:00Z"),
        ]
        heavy_plan = evaluate_queue_and_plan(heavy_runs, max_concurrent_runs=2)
        self.assertEqual(heavy_plan.dispatch_run_ids, ["heavy-1"])
        self.assertEqual(heavy_plan.blocked_reasons, {"light-2": "CONCURRENCY_LIMIT"})

        # 3) Property-style deterministic sweep verifying all concurrency invariants
        seed = 42

        def _next_int(mod: int) -> int:
            nonlocal seed
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            return seed % mod

        repos = ["r1", "r2", "r3", "r4", "r5"]
        groups = [None, None, "g-web", "g-db"]
        for trial in range(40):
            max_conc = 1 + _next_int(5)
            trial_runs: list[QueueRunSnapshot] = []
            used_repos: set[str] = set()
            used_groups: set[str] = set()
            for i in range(_next_int(3)):
                repo = repos[_next_int(len(repos))]
                grp = groups[_next_int(len(groups))]
                if repo in used_repos or (grp and grp in used_groups):
                    continue
                used_repos.add(repo)
                if grp:
                    used_groups.add(grp)
                trial_runs.append(
                    _snap(
                        f"t{trial}-run-{i}",
                        repo=repo,
                        state=State.IMPLEMENTING,
                        weight=1 + _next_int(2),
                        concurrency_group=grp,
                        is_locked=True,
                        max_concurrent_runs_per_repo=1,
                    )
                )
            for j in range(1 + _next_int(8)):
                trial_runs.append(
                    _snap(
                        f"t{trial}-q-{j}",
                        repo=repos[_next_int(len(repos))],
                        state=State.QUEUED,
                        weight=1 + _next_int(4),
                        concurrency_group=groups[_next_int(len(groups))],
                        queued_at=f"2026-12-29T00:0{_next_int(10)}:00Z",
                        max_concurrent_runs_per_repo=1,
                    )
                )
            p = evaluate_queue_and_plan(
                trial_runs, max_concurrent_runs=max_conc, max_concurrent_runs_per_repo=1
            )
            by_id = {r.run_id: r for r in trial_runs}
            active_plus_dispatched = [
                by_id[r["run_id"]] for r in p.status.running
            ] + [by_id[rid] for rid in p.dispatch_run_ids]
            # Repo mutex invariant
            repo_list = [r.repo_name for r in active_plus_dispatched]
            self.assertEqual(len(repo_list), len(set(repo_list)))
            # Group mutex invariant
            grp_list = [r.concurrency_group for r in active_plus_dispatched if r.concurrency_group]
            self.assertEqual(len(grp_list), len(set(grp_list)))
            # Weight invariant (allowing anti-starvation single heavy run when initially empty,
            # and never exceeding max_conc when new runs are admitted)
            total_w = sum(r.weight for r in active_plus_dispatched)
            if p.dispatch_run_ids:
                if len(active_plus_dispatched) == 1 and len(p.status.running) == 0:
                    self.assertGreaterEqual(total_w, 1)
                else:
                    self.assertLessEqual(total_w, max_conc)

    def test_failure_and_pause_propagation_and_independent_isolation(self) -> None:
        # Transitive chain: A(ESCALATED) -> B(QUEUED) -> C(QUEUED)
        # Plus P(WAITING_HUMAN) -> Q(QUEUED), X(ABORTED) -> Y(QUEUED),
        # Active M(IMPLEMENTING) -> N(QUEUED), Independent IND(QUEUED),
        # Corrupt COR(corrupt_error) -> COR_DOWN(QUEUED)
        runs = [
            _snap(
                "A",
                repo="repo-a",
                state=State.ESCALATED,
                escalation_code="CI_TIMEOUT",
                escalation_reason="CI timed out",
            ),
            _snap("B", repo="repo-b", state=State.QUEUED, depends_on=["A"], queued_at="2026-12-29T00:01:00Z"),
            _snap("C", repo="repo-c", state=State.QUEUED, depends_on=["B"], queued_at="2026-12-29T00:02:00Z"),
            _snap(
                "P",
                repo="repo-p",
                state=State.WAITING_HUMAN,
                escalation_code="NEEDS_HUMAN",
                escalation_reason="Need triage",
            ),
            _snap("Q", repo="repo-q", state=State.QUEUED, depends_on=["P"], queued_at="2026-12-29T00:03:00Z"),
            _snap(
                "X",
                repo="repo-x",
                state=State.ABORTED,
                escalation_code="ABORTED",
                escalation_reason="Aborted by user",
            ),
            _snap("Y", repo="repo-y", state=State.QUEUED, depends_on=["X"], queued_at="2026-12-29T00:04:00Z"),
            _snap("M", repo="repo-m", state=State.IMPLEMENTING, is_locked=True),
            _snap("N", repo="repo-n", state=State.QUEUED, depends_on=["M"], queued_at="2026-12-29T00:05:00Z"),
            _snap("IND", repo="repo-ind", state=State.QUEUED, queued_at="2026-12-29T00:06:00Z"),
            _snap("COR", repo="repo-cor", state=State.QUEUED, corrupt_error="invalid json"),
            _snap("COR_DOWN", repo="repo-cd", state=State.QUEUED, depends_on=["COR"], queued_at="2026-12-29T00:07:00Z"),
        ]
        plan = evaluate_queue_and_plan(runs, max_concurrent_runs=3)
        # Independent run is admitted despite corrupt & failed runs
        self.assertEqual(plan.dispatch_run_ids, ["IND"])
        self.assertEqual(plan.blocked_reasons["B"], "BLOCKED_UPSTREAM_ESCALATED")
        self.assertEqual(plan.blocked_reasons["C"], "BLOCKED_UPSTREAM_ESCALATED")
        self.assertEqual(plan.blocked_reasons["Q"], "BLOCKED_UPSTREAM_PAUSED")
        self.assertEqual(plan.blocked_reasons["Y"], "BLOCKED_UPSTREAM_ABORTED")
        self.assertEqual(plan.blocked_reasons["N"], "WAITING_DEPENDENCY")
        self.assertEqual(plan.blocked_reasons["COR_DOWN"], "BLOCKED_UPSTREAM_ESCALATED")

        q_by_id = {q.run_id: q for q in plan.status.queued}
        self.assertEqual(q_by_id["C"].blocking_runs, ["B"])
        self.assertEqual(len(q_by_id["C"].root_blockers), 1)
        self.assertEqual(q_by_id["C"].root_blockers[0].run_id, "A")
        self.assertEqual(q_by_id["C"].root_blockers[0].via_run_id, "B")

        blockers_by_id = {b.run_id: b for b in plan.status.paused_or_failed_blockers}
        self.assertEqual(blockers_by_id["A"].affected_runs, ["B", "C"])
        self.assertEqual(blockers_by_id["P"].affected_runs, ["Q"])
        self.assertEqual(blockers_by_id["X"].affected_runs, ["Y"])
        self.assertEqual(blockers_by_id["COR"].affected_runs, ["COR_DOWN"])

        # Diamond DAG: A(MERGED) -> B(MERGED), C(IMPLEMENTING) -> D(QUEUED) must wait for C
        diamond_wait = [
            _snap("A", repo="repo-a", state=State.MERGED),
            _snap("B", repo="repo-b", state=State.MERGED, depends_on=["A"]),
            _snap("C", repo="repo-c", state=State.IMPLEMENTING, depends_on=["A"], is_locked=True),
            _snap("D", repo="repo-d", state=State.QUEUED, depends_on=["B", "C"]),
        ]
        p_wait = evaluate_queue_and_plan(diamond_wait, max_concurrent_runs=4)
        self.assertEqual(p_wait.dispatch_run_ids, [])
        self.assertEqual(p_wait.blocked_reasons["D"], "WAITING_DEPENDENCY")

        # Once both B and C are MERGED, D is admitted
        diamond_ready = [
            _snap("A", repo="repo-a", state=State.MERGED),
            _snap("B", repo="repo-b", state=State.MERGED, depends_on=["A"]),
            _snap("C", repo="repo-c", state=State.MERGED, depends_on=["A"]),
            _snap("D", repo="repo-d", state=State.QUEUED, depends_on=["B", "C"]),
        ]
        p_ready = evaluate_queue_and_plan(diamond_ready, max_concurrent_runs=4)
        self.assertEqual(p_ready.dispatch_run_ids, ["D"])

        # build_queue_status with repo_filter preserves global used_weight and cross-repo blockers
        filtered = build_queue_status(runs, max_concurrent_runs=3, repo_filter="repo-c")
        self.assertEqual(filtered.used_weight, 1)  # global M is running
        self.assertEqual(filtered.running_count, 0)
        self.assertEqual([q.run_id for q in filtered.queued], ["C"])
        self.assertEqual([b.run_id for b in filtered.paused_or_failed_blockers], ["A"])

    def test_missing_upstream_aggregated_in_paused_or_failed_blockers(self) -> None:
        runs = [
            _snap("DOWN", repo="repo-b", state=State.QUEUED, depends_on=["GHOST"], queued_at="2026-12-29T00:01:00Z"),
        ]
        plan = evaluate_queue_and_plan(runs, max_concurrent_runs=2)
        self.assertEqual(plan.dispatch_run_ids, [])
        self.assertEqual(plan.blocked_reasons["DOWN"], "BLOCKED_UPSTREAM_ESCALATED")
        blockers_by_id = {b.run_id: b for b in plan.status.paused_or_failed_blockers}
        self.assertIn("GHOST", blockers_by_id)
        self.assertEqual(blockers_by_id["GHOST"].state, "MISSING")
        self.assertEqual(blockers_by_id["GHOST"].affected_runs, ["DOWN"])

    def test_park_resumed_in_queue_allows_queued_and_design_frozen_targets(self) -> None:
        for target_state in (State.QUEUED, State.DESIGN_FROZEN):
            paused = RunState(run_id="R-ws", repo_name="repo-a", state=State.ESCALATED)
            resumed = RunState(run_id="R-ws", repo_name="repo-a", state=target_state)
            parked = park_resumed_in_queue(
                paused, resumed, queued_at="2026-12-29T01:00:00Z", block_reason="REPO_BUSY"
            )
            self.assertEqual(parked.state, State.QUEUED)
            self.assertIsNone(parked.resume_target_state)
            self.assertEqual(parked.queue_block_reason, "REPO_BUSY")

    def test_locked_queued_run_counts_as_running_slot_and_not_redispatched(self) -> None:
        runs = [
            _snap(
                "Q-LOCKED",
                repo="repo-a",
                state=State.QUEUED,
                is_locked=True,
                dispatched_pid=None,
                weight=1,
                queued_at="2026-12-29T00:01:00Z",
                max_concurrent_runs_per_repo=1,
            ),
            _snap(
                "Q-SAME-REPO",
                repo="repo-a",
                state=State.QUEUED,
                queued_at="2026-12-29T00:02:00Z",
                max_concurrent_runs_per_repo=1,
            ),
            _snap(
                "Q-OTHER",
                repo="repo-b",
                state=State.QUEUED,
                queued_at="2026-12-29T00:03:00Z",
                max_concurrent_runs_per_repo=1,
            ),
        ]
        plan = evaluate_queue_and_plan(runs, max_concurrent_runs=1)
        self.assertEqual(plan.status.running_count, 1)
        self.assertEqual(plan.status.used_weight, 1)
        self.assertEqual([r["run_id"] for r in plan.status.running], ["Q-LOCKED"])
        self.assertNotIn("Q-LOCKED", plan.dispatch_run_ids)
        self.assertEqual(plan.dispatch_run_ids, [])
        self.assertEqual(plan.blocked_reasons["Q-SAME-REPO"], "REPO_BUSY")
        self.assertEqual(plan.blocked_reasons["Q-OTHER"], "CONCURRENCY_LIMIT")

    def test_ambiguous_queued_candidate_does_not_starve_legit_runs(self) -> None:
        runs = [
            _snap("DUP-Q", repo="repo-a", state=State.QUEUED, concurrency_group="web", queued_at="2026-12-29T00:01:00Z"),
            _snap("DUP-Q", repo="repo-b", state=State.QUEUED, concurrency_group="web", queued_at="2026-12-29T00:01:00Z"),
            _snap("LEGIT-Q", repo="repo-a", state=State.QUEUED, concurrency_group="web", queued_at="2026-12-29T00:02:00Z"),
        ]
        plan = evaluate_queue_and_plan(
            runs,
            max_concurrent_runs=1,
            ambiguous_ids={"DUP-Q": ["/tmp/repo-a/.factory/runs/DUP-Q", "/tmp/repo-b/.factory/runs/DUP-Q"]},
        )
        self.assertEqual(plan.dispatch_run_ids, ["LEGIT-Q"])
        self.assertEqual(plan.blocked_reasons["DUP-Q"], "AMBIGUOUS_RUN_ID")

    def test_ambiguous_upstream_dependency_blocks_downstream_even_if_last_copy_merged(self) -> None:
        runs = [
            _snap("UP-DUP", repo="repo-a", state=State.ESCALATED, escalation_code="ERR", escalation_reason="failed"),
            _snap("UP-DUP", repo="repo-b", state=State.MERGED),
            _snap("DOWN", repo="repo-c", state=State.QUEUED, depends_on=["UP-DUP"], queued_at="2026-12-29T00:02:00Z"),
        ]
        plan = evaluate_queue_and_plan(
            runs,
            max_concurrent_runs=2,
            ambiguous_ids={"UP-DUP": ["/tmp/repo-a/.factory/runs/UP-DUP", "/tmp/repo-b/.factory/runs/UP-DUP"]},
        )
        self.assertEqual(plan.dispatch_run_ids, [])
        self.assertEqual(plan.blocked_reasons["DOWN"], "BLOCKED_UPSTREAM_ESCALATED")
        down_view = next(q for q in plan.status.queued if q.run_id == "DOWN")
        self.assertEqual(down_view.blocking_runs, ["UP-DUP"])
        self.assertEqual(down_view.root_blockers[0].state, "AMBIGUOUS")
        self.assertEqual(down_view.root_blockers[0].code, "AMBIGUOUS_DEPENDENCY")
        blockers_by_id = {b.run_id: b for b in plan.status.paused_or_failed_blockers}
        self.assertIn("UP-DUP", blockers_by_id)
        self.assertEqual(blockers_by_id["UP-DUP"].state, "AMBIGUOUS")

    def test_exclude_run_ids_skips_self_redispatch_without_consuming_slot(self) -> None:
        runs = [
            _snap("CRASHED-Q", repo="repo-a", state=State.QUEUED, queued_at="2026-12-29T00:01:00Z"),
            _snap("OTHER-Q", repo="repo-b", state=State.QUEUED, queued_at="2026-12-29T00:02:00Z"),
            _snap("DOWN-OF-CRASHED", repo="repo-c", state=State.QUEUED, depends_on=["CRASHED-Q"], queued_at="2026-12-29T00:03:00Z"),
        ]
        plan = evaluate_queue_and_plan(runs, max_concurrent_runs=1, exclude_run_ids={"CRASHED-Q"})
        self.assertEqual(plan.dispatch_run_ids, ["OTHER-Q"])
        self.assertNotIn("CRASHED-Q", plan.dispatch_run_ids)
        self.assertEqual(plan.blocked_reasons["DOWN-OF-CRASHED"], "WAITING_DEPENDENCY")

    def test_design_frozen_locked_or_dispatched_occupies_running_slot(self) -> None:
        runs = [
            _snap("DF-LOCKED", repo="repo-a", state=State.DESIGN_FROZEN, is_locked=True, weight=1, max_concurrent_runs_per_repo=1),
            _snap("DF-DISPATCHED", repo="repo-b", state=State.DESIGN_FROZEN, dispatched_pid=4242, weight=2, max_concurrent_runs_per_repo=1),
            _snap("DF-IDLE", repo="repo-c", state=State.DESIGN_FROZEN, is_locked=False, dispatched_pid=None, weight=1, max_concurrent_runs_per_repo=1),
            _snap("Q-SAME-REPO", repo="repo-a", state=State.QUEUED, queued_at="2026-12-29T00:01:00Z", max_concurrent_runs_per_repo=1),
            _snap("Q-OVER-LIMIT", repo="repo-d", state=State.QUEUED, queued_at="2026-12-29T00:02:00Z", max_concurrent_runs_per_repo=1),
        ]
        plan = evaluate_queue_and_plan(runs, max_concurrent_runs=3)
        running_ids = {r["run_id"] for r in plan.status.running}
        self.assertEqual(running_ids, {"DF-LOCKED", "DF-DISPATCHED"})
        self.assertEqual(plan.status.used_weight, 3)
        self.assertEqual(plan.dispatch_run_ids, [])
        self.assertEqual(plan.blocked_reasons["Q-SAME-REPO"], "REPO_BUSY")
        self.assertEqual(plan.blocked_reasons["Q-OVER-LIMIT"], "CONCURRENCY_LIMIT")

    def test_apply_resume_and_park_preserve_queued_resume_target_state(self) -> None:
        from factory import machine
        from factory.models import EscalationInfo, RepoConfig, RunState
        from factory.queue_scheduler import park_resumed_in_queue

        paused = RunState(
            run_id="Q-CRASH",
            repo_name="repo-a",
            state=State.ESCALATED,
            queued_at="2026-12-29T01:00:00Z",
            queue_block_reason="REPO_BUSY",
            resume_target_state=State.IMPLEMENTING,
            escalation=EscalationInfo(
                code="WORKER_CRASHED",
                reason="worker crashed before activate",
                paused_from_state=State.QUEUED,
            ),
        )
        resumed = machine.apply_resume(paused, RepoConfig(name="repo-a", root="/tmp/repo-a"))
        self.assertEqual(resumed.state, State.IMPLEMENTING)
        self.assertIsNone(resumed.resume_target_state)
        self.assertIsNone(resumed.queued_at)
        self.assertIsNone(resumed.queue_block_reason)

        # Defense-in-depth: even if park_resumed_in_queue receives a QUEUED state with resume_target_state, preserve it
        synthetic_queued = RunState(
            run_id="Q-CRASH",
            repo_name="repo-a",
            state=State.QUEUED,
            resume_target_state=State.VERIFYING,
        )
        parked = park_resumed_in_queue(
            paused,
            synthetic_queued,
            queued_at="2026-12-29T01:05:00Z",
            block_reason="REPO_BUSY",
        )
        self.assertEqual(parked.state, State.QUEUED)
        self.assertEqual(parked.resume_target_state, State.VERIFYING)

    def test_same_repo_allows_two_concurrent_blocks_third_and_fills_other_repo(self) -> None:
        runs = [
            _snap("A", repo="repo-a", queued_at="2026-12-29T00:01:00Z", max_concurrent_runs_per_repo=2),
            _snap("B", repo="repo-a", queued_at="2026-12-29T00:02:00Z", max_concurrent_runs_per_repo=2),
            _snap("C", repo="repo-a", queued_at="2026-12-29T00:03:00Z", max_concurrent_runs_per_repo=2),
            _snap("D", repo="repo-b", queued_at="2026-12-29T00:04:00Z", max_concurrent_runs_per_repo=2),
            _snap("E", repo="repo-b", queued_at="2026-12-29T00:05:00Z", max_concurrent_runs_per_repo=2),
        ]
        plan = evaluate_queue_and_plan(
            runs,
            max_concurrent_runs=4,
            max_concurrent_runs_per_repo=2,
            max_concurrent_verifications=2,
            pre_verify_merge_wait_sec=60,
        )
        self.assertEqual(plan.dispatch_run_ids, ["A", "B", "D", "E"])
        self.assertEqual(plan.blocked_reasons, {"C": "REPO_BUSY"})
        c_view = next(q for q in plan.status.queued if q.run_id == "C")
        self.assertEqual(c_view.blocking_runs, ["A", "B"])
        self.assertEqual(plan.status.max_concurrent_runs_per_repo, 2)
        self.assertEqual(plan.status.max_concurrent_verifications, 2)
        self.assertEqual(plan.status.pre_verify_merge_wait_sec, 60)
        self.assertIn("/git/repo-a/.git", plan.status.repo_usage)

        # Only explicit run scope reserves a heavy-web slot at dispatch.
        web_runs = [
            _snap("W1", repo="traceboard", concurrency_group="heavy-web", queued_at="2026-12-29T00:01:00Z", max_concurrent_runs_per_repo=2),
            _snap("W2", repo="traceboard", concurrency_group="heavy-web", queued_at="2026-12-29T00:02:00Z", max_concurrent_runs_per_repo=2),
            _snap("W3", repo="winwin", concurrency_group="heavy-web", queued_at="2026-12-29T00:03:00Z", max_concurrent_runs_per_repo=2),
        ]
        self.assertEqual(evaluate_queue_and_plan(web_runs, max_concurrent_runs=4).dispatch_run_ids, ["W1", "W2", "W3"])
        web_plan = evaluate_queue_and_plan(web_runs, max_concurrent_runs=4, group_policies={"heavy-web": "run"})
        self.assertEqual(web_plan.dispatch_run_ids, ["W1"])
        self.assertEqual(web_plan.blocked_reasons["W2"], "CONCURRENCY_GROUP_BUSY")
        self.assertEqual(web_plan.blocked_reasons["W3"], "CONCURRENCY_GROUP_BUSY")

        # Running entry carries repo_identity and phase_wait.to_dict() when present
        pw = PhaseWaitState(kind="verify_slot", started_at="2026-12-29T00:05:00Z", holders=["X"], resource_key="verify")
        running_plan = evaluate_queue_and_plan(
            [_snap("R1", repo="repo-a", state=State.VERIFYING, is_locked=True, phase_wait=pw)],
            max_concurrent_runs=4,
        )
        self.assertEqual(running_plan.status.running[0]["repo_identity"], "/git/repo-a/.git")
        self.assertEqual(running_plan.status.running[0]["phase_wait"]["kind"], "verify_slot")

    def test_repo_identity_alias_conflict_and_unresolved_identity_cap(self) -> None:
        from factory.queue_policy import RepoPolicyEntry

        shared_id = "/srv/git/shared-repo/.git"
        # 1) Conflicting max_concurrent_runs_per_repo across aliases sharing repo_identity
        runs_cap_conflict = [
            _snap("A1", repo="repo-a", repo_identity=shared_id, max_concurrent_runs_per_repo=2, queued_at="2026-12-29T00:01:00Z"),
            _snap("A2", repo="repo-a-alias", repo_identity=shared_id, max_concurrent_runs_per_repo=1, queued_at="2026-12-29T00:02:00Z"),
            _snap("OTHER", repo="repo-other", queued_at="2026-12-29T00:03:00Z"),
        ]
        plan1 = evaluate_queue_and_plan(runs_cap_conflict, max_concurrent_runs=4)
        self.assertEqual(plan1.dispatch_run_ids, ["OTHER"])
        self.assertEqual(plan1.blocked_reasons["A1"], "REPO_CONFIG_CONFLICT")
        self.assertEqual(plan1.blocked_reasons["A2"], "REPO_CONFIG_CONFLICT")
        self.assertEqual(len(plan1.status.config_conflicts), 1)
        self.assertEqual(plan1.status.config_conflicts[0]["repo_identity"], shared_id)

        # 2) Conflicting weight or concurrency_group via registered_policies blocks even a single candidate
        policies = [
            RepoPolicyEntry("repo-a", shared_id, True, 2, 1, None),
            RepoPolicyEntry("repo-a-symlink", shared_id, True, 2, 2, "heavy-web"),
        ]
        plan2 = evaluate_queue_and_plan(
            [_snap("ONLY-ONE", repo="repo-a", repo_identity=shared_id, max_concurrent_runs_per_repo=2, weight=1)],
            max_concurrent_runs=4,
            registered_policies=policies,
        )
        self.assertEqual(plan2.dispatch_run_ids, [])
        self.assertEqual(plan2.blocked_reasons["ONLY-ONE"], "REPO_CONFIG_CONFLICT")
        self.assertEqual(len(plan2.status.config_conflicts), 1)
        self.assertIn("weight", plan2.status.config_conflicts[0]["conflicting_fields"])
        self.assertIn("concurrency_group", plan2.status.config_conflicts[0]["conflicting_fields"])

        # 2b) Same (repo_name, cap, weight) differing only by concurrency_group None vs non-None must sort cleanly
        group_only_policies = [
            RepoPolicyEntry("repo-a", shared_id, True, 2, 1, None),
            RepoPolicyEntry("repo-a", shared_id, True, 2, 1, "heavy-web"),
        ]
        plan2b = evaluate_queue_and_plan(
            [_snap("GRP-ONLY", repo="repo-a", repo_identity=shared_id, max_concurrent_runs_per_repo=2, weight=1)],
            max_concurrent_runs=4,
            registered_policies=group_only_policies,
        )
        self.assertEqual(plan2b.dispatch_run_ids, [])
        self.assertEqual(plan2b.blocked_reasons["GRP-ONLY"], "REPO_CONFIG_CONFLICT")
        self.assertEqual(plan2b.status.config_conflicts[0]["conflicting_fields"], ["concurrency_group"])
        self.assertEqual(
            [e["concurrency_group"] for e in plan2b.status.config_conflicts[0]["entries"]],
            [None, "heavy-web"],
        )

        # 3) Unresolved repo_identity forces effective cap to 1 even if max_concurrent_runs_per_repo=3
        unresolved_runs = [
            _snap(
                "U1",
                repo="repo-unres",
                repo_identity="",
                repo_identity_resolved=False,
                max_concurrent_runs_per_repo=3,
                queued_at="2026-12-29T00:01:00Z",
            ),
            _snap(
                "U2",
                repo="repo-unres",
                repo_identity="",
                repo_identity_resolved=False,
                max_concurrent_runs_per_repo=3,
                queued_at="2026-12-29T00:02:00Z",
            ),
        ]
        plan3 = evaluate_queue_and_plan(unresolved_runs, max_concurrent_runs=4)
        self.assertEqual(plan3.dispatch_run_ids, ["U1"])
        self.assertEqual(plan3.blocked_reasons["U2"], "REPO_BUSY")
        self.assertIn("unresolved:repo-unres", plan3.status.repo_usage)
        self.assertEqual(plan3.status.repo_usage["unresolved:repo-unres"]["max_concurrent_runs_per_repo"], 1)

    def test_workspace_and_branch_conflict_preserves_paused_ownership(self) -> None:
        # Paused WAITING_HUMAN owns worktree_path="/tmp/wt1"; ESCALATED owns (repo-a, "feat/x")
        runs_paused = [
            _snap("P-WT", repo="repo-a", state=State.WAITING_HUMAN, worktree_path="/tmp/wt1"),
            _snap("P-BR", repo="repo-a", state=State.ESCALATED, branch="feat/x"),
            _snap("Q-WT", repo="repo-a", state=State.QUEUED, worktree_path="/tmp/wt1/", queued_at="2026-12-29T00:01:00Z"),
            _snap("Q-BR", repo="repo-a", state=State.QUEUED, branch="feat/x", queued_at="2026-12-29T00:02:00Z"),
            _snap("Q-OK", repo="repo-a", state=State.QUEUED, worktree_path="/tmp/wt2", branch="feat/y", queued_at="2026-12-29T00:03:00Z"),
        ]
        plan_paused = evaluate_queue_and_plan(runs_paused, max_concurrent_runs=4)
        self.assertEqual(plan_paused.dispatch_run_ids, ["Q-OK"])
        self.assertEqual(plan_paused.blocked_reasons["Q-WT"], "WORKTREE_CONFLICT")
        self.assertEqual(plan_paused.blocked_reasons["Q-BR"], "BRANCH_CONFLICT")
        q_wt_view = next(q for q in plan_paused.status.queued if q.run_id == "Q-WT")
        q_br_view = next(q for q in plan_paused.status.queued if q.run_id == "Q-BR")
        self.assertEqual(q_wt_view.blocking_runs, ["P-WT"])
        self.assertEqual(q_br_view.blocking_runs, ["P-BR"])

        # Once owners reach MERGED / ABORTED, ownership is released and candidates dispatch
        runs_released = [
            _snap("P-WT", repo="repo-a", state=State.MERGED, worktree_path="/tmp/wt1"),
            _snap("P-BR", repo="repo-a", state=State.ABORTED, branch="feat/x"),
            _snap("Q-WT", repo="repo-a", state=State.QUEUED, worktree_path="/tmp/wt1", queued_at="2026-12-29T00:01:00Z"),
            _snap("Q-BR", repo="repo-a", state=State.QUEUED, branch="feat/x", queued_at="2026-12-29T00:02:00Z"),
        ]
        plan_released = evaluate_queue_and_plan(runs_released, max_concurrent_runs=4)
        self.assertEqual(plan_released.dispatch_run_ids, ["Q-WT", "Q-BR"])

        # Two unstarted queued runs sharing the same worktree: FIFO first wins, second gets WORKTREE_CONFLICT
        runs_pair = [
            _snap("Q1", repo="repo-a", state=State.QUEUED, worktree_path="/tmp/shared-wt", queued_at="2026-12-29T00:01:00Z"),
            _snap("Q2", repo="repo-a", state=State.QUEUED, worktree_path="/tmp/shared-wt", queued_at="2026-12-29T00:02:00Z"),
        ]
        plan_pair = evaluate_queue_and_plan(runs_pair, max_concurrent_runs=4)
        self.assertEqual(plan_pair.dispatch_run_ids, ["Q1"])
        self.assertEqual(plan_pair.blocked_reasons["Q2"], "WORKTREE_CONFLICT")

    def test_randomized_phase_aware_scheduling_invariants(self) -> None:
        from factory.queue_policy import effective_per_repo_cap, effective_repo_key

        seed = 20261229

        def _next_int(mod: int) -> int:
            nonlocal seed
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            return seed % mod

        identities = [
            ("r1", "/git/id-1/.git", True),
            ("r1-alias", "/git/id-1/.git", True),
            ("r2", "/git/id-2/.git", True),
            ("r3", "/git/id-3/.git", True),
            ("r4", "", False),
        ]
        groups = [None, None, None, "heavy-web", "db-lock"]
        worktrees = [None, None, "/tmp/wt-a", "/tmp/wt-b", "/tmp/wt-c"]
        branches = [None, None, "feat/alpha", "feat/beta"]

        policies_and_mutexes = [
            ({}, {"db-lock"}),
            ({"heavy-web": "run"}, {"heavy-web", "db-lock"}),
            ({"db-lock": "operation"}, set()),
            ({"heavy-web": "run", "db-lock": "operation"}, {"heavy-web"}),
        ]
        for trial in range(80):
            policies, mutexes = policies_and_mutexes[trial % len(policies_and_mutexes)]
            max_conc = 1 + _next_int(6)
            # Choose per-identity canonical policy (and occasionally inject an alias conflict on id-1)
            inject_conflict = (trial % 7 == 0)
            id_policy: dict[str, tuple[int, int, str | None]] = {}
            for _, ident, resolved in identities:
                key = ident if resolved else "unresolved:r4"
                if key not in id_policy:
                    id_policy[key] = (1 + _next_int(3), 1 + _next_int(3), groups[_next_int(len(groups))])

            trial_runs: list[QueueRunSnapshot] = []
            # Create 0-2 paused runs that own worktrees/branches
            for p_idx in range(_next_int(3)):
                rname, ident, resolved = identities[_next_int(len(identities))]
                key = ident if resolved else f"unresolved:{rname}"
                cap, w, grp = id_policy[key]
                trial_runs.append(
                    _snap(
                        f"t{trial}-p-{p_idx}",
                        repo=rname,
                        repo_identity=ident,
                        repo_identity_resolved=resolved,
                        state=State.WAITING_HUMAN if p_idx % 2 == 0 else State.ESCALATED,
                        max_concurrent_runs_per_repo=cap,
                        weight=w,
                        concurrency_group=grp,
                        worktree_path=worktrees[_next_int(len(worktrees))],
                        branch=branches[_next_int(len(branches))],
                    )
                )

            # Create 0-2 already running runs (respecting valid starting state)
            running_ids: list[str] = []
            for r_idx in range(_next_int(3)):
                rname, ident, resolved = identities[_next_int(len(identities))]
                key = ident if resolved else f"unresolved:{rname}"
                cap, w, grp = id_policy[key]
                trial_runs.append(
                    _snap(
                        f"t{trial}-run-{r_idx}",
                        repo=rname,
                        repo_identity=ident,
                        repo_identity_resolved=resolved,
                        state=State.IMPLEMENTING,
                        is_locked=True,
                        max_concurrent_runs_per_repo=cap,
                        weight=w,
                        concurrency_group=grp,
                        worktree_path=f"/tmp/run-wt-{trial}-{r_idx}",
                        branch=f"factory/run-{trial}-{r_idx}",
                    )
                )
                running_ids.append(f"t{trial}-run-{r_idx}")

            # Create 2-10 queued candidates
            for q_idx in range(2 + _next_int(9)):
                rname, ident, resolved = identities[_next_int(len(identities))]
                key = ident if resolved else f"unresolved:{rname}"
                cap, w, grp = id_policy[key]
                if inject_conflict and rname == "r1-alias":
                    cap = 1 if cap != 1 else 2
                deps = [running_ids[0]] if (running_ids and _next_int(5) == 0) else []
                trial_runs.append(
                    _snap(
                        f"t{trial}-q-{q_idx}",
                        repo=rname,
                        repo_identity=ident,
                        repo_identity_resolved=resolved,
                        state=State.QUEUED,
                        depends_on=deps,
                        max_concurrent_runs_per_repo=cap,
                        weight=w,
                        concurrency_group=grp,
                        worktree_path=worktrees[_next_int(len(worktrees))],
                        branch=branches[_next_int(len(branches))],
                        queued_at=f"2026-12-29T00:0{_next_int(10)}:00Z",
                    )
                )

            plan = evaluate_queue_and_plan(trial_runs, max_concurrent_runs=max_conc, group_policies=policies)
            by_id = {r.run_id: r for r in trial_runs}
            conflicted_ids = {c["repo_identity"] for c in plan.status.config_conflicts}
            running_snaps = [by_id[r["run_id"]] for r in plan.status.running]
            dispatched_snaps = [by_id[rid] for rid in plan.dispatch_run_ids]
            combined = running_snaps + dispatched_snaps

            # 1) No conflicted identity is ever dispatched
            for d in dispatched_snaps:
                self.assertNotIn(effective_repo_key(d), conflicted_ids)

            # 2) Per-identity cap holds for every dispatched run's identity
            id_counts: dict[str, int] = {}
            for s in combined:
                k = effective_repo_key(s)
                id_counts[k] = id_counts.get(k, 0) + 1
            for d in dispatched_snaps:
                k = effective_repo_key(d)
                self.assertLessEqual(id_counts[k], effective_per_repo_cap(d))

            # 3) Only run-scoped groups have a dispatch cap
            grp_counts: dict[str, int] = {}
            for s in combined:
                if s.concurrency_group:
                    grp_counts[s.concurrency_group] = grp_counts.get(s.concurrency_group, 0) + 1
            for d in dispatched_snaps:
                if d.concurrency_group in mutexes:
                    self.assertLessEqual(grp_counts[d.concurrency_group], 1)

            # 4) No duplicate worktree or (repo_identity, branch) among non-terminal owners + dispatched
            paused_snaps = [r for r in trial_runs if r.state in {State.WAITING_HUMAN, State.ESCALATED}]
            wt_seen: set[str] = set()
            br_seen: set[tuple[str, str]] = set()
            for owner in paused_snaps + running_snaps:
                if owner.worktree_path:
                    wt_seen.add(owner.worktree_path.rstrip("/"))
                if owner.branch:
                    br_seen.add((effective_repo_key(owner), owner.branch))
            for d in dispatched_snaps:
                if d.worktree_path:
                    wt = d.worktree_path.rstrip("/")
                    self.assertNotIn(wt, wt_seen)
                    wt_seen.add(wt)
                if d.branch:
                    br_key = (effective_repo_key(d), d.branch)
                    self.assertNotIn(br_key, br_seen)
                    br_seen.add(br_key)

            # 5) Total weight <= max_conc unless single anti-starvation dispatch on empty running set
            total_w = sum(max(1, s.weight) for s in combined)
            if dispatched_snaps:
                if len(running_snaps) == 0 and len(dispatched_snaps) == 1:
                    self.assertGreaterEqual(total_w, 1)
                else:
                    self.assertLessEqual(total_w, max_conc)

    def test_unresolved_aliases_sharing_root_identity_stay_single_concurrent(self) -> None:
        from factory.queue_policy import effective_repo_key

        r1 = _snap(
            "run-alias-a",
            repo="alias-a",
            repo_identity="unresolved:/tmp/shared-non-git-root",
            repo_identity_resolved=False,
            max_concurrent_runs_per_repo=1,
            queued_at="2026-12-29T00:00:01Z",
        )
        r2 = _snap(
            "run-alias-b",
            repo="alias-b",
            repo_identity="unresolved:/tmp/shared-non-git-root",
            repo_identity_resolved=False,
            max_concurrent_runs_per_repo=1,
            queued_at="2026-12-29T00:00:02Z",
        )
        self.assertEqual(effective_repo_key(r1), "unresolved:/tmp/shared-non-git-root")
        self.assertEqual(effective_repo_key(r2), "unresolved:/tmp/shared-non-git-root")
        plan = evaluate_queue_and_plan([r1, r2], max_concurrent_runs=4)
        self.assertEqual(plan.dispatch_run_ids, ["run-alias-a"])
        self.assertEqual(plan.blocked_reasons["run-alias-b"], "REPO_BUSY")


if __name__ == "__main__":
    unittest.main()
