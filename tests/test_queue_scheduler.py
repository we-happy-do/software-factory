"""Unit, invariant, and adversarial tests for L2 pure queue scheduler."""

from __future__ import annotations

import unittest

from factory.machine import apply_resume, escalate, on_workspace_ready
from factory.models import RepoConfig, RunState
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
) -> QueueRunSnapshot:
    return QueueRunSnapshot(
        run_id=run_id,
        repo_name=repo,
        run_dir=f"/tmp/{repo}/.factory/runs/{run_id}",
        state=state,
        depends_on=list(depends_on or []),
        created_at=created_at,
        updated_at=created_at,
        queued_at=queued_at,
        weight=weight,
        concurrency_group=concurrency_group,
        is_locked=is_locked,
        dispatched_pid=dispatched_pid,
        escalation_code=escalation_code,
        escalation_reason=escalation_reason,
        corrupt_error=corrupt_error,
    )


class TestQueueScheduler(unittest.TestCase):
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
            # Running in traceboard (heavy-web, weight=1)
            _snap(
                "run-active",
                repo="traceboard",
                state=State.IMPLEMENTING,
                weight=1,
                concurrency_group="heavy-web",
                is_locked=True,
            ),
            # Non-running states (and idle DESIGN_FROZEN) must NOT consume slots or block repos/groups
            _snap("run-designing", repo="repo-x", state=State.DESIGNING, is_locked=True),
            _snap("run-frozen-idle", repo="repo-y", state=State.DESIGN_FROZEN, is_locked=False),
            _snap("run-paused", repo="repo-z", state=State.WAITING_HUMAN, is_locked=True),
            _snap("run-merged", repo="repo-m", state=State.MERGED, is_locked=True),
            # QUEUED with dispatched_pid (launching lease) consumes slot and is NOT re-dispatched
            _snap(
                "run-launching",
                repo="software-factory",
                state=State.QUEUED,
                weight=1,
                dispatched_pid=99999,
            ),
            # Queued candidates:
            _snap("q-same-repo", repo="traceboard", queued_at="2026-12-29T00:01:00Z"),
            _snap(
                "q-same-group",
                repo="winwin",
                concurrency_group="heavy-web",
                queued_at="2026-12-29T00:01:00Z",
            ),
            _snap("q-ok-b", repo="code-swarm-review", queued_at="2026-12-29T00:02:00Z"),
            _snap("q-ok-a", repo="repo-x", queued_at="2026-12-29T00:02:00Z"),
            _snap("q-limit", repo="repo-y", queued_at="2026-12-29T00:03:00Z"),
        ]
        plan = evaluate_queue_and_plan(runs, max_concurrent_runs=3)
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
                    )
                )
            p = evaluate_queue_and_plan(trial_runs, max_concurrent_runs=max_conc)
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
            ),
            _snap(
                "Q-SAME-REPO",
                repo="repo-a",
                state=State.QUEUED,
                queued_at="2026-12-29T00:02:00Z",
            ),
            _snap(
                "Q-OTHER",
                repo="repo-b",
                state=State.QUEUED,
                queued_at="2026-12-29T00:03:00Z",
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
            _snap("DF-LOCKED", repo="repo-a", state=State.DESIGN_FROZEN, is_locked=True, weight=1),
            _snap("DF-DISPATCHED", repo="repo-b", state=State.DESIGN_FROZEN, dispatched_pid=4242, weight=2),
            _snap("DF-IDLE", repo="repo-c", state=State.DESIGN_FROZEN, is_locked=False, dispatched_pid=None, weight=1),
            _snap("Q-SAME-REPO", repo="repo-a", state=State.QUEUED, queued_at="2026-12-29T00:01:00Z"),
            _snap("Q-OVER-LIMIT", repo="repo-d", state=State.QUEUED, queued_at="2026-12-29T00:02:00Z"),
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


if __name__ == "__main__":
    unittest.main()
