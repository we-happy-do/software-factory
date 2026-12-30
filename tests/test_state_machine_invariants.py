"""Invariants & adversarial tests for L2 pure state machine, CSR bridge, and context packager."""

from __future__ import annotations

import copy
import unittest
from typing import Any

from factory.context_pack import REQUIRED_DESIGN_SECTIONS, render_stage_brief, validate_design_doc
from factory.csr_bridge import (
    CSRVerificationError,
    evaluate_csr_review,
    parse_csr_resolve_result,
)
from factory.machine import (
    apply_resume,
    begin_design,
    escalate,
    freeze_design,
    on_aborted,
    on_ci_fix_done,
    on_ci_result,
    on_implementing_done,
    on_local_fix_done,
    on_merge_behind_rebased,
    on_merged,
    on_planning_done,
    on_pr_opened,
    on_resolve_done,
    on_reverify_done,
    on_review_done,
    on_verifying_step_done,
    on_workspace_ready,
    start_planning,
    validate_commit_message,
)
from factory.models import (
    ActiveAgentRef,
    BudgetsConfig,
    CIStatus,
    CSRResolveOutcome,
    CSRReviewOutcome,
    DesignRef,
    IntakeOverrides,
    IntakeSource,
    IntakeSpec,
    RepoConfig,
    RunState,
    TargetRepoRef,
)
from factory.states import InvalidTransitionError, ReverifyOrigin, State, VerifySubstep

_VALID_DESIGN_MD = """# Approved Design

## Intent
Clarify why this change exists and what user problem it solves.

## Goals / Non-Goals
- Goal: deliver the requested capability cleanly.
- Non-Goal: unrelated refactoring.

## Constraints
- Python 3.10+ standard library only.

## Approaches
- Approach A (chosen): minimal in-place change.
- Approach B: separate module.

## What's Left to the Builder
- Internal helper naming and test fixture layout.
"""


def _make_repo_cfg(**budget_overrides: int) -> RepoConfig:
    budgets = BudgetsConfig(**budget_overrides)
    return RepoConfig(
        name="traceboard",
        root="/tmp/traceboard",
        base_branch="main",
        stage_skills={
            "planning": ["writing-plans"],
            "implementing": ["subagent-driven-development", "test-driven-development"],
            "verifying_audit": ["verification-before-completion"],
            "verifying_visual": ["verification-before-completion"],
            "reviewing": ["csr-swarm-review"],
            "resolving": [
                "csr-pr-comment-resolver",
                "receiving-code-review",
                "test-driven-development",
            ],
            "local_fixing": ["systematic-debugging", "verification-before-completion"],
            "ci_fixing": ["systematic-debugging", "verification-before-completion"],
        },
        commands={
            "check": ["npm", "run", "check"],
            "verify": ["npm", "run", "verify"],
            "wiki_index_check": ["npm", "run", "wiki:index", "--", "--check"],
        },
        budgets=budgets,
    )


def _make_intake(
    *,
    frozen: bool = False,
    spec_path: str = ".factory/runs/r1/design.md",
    risk_tier: str = "tier_a",
    ui_touched: bool = False,
    overrides: IntakeOverrides | None = None,
) -> IntakeSpec:
    return IntakeSpec(
        run_id="20261228-100000-test",
        created_at="2026-12-28T10:00:00+08:00",
        source=IntakeSource(type="conversation", ref="session:test", author="owner"),
        target_repo=TargetRepoRef(name="traceboard", root="/tmp/traceboard", base_branch="main"),
        title="Add filter preset toolbar",
        summary="Allow saving and switching filter presets in the workspace table.",
        design=DesignRef(spec_path=spec_path, frozen=frozen),
        risk_tier=risk_tier,
        ui_touched=ui_touched,
        acceptance_criteria=[
            "No toolbar wrapping at 1280x800 and 1920x1080",
            "Filter presets persist across page reloads",
        ],
        overrides=overrides or IntakeOverrides(),
    )


def _make_state_in_reviewing(head_sha: str = "sha1", tree_fp: str = "tree1") -> RunState:
    return RunState(
        run_id="20261228-100000-test",
        repo_name="traceboard",
        state=State.REVIEWING,
        worktree_path="/tmp/traceboard/.worktrees/factory-test",
        branch="factory/add-filter-preset",
        pr_number=42,
        pr_url="https://github.com/example/traceboard/pull/42",
        head_sha=head_sha,
        last_verified_head_sha=head_sha,
        last_verified_tree_sha="git-tree-1",
        last_stage_tree_fp=tree_fp,
    )


class TestStateMachineInvariants(unittest.TestCase):
    def test_freeze_requires_non_empty_design_and_blocks_premature_advance(self) -> None:
        state = RunState(run_id="r1", repo_name="traceboard", state=State.INTAKE)
        intake = _make_intake(frozen=False)

        # Cannot freeze directly from INTAKE
        with self.assertRaises(InvalidTransitionError):
            freeze_design(state, intake, frozen_at="2026-12-28T10:05:00+08:00")

        designing = begin_design(state)
        self.assertEqual(designing.state, State.DESIGNING)
        # Input state must remain immutable
        self.assertEqual(state.state, State.INTAKE)

        # Unfrozen DESIGNING cannot advance to WORKSPACE_READY
        with self.assertRaises(InvalidTransitionError):
            on_workspace_ready(
                designing,
                worktree_path="/tmp/wt",
                branch="factory/x",
            )

        # Empty design_text or empty spec_path is rejected
        with self.assertRaises(ValueError):
            freeze_design(
                designing,
                intake,
                frozen_at="2026-12-28T10:05:00+08:00",
                design_text="   \n\t  ",
            )
        empty_spec_intake = _make_intake(spec_path="   ")
        with self.assertRaises(ValueError):
            freeze_design(
                designing,
                empty_spec_intake,
                frozen_at="2026-12-28T10:05:00+08:00",
            )

        # Valid freeze unlocks WORKSPACE_READY -> PLANNING -> IMPLEMENTING
        frozen = freeze_design(
            designing,
            intake,
            frozen_at="2026-12-28T10:05:00+08:00",
            frozen_by="human",
            design_text=_VALID_DESIGN_MD,
        )
        self.assertEqual(frozen.state, State.DESIGN_FROZEN)

        # Even in DESIGN_FROZEN, if caller passes an unfrozen intake, fail closed
        with self.assertRaises(ValueError):
            on_workspace_ready(
                frozen,
                worktree_path="/tmp/wt",
                branch="factory/x",
                intake=intake,
            )

        ready = on_workspace_ready(
            frozen,
            worktree_path="/tmp/wt",
            branch="factory/x",
            intake=_make_intake(frozen=True),
        )
        self.assertEqual(ready.state, State.WORKSPACE_READY)
        planning = start_planning(ready)
        self.assertEqual(planning.state, State.PLANNING)
        impl = on_planning_done(
            planning,
            commit_message="feat(table): add filter preset toolbar",
            tree_fp="tree0",
        )
        self.assertEqual(impl.state, State.IMPLEMENTING)
        self.assertEqual(impl.commit_message, "feat(table): add filter preset toolbar")

    def test_verifying_four_substeps_and_dev_fix_budget(self) -> None:
        cfg = _make_repo_cfg(max_dev_fix_rounds=2)
        state = RunState(
            run_id="r1",
            repo_name="traceboard",
            state=State.IMPLEMENTING,
            last_stage_tree_fp="tree0",
        )

        # First implementing succeeds -> VERIFYING(AUDIT_AND_WIKI)
        v1 = on_implementing_done(state, tree_fp="tree1")
        self.assertEqual(v1.state, State.VERIFYING)
        self.assertEqual(v1.verify_substep, VerifySubstep.AUDIT_AND_WIKI)

        # Fail twice -> routes back to IMPLEMENTING, increments dev_fix_rounds
        retry1 = on_verifying_step_done(
            v1,
            substep=VerifySubstep.AUDIT_AND_WIKI,
            passed=False,
            repo_cfg=cfg,
            failure_summary="missing wiki page",
        )
        self.assertEqual(retry1.state, State.IMPLEMENTING)
        self.assertEqual(retry1.budgets.dev_fix_rounds, 1)

        # Retry with unchanged tree_fp triggers NO_PROGRESS
        stagnant = on_implementing_done(retry1, tree_fp="tree1")
        self.assertEqual(stagnant.state, State.ESCALATED)
        self.assertIsNotNone(stagnant.escalation)
        assert stagnant.escalation is not None
        self.assertEqual(stagnant.escalation.code, "NO_PROGRESS")

        # Retry with new tree_fp succeeds -> fail again (round 2)
        v2 = on_implementing_done(retry1, tree_fp="tree2")
        retry2 = on_verifying_step_done(
            v2,
            substep=VerifySubstep.AUDIT_AND_WIKI,
            passed=False,
            repo_cfg=cfg,
            failure_summary="test failure",
        )
        self.assertEqual(retry2.state, State.IMPLEMENTING)
        self.assertEqual(retry2.budgets.dev_fix_rounds, 2)

        # Third failure exceeds max_dev_fix_rounds -> BUDGET_EXHAUSTED
        v3 = on_implementing_done(retry2, tree_fp="tree3")
        exhausted = on_verifying_step_done(
            v3,
            substep=VerifySubstep.AUDIT_AND_WIKI,
            passed=False,
            repo_cfg=cfg,
            failure_summary="still failing",
        )
        self.assertEqual(exhausted.state, State.ESCALATED)
        assert exhausted.escalation is not None
        self.assertEqual(exhausted.escalation.code, "BUDGET_EXHAUSTED")
        self.assertEqual(exhausted.escalation.paused_from_state, State.VERIFYING)

        # Full 4-substep pass with UI evidence enabled -> PR_OPENING
        s = on_verifying_step_done(
            v3,
            substep=VerifySubstep.AUDIT_AND_WIKI,
            passed=True,
            repo_cfg=cfg,
            commit_message="wip: bad commit msg",
            fallback_title="add filter preset",
        )
        self.assertEqual(s.state, State.VERIFYING)
        self.assertEqual(s.verify_substep, VerifySubstep.COMMIT_AND_VERIFY)
        self.assertEqual(s.commit_message, "feat(traceboard): add filter preset")

        s = on_verifying_step_done(
            s,
            substep=VerifySubstep.COMMIT_AND_VERIFY,
            passed=True,
            repo_cfg=cfg,
            head_sha="sha-verified",
            tree_sha="tree-verified",
            ui_evidence_required=True,
        )
        self.assertEqual(s.verify_substep, VerifySubstep.CAPTURE_AND_CHECK_UI)

        s = on_verifying_step_done(
            s,
            substep=VerifySubstep.CAPTURE_AND_CHECK_UI,
            passed=True,
            repo_cfg=cfg,
        )
        self.assertEqual(s.verify_substep, VerifySubstep.GATES)

        pr_open = on_verifying_step_done(
            s,
            substep=VerifySubstep.GATES,
            passed=True,
            repo_cfg=cfg,
        )
        self.assertEqual(pr_open.state, State.PR_OPENING)
        self.assertIsNone(pr_open.verify_substep)

        reviewing = on_pr_opened(
            pr_open,
            pr_number=10,
            pr_url="https://github.com/example/traceboard/pull/10",
            head_sha="sha-verified",
            ui_evidence_gist_id="gist123",
        )
        self.assertEqual(reviewing.state, State.REVIEWING)
        self.assertEqual(reviewing.ui_evidence_gist_id, "gist123")

    def test_orthogonal_budgets_and_ci_fix_rereview_pass_not_penalized(self) -> None:
        cfg = _make_repo_cfg(max_review_rounds=3, max_ci_fix_rounds=2)
        state = _make_state_in_reviewing(head_sha="sha1", tree_fp="tree1")

        # 3 failed review rounds -> review_rounds == 3
        for idx in range(1, 4):
            sha = f"sha{idx}"
            next_sha = f"sha{idx + 1}"
            state = on_review_done(
                state,
                CSRReviewOutcome(
                    head_sha=sha,
                    merge_allowed=False,
                    score=3,
                    open_blocking_fps=[f"fp-{idx}"],
                    blocking_count=1,
                ),
                cfg,
            )
            self.assertEqual(state.state, State.RESOLVING)
            self.assertEqual(state.budgets.review_rounds, idx)

            state = on_resolve_done(
                state,
                CSRResolveOutcome(status="resolved", modified_working_tree=True),
                tree_fp=f"tree-fix-{idx}",
                repo_cfg=cfg,
            )
            self.assertEqual(state.state, State.REVERIFYING)
            state = on_reverify_done(
                state,
                passed=True,
                repo_cfg=cfg,
                head_sha=next_sha,
                tree_sha=f"git-tree-{idx + 1}",
                tree_fp=f"tree-fix-{idx}",
            )
            self.assertEqual(state.state, State.REVIEWING)

        self.assertEqual(state.budgets.review_rounds, 3)

        # Round 4 passes -> advances to CI_WAITING without escalation
        ci_wait = on_review_done(
            state,
            CSRReviewOutcome(
                head_sha="sha4",
                merge_allowed=True,
                score=5,
                open_blocking_fps=[],
                blocking_count=0,
            ),
            cfg,
        )
        self.assertEqual(ci_wait.state, State.CI_WAITING)
        self.assertEqual(ci_wait.budgets.review_rounds, 3)

        # CI fails -> CI_FIXING -> REVERIFYING -> mandatory REVIEWING
        ci_fix = on_ci_result(
            ci_wait,
            ci_status=CIStatus(head_sha="sha4", state="FAILURE", summary="lint failed"),
            repo_cfg=cfg,
        )
        self.assertEqual(ci_fix.state, State.CI_FIXING)
        self.assertEqual(ci_fix.budgets.ci_fix_rounds, 1)

        reverify = on_ci_fix_done(ci_fix, tree_fp="tree-ci-fix-1")
        self.assertEqual(reverify.state, State.REVERIFYING)
        self.assertEqual(reverify.reverify_origin, ReverifyOrigin.CI_FIXING)

        rereview = on_reverify_done(
            reverify,
            passed=True,
            repo_cfg=cfg,
            head_sha="sha5",
            tree_sha="git-tree-5",
            tree_fp="tree-ci-fix-1",
        )
        self.assertEqual(rereview.state, State.REVIEWING)
        self.assertEqual(rereview.budgets.review_rounds, 3)

        # Post-CI re-review PASSES -> must advance to CI_WAITING despite review_rounds == 3!
        ci_wait_again = on_review_done(
            rereview,
            CSRReviewOutcome(
                head_sha="sha5",
                merge_allowed=True,
                score=5,
                open_blocking_fps=[],
                blocking_count=0,
            ),
            cfg,
        )
        self.assertEqual(ci_wait_again.state, State.CI_WAITING)
        self.assertEqual(ci_wait_again.budgets.review_rounds, 3)

        # Conversely, if post-CI re-review FAILS -> escalates BUDGET_EXHAUSTED
        escalated = on_review_done(
            rereview,
            CSRReviewOutcome(
                head_sha="sha5",
                merge_allowed=False,
                score=2,
                open_blocking_fps=["fp-new"],
                blocking_count=1,
            ),
            cfg,
        )
        self.assertEqual(escalated.state, State.ESCALATED)
        assert escalated.escalation is not None
        self.assertEqual(escalated.escalation.code, "BUDGET_EXHAUSTED")
        self.assertEqual(escalated.escalation.paused_from_state, State.REVIEWING)

    def test_reverify_failure_from_resolving_routes_to_local_fixing_not_resolving(self) -> None:
        cfg = _make_repo_cfg(max_review_rounds=3, max_local_fix_rounds=2)
        state = _make_state_in_reviewing(head_sha="sha1", tree_fp="tree1")

        # Enter RESOLVING (review_rounds -> 1), resolve with code changes -> REVERIFYING(RESOLVING)
        state = on_review_done(
            state,
            CSRReviewOutcome(
                head_sha="sha1",
                merge_allowed=False,
                score=3,
                open_blocking_fps=["fp-1"],
                blocking_count=1,
            ),
            cfg,
        )
        state = on_resolve_done(
            state,
            CSRResolveOutcome(status="resolved", modified_working_tree=True),
            tree_fp="tree2",
            repo_cfg=cfg,
        )
        self.assertEqual(state.state, State.REVERIFYING)
        self.assertEqual(state.reverify_origin, ReverifyOrigin.RESOLVING)
        self.assertEqual(state.budgets.review_rounds, 1)
        self.assertEqual(state.budgets.local_fix_rounds, 0)

        # Failure 1 -> LOCAL_FIXING (NEVER RESOLVING), review_rounds preserved
        lf1 = on_reverify_done(
            state,
            passed=False,
            repo_cfg=cfg,
            failure_summary="unit test failed",
        )
        self.assertEqual(lf1.state, State.LOCAL_FIXING)
        self.assertEqual(lf1.budgets.local_fix_rounds, 1)
        self.assertEqual(lf1.budgets.review_rounds, 1)

        # LOCAL_FIXING with unchanged tree triggers NO_PROGRESS
        stagnant = on_local_fix_done(lf1, tree_fp="tree2")
        self.assertEqual(stagnant.state, State.ESCALATED)
        assert stagnant.escalation is not None
        self.assertEqual(stagnant.escalation.code, "NO_PROGRESS")

        # LOCAL_FIXING with new tree -> REVERIFYING -> Failure 2 -> LOCAL_FIXING (round 2)
        rv2 = on_local_fix_done(lf1, tree_fp="tree3")
        self.assertEqual(rv2.state, State.REVERIFYING)
        lf2 = on_reverify_done(
            rv2,
            passed=False,
            repo_cfg=cfg,
            failure_summary="typecheck failed",
        )
        self.assertEqual(lf2.state, State.LOCAL_FIXING)
        self.assertEqual(lf2.budgets.local_fix_rounds, 2)
        self.assertEqual(lf2.budgets.review_rounds, 1)

        # Failure 3 exceeds max_local_fix_rounds -> BUDGET_EXHAUSTED
        rv3 = on_local_fix_done(lf2, tree_fp="tree4")
        exhausted = on_reverify_done(
            rv3,
            passed=False,
            repo_cfg=cfg,
            failure_summary="still failing",
        )
        self.assertEqual(exhausted.state, State.ESCALATED)
        assert exhausted.escalation is not None
        self.assertEqual(exhausted.escalation.code, "BUDGET_EXHAUSTED")
        self.assertEqual(exhausted.escalation.paused_from_state, State.REVERIFYING)

        # Passing REVERIFYING -> REVIEWING -> next failing review resets local_fix_rounds to 0
        back_to_review = on_reverify_done(
            rv3,
            passed=True,
            repo_cfg=cfg,
            head_sha="sha2",
            tree_sha="git-tree-2",
            tree_fp="tree4",
        )
        self.assertEqual(back_to_review.budgets.local_fix_rounds, 2)
        next_resolve = on_review_done(
            back_to_review,
            CSRReviewOutcome(
                head_sha="sha2",
                merge_allowed=False,
                score=3,
                open_blocking_fps=["fp-2"],
                blocking_count=1,
            ),
            cfg,
        )
        self.assertEqual(next_resolve.state, State.RESOLVING)
        self.assertEqual(next_resolve.budgets.local_fix_rounds, 0)

    def test_dismissed_only_routes_directly_to_reviewing_and_fingerprint_stagnation_triggers_no_progress(
        self,
    ) -> None:
        cfg = _make_repo_cfg(max_review_rounds=3)
        state = _make_state_in_reviewing(head_sha="sha1", tree_fp="tree1")

        # Review 1 fails with ["fp-a", "fp-b"]
        resolving = on_review_done(
            state,
            CSRReviewOutcome(
                head_sha="sha1",
                merge_allowed=False,
                score=2,
                open_blocking_fps=["fp-b", "fp-a"],
                blocking_count=2,
            ),
            cfg,
        )
        self.assertEqual(resolving.state, State.RESOLVING)
        self.assertEqual(resolving.last_review_blocking_fps, ["fp-a", "fp-b"])

        # dismissed_only with unchanged tree_fp routes directly to REVIEWING (no false NO_PROGRESS)
        rereview = on_resolve_done(
            resolving,
            CSRResolveOutcome(status="dismissed_only", modified_working_tree=False),
            tree_fp="tree1",
            repo_cfg=cfg,
        )
        self.assertEqual(rereview.state, State.REVIEWING)

        # Consecutive review with identical (head_sha, open_blocking_fps) -> immediate NO_PROGRESS
        stagnant = on_review_done(
            rereview,
            CSRReviewOutcome(
                head_sha="sha1",
                merge_allowed=False,
                score=2,
                open_blocking_fps=["fp-a", "fp-b"],
                blocking_count=2,
            ),
            cfg,
        )
        self.assertEqual(stagnant.state, State.ESCALATED)
        assert stagnant.escalation is not None
        self.assertEqual(stagnant.escalation.code, "NO_PROGRESS")
        # Must NOT burn additional review rounds
        self.assertEqual(stagnant.budgets.review_rounds, 1)

    def test_tree_stagnation_triggers_no_progress(self) -> None:
        cfg = _make_repo_cfg()

        # RESOLVING(status="resolved") with unchanged tree_fp -> NO_PROGRESS
        resolving = RunState(
            run_id="r1",
            repo_name="traceboard",
            state=State.RESOLVING,
            last_stage_tree_fp="tree-same",
        )
        esc1 = on_resolve_done(
            resolving,
            CSRResolveOutcome(status="resolved", modified_working_tree=True),
            tree_fp="tree-same",
            repo_cfg=cfg,
        )
        self.assertEqual(esc1.state, State.ESCALATED)
        assert esc1.escalation is not None
        self.assertEqual(esc1.escalation.code, "NO_PROGRESS")

        # RESOLVING(status="no_actionable_changes") -> NO_PROGRESS
        esc2 = on_resolve_done(
            resolving,
            CSRResolveOutcome(status="no_actionable_changes", modified_working_tree=False),
            tree_fp="tree-same",
            repo_cfg=cfg,
        )
        self.assertEqual(esc2.state, State.ESCALATED)
        assert esc2.escalation is not None
        self.assertEqual(esc2.escalation.code, "NO_PROGRESS")

        # CI_FIXING with unchanged tree_fp -> NO_PROGRESS
        ci_fixing = RunState(
            run_id="r1",
            repo_name="traceboard",
            state=State.CI_FIXING,
            last_stage_tree_fp="tree-ci",
        )
        esc3 = on_ci_fix_done(ci_fixing, tree_fp="tree-ci")
        self.assertEqual(esc3.state, State.ESCALATED)
        assert esc3.escalation is not None
        self.assertEqual(esc3.escalation.code, "NO_PROGRESS")

    def test_behind_auto_rebase_respects_max_rebase_rounds(self) -> None:
        cfg = _make_repo_cfg(max_rebase_rounds=2)
        state = RunState(
            run_id="r1",
            repo_name="traceboard",
            state=State.MERGING,
            head_sha="sha1",
            last_stage_tree_fp="tree1",
        )

        # Conflict during rebase immediately escalates MERGE_CONFLICT
        conflict = on_merge_behind_rebased(state, repo_cfg=cfg, conflict=True)
        self.assertEqual(conflict.state, State.ESCALATED)
        assert conflict.escalation is not None
        self.assertEqual(conflict.escalation.code, "MERGE_CONFLICT")

        # Rebase round 1 -> REVERIFYING(MERGING_REBASE)
        rv1 = on_merge_behind_rebased(state, repo_cfg=cfg, head_sha="sha2", tree_fp="tree2")
        self.assertEqual(rv1.state, State.REVERIFYING)
        self.assertEqual(rv1.reverify_origin, ReverifyOrigin.MERGING_REBASE)
        self.assertEqual(rv1.budgets.rebase_rounds, 1)

        # Post-rebase verify failure immediately escalates POST_REBASE_VERIFY_FAILED
        post_fail = on_reverify_done(
            rv1,
            passed=False,
            repo_cfg=cfg,
            failure_summary="tests broke after rebase",
        )
        self.assertEqual(post_fail.state, State.ESCALATED)
        assert post_fail.escalation is not None
        self.assertEqual(post_fail.escalation.code, "POST_REBASE_VERIFY_FAILED")

        # Complete round 1 -> back to MERGING -> Rebase round 2 -> back to MERGING -> Round 3 exhausts budget
        s = on_reverify_done(rv1, passed=True, repo_cfg=cfg, head_sha="sha2", tree_sha="t2")
        s = on_review_done(
            s, CSRReviewOutcome(head_sha="sha2", merge_allowed=True, score=5), cfg
        )
        s = on_ci_result(s, ci_status=CIStatus(head_sha="sha2", state="SUCCESS"), repo_cfg=cfg)
        self.assertEqual(s.state, State.MERGING)

        rv2 = on_merge_behind_rebased(s, repo_cfg=cfg, head_sha="sha3", tree_fp="tree3")
        self.assertEqual(rv2.budgets.rebase_rounds, 2)
        s2 = on_reverify_done(rv2, passed=True, repo_cfg=cfg, head_sha="sha3", tree_sha="t3")
        s2 = on_review_done(
            s2, CSRReviewOutcome(head_sha="sha3", merge_allowed=True, score=5), cfg
        )
        s2 = on_ci_result(s2, ci_status=CIStatus(head_sha="sha3", state="SUCCESS"), repo_cfg=cfg)

        exhausted = on_merge_behind_rebased(s2, repo_cfg=cfg, head_sha="sha4", tree_fp="tree4")
        self.assertEqual(exhausted.state, State.ESCALATED)
        assert exhausted.escalation is not None
        self.assertEqual(exhausted.escalation.code, "BUDGET_EXHAUSTED")

        # Merging succeeds -> MERGED terminal state; abort from active -> ABORTED terminal state
        merged = on_merged(s2, merge_commit_sha="merge-sha-99")
        self.assertEqual(merged.state, State.MERGED)
        with self.assertRaises(InvalidTransitionError):
            on_aborted(merged)

    def test_resume_cannot_skip_an_inflight_verify_agent(self):
        state = RunState("run", "repo", State.VERIFYING, worktree_path="/wt", branch="branch",
                         verify_substep=VerifySubstep.AUDIT_AND_WIKI)
        state.active_agent = ActiveAgentRef("A", state.state, state.verify_substep)
        paused = escalate(state, "WORKER_CRASHED", "crash", [])
        with self.assertRaises(ValueError):
            apply_resume(paused, RepoConfig("repo", "/repo"), reverify=True)

    def test_resume_rejects_changed_inflight_substep(self):
        state = RunState("run", "repo", State.VERIFYING, verify_substep=VerifySubstep.GATES)
        state.active_agent = ActiveAgentRef("A", state.state, VerifySubstep.AUDIT_AND_WIKI)
        paused = escalate(state, "WORKER_DEAD", "dead", [])
        with self.assertRaises(ValueError):
            apply_resume(paused, RepoConfig("repo", "/repo"))

    def test_resume_semantics_waiting_human_and_escalated(self) -> None:
        cfg = _make_repo_cfg(max_review_rounds=3)

        # 1) WAITING_HUMAN resume re-enters RESOLVING without penalizing review_rounds
        resolving = RunState(
            run_id="r1",
            repo_name="traceboard",
            state=State.RESOLVING,
            head_sha="sha1",
            last_stage_tree_fp="tree1",
        )
        resolving.budgets.review_rounds = 1
        waiting = on_resolve_done(
            resolving,
            CSRResolveOutcome(
                status="needs_human",
                triage_report_path="/tmp/triage.md",
                summary="Confirm P1 fix scope",
            ),
            tree_fp="tree1",
            repo_cfg=cfg,
        )
        self.assertEqual(waiting.state, State.WAITING_HUMAN)

        resumed_human = apply_resume(
            waiting,
            cfg,
            decision_note="Adopt P0 and P1, dismiss P2",
        )
        self.assertEqual(resumed_human.state, State.RESOLVING)
        self.assertEqual(resumed_human.budgets.review_rounds, 1)
        self.assertEqual(resumed_human.pending_human_decision, "Adopt P0 and P1, dismiss P2")
        self.assertIsNone(resumed_human.escalation)

        # 2) ESCALATED(BUDGET_EXHAUSTED) adds extra_rounds and re-enters paused_from_state
        reviewing = _make_state_in_reviewing(head_sha="sha4", tree_fp="tree4")
        reviewing.budgets.review_rounds = 3
        esc_budget = on_review_done(
            reviewing,
            CSRReviewOutcome(
                head_sha="sha4",
                merge_allowed=False,
                score=3,
                open_blocking_fps=["fp-4"],
                blocking_count=1,
            ),
            cfg,
        )
        self.assertEqual(esc_budget.state, State.ESCALATED)
        assert esc_budget.escalation is not None
        self.assertEqual(esc_budget.escalation.code, "BUDGET_EXHAUSTED")

        # Default extra_rounds=0 grants +1 on BUDGET_EXHAUSTED
        resumed_default = apply_resume(esc_budget, cfg)
        self.assertEqual(resumed_default.state, State.REVIEWING)
        self.assertEqual(resumed_default.extra_budgets.review_rounds, 1)

        # Explicit extra_rounds=2 grants +2
        resumed_extra = apply_resume(esc_budget, cfg, extra_rounds=2)
        self.assertEqual(resumed_extra.state, State.REVIEWING)
        self.assertEqual(resumed_extra.extra_budgets.review_rounds, 2)

        # Re-evaluating the same failing review now succeeds in routing to RESOLVING
        after_grant = on_review_done(
            resumed_extra,
            CSRReviewOutcome(
                head_sha="sha4",
                merge_allowed=False,
                score=3,
                open_blocking_fps=["fp-4"],
                blocking_count=1,
            ),
            cfg,
        )
        self.assertEqual(after_grant.state, State.RESOLVING)
        self.assertEqual(after_grant.budgets.review_rounds, 4)

        # 3) --reverify routes to REVERIFYING when PR exists (or VERIFYING/COMMIT_AND_VERIFY before PR)
        esc_ratchet_with_pr = escalate(
            RunState(
                run_id="r1",
                repo_name="traceboard",
                state=State.REVIEWING,
                worktree_path="/tmp/wt",
                branch="factory/r1",
                pr_number=42,
            ),
            code="RATCHET_VIOLATION",
            reason="ratchet-baseline.json modified",
            evidence_paths=["tests/arch/ratchet-baseline.json"],
        )
        resumed_reverify = apply_resume(
            esc_ratchet_with_pr,
            cfg,
            allow_ratchet_fp="sha256:abc123",
            reverify=True,
            decision_file="/tmp/approval.txt",
        )
        self.assertEqual(resumed_reverify.state, State.REVERIFYING)
        self.assertEqual(resumed_reverify.reverify_origin, ReverifyOrigin.RESOLVING)
        self.assertEqual(resumed_reverify.allowed_ratchet_fingerprint, "sha256:abc123")
        self.assertIn("/tmp/approval.txt", resumed_reverify.pending_human_decision or "")

        # 3b) --reverify after MERGING / MERGE_CONFLICT must set ReverifyOrigin.MERGING_REBASE
        esc_merge_conflict = escalate(
            RunState(
                run_id="r1m",
                repo_name="traceboard",
                state=State.MERGING,
                worktree_path="/tmp/wt",
                branch="factory/r1m",
                pr_number=43,
                reverify_origin=ReverifyOrigin.RESOLVING,
            ),
            code="MERGE_CONFLICT",
            reason="rebase conflict on README.md",
            evidence_paths=[],
        )
        resumed_merge_reverify = apply_resume(esc_merge_conflict, cfg, reverify=True)
        self.assertEqual(resumed_merge_reverify.state, State.REVERIFYING)
        self.assertEqual(resumed_merge_reverify.reverify_origin, ReverifyOrigin.MERGING_REBASE)

        # Before PR exists, --reverify routes to VERIFYING(COMMIT_AND_VERIFY)
        esc_pre_pr = escalate(
            RunState(run_id="r2", repo_name="traceboard", state=State.VERIFYING, worktree_path="/tmp/wt", branch="factory/r2"),
            code="REDLINE_VIOLATION",
            reason="ratchet-baseline.json modified",
            evidence_paths=["tests/arch/ratchet-baseline.json"],
        )
        resumed_pre_pr = apply_resume(esc_pre_pr, cfg, reverify=True)
        self.assertEqual(resumed_pre_pr.state, State.VERIFYING)
        self.assertEqual(resumed_pre_pr.verify_substep, VerifySubstep.COMMIT_AND_VERIFY)

        # Even with worktree_path set, --reverify must reject uninitialized workspace / missing branch
        esc_uninit_wt = escalate(
            RunState(run_id="r2b", repo_name="traceboard", state=State.WORKSPACE_READY, worktree_path="/tmp/wt"),
            code="WORKSPACE_SETUP_FAILED",
            reason="branch check failed",
            evidence_paths=[],
        )
        with self.assertRaises(ValueError):
            apply_resume(esc_uninit_wt, cfg, reverify=True)

        # Legacy save escalated before WORKSPACE_READY with pre-populated branch must still be rejected
        for pre_st in (State.DESIGN_FROZEN, State.QUEUED, State.WORKSPACE_READY):
            esc_legacy_pre_ws = escalate(
                RunState(
                    run_id="r2c",
                    repo_name="traceboard",
                    state=pre_st,
                    worktree_path="/tmp/wt",
                    branch="feat/pre-populated",
                ),
                code="WORKSPACE_SETUP_FAILED",
                reason="pre-ws failure",
                evidence_paths=[],
            )
            with self.assertRaises(ValueError):
                apply_resume(esc_legacy_pre_ws, cfg, reverify=True)

        # Without worktree_path, --reverify must fail fast
        esc_no_wt = escalate(
            RunState(run_id="r3", repo_name="traceboard", state=State.DESIGN_FROZEN),
            code="WORKSPACE_SETUP_FAILED",
            reason="setup failed",
            evidence_paths=[],
        )
        with self.assertRaises(ValueError):
            apply_resume(esc_no_wt, cfg, reverify=True)

        # Resuming an active state must fail
        with self.assertRaises(ValueError):
            apply_resume(resumed_reverify, cfg)

    def test_csr_bridge_rejects_stale_sha_and_malformed_final_json(self) -> None:
        valid_review_result = {
            "status": "completed",
            "csr_run_dir": "/tmp/csr/run-1",
            "final_json_path": "/tmp/csr/run-1/final.json",
            "publish_json_path": "/tmp/csr/run-1/publish.json",
            "summary": "Review complete",
        }
        valid_preflight = {
            "pr_info": {
                "number": 42,
                "head_sha": "abcdef1234567890",
            }
        }
        valid_final = {
            "strictness": 2,
            "score_result": {
                "score": 3,
                "verdict": "Implementation issues",
                "merge_allowed": False,
                "blocking_counts": {"P0": 0, "P1": 1, "P2": 0},
            },
            "findings": [
                {
                    "id": "F-1",
                    "fp": "fp-p1-open",
                    "severity": "P1",
                    "diff_scope": "in_diff",
                    "status": "open",
                },
                {
                    "id": "F-2",
                    "fp": "fp-p2-advisory",
                    "severity": "P2",
                    "diff_scope": "in_diff",
                    "status": "open",
                },
                {
                    "id": "F-3",
                    "fp": "fp-p0-addressed",
                    "severity": "P0",
                    "diff_scope": "in_diff",
                    "status": "addressed",
                },
            ],
        }

        outcome = evaluate_csr_review(
            valid_review_result,
            valid_preflight,
            valid_final,
            expected_head_sha="abcdef1234567890",
        )
        self.assertFalse(outcome.merge_allowed)
        self.assertEqual(outcome.score, 3)
        self.assertEqual(outcome.blocking_count, 1)
        self.assertEqual(outcome.open_blocking_fps, ["fp-p1-open"])
        self.assertEqual(outcome.csr_run_dir, "/tmp/csr/run-1")

        # Strictness=1 makes in_diff P2 blocking too
        strict_final = copy.deepcopy(valid_final)
        strict_final["strictness"] = 1
        strict_final["score_result"]["blocking_counts"] = {"P0": 0, "P1": 1, "P2": 1}
        strict_outcome = evaluate_csr_review(
            valid_review_result,
            valid_preflight,
            strict_final,
            expected_head_sha="abcdef1234567890",
        )
        self.assertEqual(strict_outcome.open_blocking_fps, ["fp-p1-open", "fp-p2-advisory"])
        self.assertEqual(strict_outcome.blocking_count, 2)

        # Mismatched head_sha -> CSRVerificationError (Review Focus #5)
        with self.assertRaises(CSRVerificationError):
            evaluate_csr_review(
                valid_review_result,
                valid_preflight,
                valid_final,
                expected_head_sha="0000000000000000",
            )

        # Missing merge_allowed -> CSRVerificationError
        bad_missing_merge = copy.deepcopy(valid_final)
        del bad_missing_merge["score_result"]["merge_allowed"]
        with self.assertRaises(CSRVerificationError):
            evaluate_csr_review(
                valid_review_result,
                valid_preflight,
                bad_missing_merge,
                expected_head_sha="abcdef1234567890",
            )

        # Non-bool merge_allowed (e.g. "true" or 1) -> CSRVerificationError
        for bad_val in ("true", 1, None):
            bad_type = copy.deepcopy(valid_final)
            bad_type["score_result"]["merge_allowed"] = bad_val
            with self.assertRaises(CSRVerificationError):
                evaluate_csr_review(
                    valid_review_result,
                    valid_preflight,
                    bad_type,
                    expected_head_sha="abcdef1234567890",
                )

        # Contradictory merge_allowed=True with blocking_counts > 0 -> CSRVerificationError
        contradictory = copy.deepcopy(valid_final)
        contradictory["score_result"]["merge_allowed"] = True
        with self.assertRaises(CSRVerificationError):
            evaluate_csr_review(
                valid_review_result,
                valid_preflight,
                contradictory,
                expected_head_sha="abcdef1234567890",
            )

        # Malformed findings container -> CSRVerificationError
        bad_findings = copy.deepcopy(valid_final)
        bad_findings["findings"] = "not-a-list"
        with self.assertRaises(CSRVerificationError):
            evaluate_csr_review(
                valid_review_result,
                valid_preflight,
                bad_findings,
                expected_head_sha="abcdef1234567890",
            )

        # Resolve result parser checks
        valid_post_push = {
            "comments": "/tmp/comments.json",
            "decisions": "/tmp/triage.json",
            "resolutions": "/tmp/resolutions.json",
        }
        res = parse_csr_resolve_result(
            {
                "status": "resolved",
                "modified_working_tree": True,
                "triage_report_path": "/tmp/triage.md",
                "csr_post_push_resolve": valid_post_push,
                "summary": "Fixed P1",
            }
        )
        self.assertEqual(res.status, "resolved")
        self.assertTrue(res.modified_working_tree)
        self.assertEqual(res.csr_post_push_resolve, valid_post_push)

        with self.assertRaises(CSRVerificationError):
            parse_csr_resolve_result(
                {
                    "status": "resolved",
                    "modified_working_tree": True,
                    "csr_post_push_resolve": {"optional": "placeholder"},
                }
            )
        with self.assertRaises(CSRVerificationError):
            parse_csr_resolve_result({"status": "unknown_status"})
        with self.assertRaises(CSRVerificationError):
            parse_csr_resolve_result({"status": "dismissed_only", "modified_working_tree": True})

    def test_context_pack_embeds_superpowers_headless_contract_and_caps_bytes(self) -> None:
        cfg = _make_repo_cfg(brief_max_bytes=4096)
        intake = _make_intake(frozen=True, risk_tier="tier_b", ui_touched=True)
        state = RunState(
            run_id=intake.run_id,
            repo_name=cfg.name,
            state=State.IMPLEMENTING,
            branch="factory/add-filter-preset",
            worktree_path="/tmp/traceboard/.worktrees/factory-test",
        )

        # Long failure summary with multibyte UTF-8 characters to force truncation
        huge_failure = ("错误日志行：测试失败细节 " * 400).strip()
        brief = render_stage_brief(
            stage=State.IMPLEMENTING,
            substep=None,
            intake=intake,
            state=state,
            repo_cfg=cfg,
            result_path="/tmp/run/results/implementing-r1.json",
            failure_summary=huge_failure,
            human_decision="保持现有表格列宽不变",
        )

        self.assertLessEqual(len(brief.encode("utf-8")), cfg.budgets.brief_max_bytes)
        self.assertIn("subagent-driven-development", brief)
        self.assertIn("test-driven-development", brief)
        self.assertIn("git commit", brief)
        self.assertIn("git push", brief)
        self.assertIn("finishing-a-development-branch", brief)
        self.assertIn("/tmp/run/results/implementing-r1.json", brief)
        self.assertIn("保持现有表格列宽不变", brief)

        # Verify tier_b vs tier_a audit depth in VERIFYING(AUDIT_AND_WIKI)
        audit_b = render_stage_brief(
            stage=State.VERIFYING,
            substep=VerifySubstep.AUDIT_AND_WIKI,
            intake=_make_intake(frozen=True, risk_tier="tier_b"),
            state=state,
            repo_cfg=_make_repo_cfg(brief_max_bytes=12000),
            result_path="/tmp/run/results/audit.json",
        )
        audit_a = render_stage_brief(
            stage=State.VERIFYING,
            substep=VerifySubstep.AUDIT_AND_WIKI,
            intake=_make_intake(frozen=True, risk_tier="tier_a"),
            state=state,
            repo_cfg=_make_repo_cfg(brief_max_bytes=12000),
            result_path="/tmp/run/results/audit.json",
        )
        self.assertIn("verification-before-completion", audit_b)
        self.assertIn("tier_b", audit_b)
        self.assertIn("tier_a", audit_a)
        self.assertNotEqual(audit_b, audit_a)

        # Verify default CSR skill names are csr-swarm-review / csr-pr-comment-resolver
        default_rev = render_stage_brief(
            stage=State.REVIEWING,
            substep=None,
            intake=_make_intake(frozen=True),
            state=_make_state_in_reviewing(),
            repo_cfg=_make_repo_cfg(brief_max_bytes=12000),
            result_path="/tmp/run/results/review-default.json",
        )
        self.assertIn("csr-swarm-review", default_rev)

        # Verify intake skill override replaces csr-* (and csr::*) cleanly without duplicates
        override_intake = _make_intake(
            frozen=True,
            overrides=IntakeOverrides(
                csr_review_skill="csr-custom-review",
                csr_resolve_skill="csr-auto-resolver",
            ),
        )
        rev_brief = render_stage_brief(
            stage=State.REVIEWING,
            substep=None,
            intake=override_intake,
            state=_make_state_in_reviewing(),
            repo_cfg=_make_repo_cfg(brief_max_bytes=12000),
            result_path="/tmp/run/results/review.json",
        )
        self.assertIn("csr-custom-review", rev_brief)
        self.assertNotIn("csr-swarm-review", rev_brief)

        res_brief = render_stage_brief(
            stage=State.RESOLVING,
            substep=None,
            intake=override_intake,
            state=_make_state_in_reviewing(),
            repo_cfg=_make_repo_cfg(brief_max_bytes=12000),
            result_path="/tmp/run/results/resolve.json",
        )
        self.assertIn("csr-auto-resolver", res_brief)
        self.assertNotIn("csr-pr-comment-resolver", res_brief)
        self.assertIn("receiving-code-review", res_brief)

        # Legacy csr::* skill in repo_cfg is also cleanly replaced by override
        legacy_cfg = _make_repo_cfg(brief_max_bytes=12000)
        legacy_cfg.stage_skills["reviewing"] = ["csr::swarm-review"]
        legacy_cfg.stage_skills["resolving"] = ["csr::pr-comment-resolver", "receiving-code-review"]
        legacy_rev = render_stage_brief(
            stage=State.REVIEWING,
            substep=None,
            intake=override_intake,
            state=_make_state_in_reviewing(),
            repo_cfg=legacy_cfg,
            result_path="/tmp/run/results/review-legacy.json",
        )
        self.assertIn("csr-custom-review", legacy_rev)
        self.assertNotIn("csr::swarm-review", legacy_rev)

    def test_validate_commit_message(self) -> None:
        self.assertEqual(
            validate_commit_message("feat(ui): add filter presets", "traceboard", "fallback"),
            "feat(ui): add filter presets",
        )
        self.assertEqual(
            validate_commit_message("wip: temporary hack", "traceboard", "Add filter presets"),
            "feat(traceboard): Add filter presets",
        )
        self.assertEqual(
            validate_commit_message("Merge branch 'main'", "traceboard", "Add filter presets"),
            "feat(traceboard): Add filter presets",
        )
        self.assertEqual(
            validate_commit_message(None, "traceboard", "Add filter presets"),
            "feat(traceboard): Add filter presets",
        )

    def test_ci_edge_cases_and_reverify_from_ci_fixing_budget(self) -> None:
        cfg = _make_repo_cfg(max_ci_fix_rounds=2)
        ci_wait = RunState(
            run_id="r1",
            repo_name="traceboard",
            state=State.CI_WAITING,
            head_sha="sha1",
            last_stage_tree_fp="tree1",
        )

        # PENDING keeps state in CI_WAITING
        still_waiting = on_ci_result(
            ci_wait, ci_status=CIStatus(head_sha="sha1", state="PENDING"), repo_cfg=cfg
        )
        self.assertEqual(still_waiting.state, State.CI_WAITING)

        # Stale CIStatus head_sha rejected
        with self.assertRaises(ValueError):
            on_ci_result(
                ci_wait, ci_status=CIStatus(head_sha="other-sha", state="SUCCESS"), repo_cfg=cfg
            )

        # TIMED_OUT escalates CI_TIMEOUT
        timed_out = on_ci_result(
            ci_wait, ci_status=CIStatus(head_sha="sha1", state="TIMED_OUT"), repo_cfg=cfg
        )
        self.assertEqual(timed_out.state, State.ESCALATED)
        assert timed_out.escalation is not None
        self.assertEqual(timed_out.escalation.code, "CI_TIMEOUT")

        # CI failure -> CI_FIXING (1) -> REVERIFYING(CI_FIXING) failure -> CI_FIXING (2) -> exhausts
        fix1 = on_ci_result(
            ci_wait, ci_status=CIStatus(head_sha="sha1", state="FAILURE"), repo_cfg=cfg
        )
        self.assertEqual(fix1.budgets.ci_fix_rounds, 1)
        rv1 = on_ci_fix_done(fix1, tree_fp="tree2")
        fix2 = on_reverify_done(rv1, passed=False, repo_cfg=cfg, failure_summary="still broken")
        self.assertEqual(fix2.state, State.CI_FIXING)
        self.assertEqual(fix2.budgets.ci_fix_rounds, 2)
        rv2 = on_ci_fix_done(fix2, tree_fp="tree3")
        exhausted = on_reverify_done(rv2, passed=False, repo_cfg=cfg, failure_summary="still broken")
        self.assertEqual(exhausted.state, State.ESCALATED)
        assert exhausted.escalation is not None
        self.assertEqual(exhausted.escalation.code, "BUDGET_EXHAUSTED")

    def test_csr_bridge_alternate_findings_keys_and_id_fallback(self) -> None:
        outcome = evaluate_csr_review(
            {"status": "completed"},
            {"pr_info": {"head_sha": "sha99"}},
            {
                "score_result": {
                    "score": 2,
                    "merge_allowed": False,
                    "blocking_counts": {"P0": 1, "P1": 0, "P2": 0},
                },
                "open_findings": [
                    {"id": "FIND-001", "severity": "P0", "status": "still_open"},
                ],
            },
            expected_head_sha="sha99",
        )
        self.assertEqual(outcome.open_blocking_fps, ["FIND-001"])
        self.assertEqual(outcome.blocking_count, 1)

        # Missing both fp and id on an open blocking finding -> CSRVerificationError
        with self.assertRaises(CSRVerificationError):
            evaluate_csr_review(
                {"status": "completed"},
                {"pr_info": {"head_sha": "sha99"}},
                {
                    "score_result": {
                        "score": 2,
                        "merge_allowed": False,
                        "blocking_counts": {"P0": 1},
                    },
                    "tracked_findings": [{"severity": "P0", "status": "open"}],
                },
                expected_head_sha="sha99",
            )

    def test_source_state_guards_block_bypassing_apply_resume_and_wrong_origin(self) -> None:
        intake = _make_intake(frozen=True)
        paused_human = RunState(run_id="r1", repo_name="traceboard", state=State.WAITING_HUMAN)
        paused_esc = RunState(run_id="r1", repo_name="traceboard", state=State.ESCALATED)
        wrong_active = RunState(run_id="r1", repo_name="traceboard", state=State.VERIFYING)

        for bad in (paused_human, paused_esc, wrong_active):
            with self.assertRaises(InvalidTransitionError):
                begin_design(bad)
            with self.assertRaises(InvalidTransitionError):
                freeze_design(bad, intake, frozen_at="2026-12-28T10:05:00+08:00")
            with self.assertRaises(InvalidTransitionError):
                on_workspace_ready(bad, worktree_path="/tmp/wt", branch="factory/x")
            with self.assertRaises(InvalidTransitionError):
                start_planning(bad)
            with self.assertRaises(InvalidTransitionError):
                on_planning_done(bad, tree_fp="t1")
            with self.assertRaises(InvalidTransitionError):
                on_implementing_done(bad, tree_fp="t1")
            with self.assertRaises(InvalidTransitionError):
                on_implementing_done(bad, tree_fp="t1", status="needs_human")
            with self.assertRaises(InvalidTransitionError):
                on_pr_opened(bad, pr_number=1, pr_url="https://example.com/pr/1", head_sha="sha1")

        # Also block valid target edge from wrong active source (e.g. REVERIFYING -> REVIEWING via on_pr_opened)
        reverify_state = RunState(
            run_id="r1",
            repo_name="traceboard",
            state=State.REVERIFYING,
            reverify_origin=ReverifyOrigin.RESOLVING,
        )
        with self.assertRaises(InvalidTransitionError):
            on_pr_opened(reverify_state, pr_number=1, pr_url="https://example.com/pr/1", head_sha="sha1")

    def test_context_pack_tight_budget_never_truncates_required_json_output(self) -> None:
        intake = _make_intake(frozen=True, risk_tier="tier_b", ui_touched=True)
        state = RunState(
            run_id=intake.run_id,
            repo_name="traceboard",
            state=State.IMPLEMENTING,
            branch="factory/add-filter-preset",
            worktree_path="/tmp/traceboard/.worktrees/factory-test",
        )
        result_path = "/tmp/run/results/implementing-tight.json"
        # Measure baseline overhead with large budget and empty optional sections, then set a tight budget
        # just above fixed_overhead (fixed_overhead < brief_max_bytes < fixed_overhead + 300).
        full_brief = render_stage_brief(
            stage=State.IMPLEMENTING,
            substep=None,
            intake=intake,
            state=state,
            repo_cfg=_make_repo_cfg(brief_max_bytes=20000),
            result_path=result_path,
            failure_summary="F" * 1500,
            human_decision="D" * 800,
        )
        prefix_part, _, rest = full_brief.partition("## Human Decision")
        _, _, suffix_part = rest.partition("## Required JSON Output")
        fixed_overhead = len(f"{prefix_part.rstrip()}\n\n## Required JSON Output{suffix_part}".encode())

        for extra in (40, 120, 220, 280):
            tight_max = fixed_overhead + extra
            brief = render_stage_brief(
                stage=State.IMPLEMENTING,
                substep=None,
                intake=intake,
                state=state,
                repo_cfg=_make_repo_cfg(brief_max_bytes=tight_max),
                result_path=result_path,
                failure_summary="失败详情 " * 300,
                human_decision="人工确认决策内容 " * 100,
            )
            self.assertLessEqual(len(brief.encode("utf-8")), tight_max)
            self.assertIn("## Required JSON Output", brief)
            self.assertIn(result_path, brief)
            self.assertTrue(brief.rstrip().endswith("```"))

    def test_infer_budget_key_ignores_other_budget_names_in_failure_summary(self) -> None:
        cfg = _make_repo_cfg(max_ci_fix_rounds=2, max_dev_fix_rounds=2)
        ci_wait = RunState(
            run_id="r1",
            repo_name="software-factory",
            state=State.CI_WAITING,
            head_sha="sha1",
            last_stage_tree_fp="tree1",
        )
        ci_wait.budgets.ci_fix_rounds = 2

        exhausted = on_ci_result(
            ci_wait,
            ci_status=CIStatus(
                head_sha="sha1",
                state="FAILURE",
                summary="pytest failure in test_dev_fix_rounds_budget: dev_fix_rounds assertion error",
            ),
            repo_cfg=cfg,
        )
        self.assertEqual(exhausted.state, State.ESCALATED)
        resumed = apply_resume(exhausted, cfg, extra_rounds=1)
        self.assertEqual(resumed.extra_budgets.ci_fix_rounds, 1)
        self.assertEqual(resumed.extra_budgets.dev_fix_rounds, 0)

        # Even if a custom reason does not start with a budget token but mentions dev_fix_rounds,
        # fallback must use paused_from_state (CI_WAITING -> ci_fix_rounds).
        custom_esc = escalate(
            ci_wait,
            code="BUDGET_EXHAUSTED",
            reason="Exhausted retries while testing dev_fix_rounds behavior",
            evidence_paths=[],
        )
        resumed_custom = apply_resume(custom_esc, cfg, extra_rounds=2)
        self.assertEqual(resumed_custom.extra_budgets.ci_fix_rounds, 2)
        self.assertEqual(resumed_custom.extra_budgets.dev_fix_rounds, 0)

    def test_local_fixing_and_ci_fixing_needs_human_and_resume(self) -> None:
        cfg = _make_repo_cfg()

        # LOCAL_FIXING -> needs_human -> WAITING_HUMAN -> resume -> REVERIFYING (clears decision)
        local_fix = RunState(
            run_id="r1",
            repo_name="traceboard",
            state=State.LOCAL_FIXING,
            last_stage_tree_fp="tree1",
        )
        waiting_local = on_local_fix_done(
            local_fix,
            tree_fp="tree1",
            status="needs_human",
            needs_human_reason="Need confirmation on API breaking change",
        )
        self.assertEqual(waiting_local.state, State.WAITING_HUMAN)
        assert waiting_local.escalation is not None
        self.assertEqual(waiting_local.escalation.paused_from_state, State.LOCAL_FIXING)

        resumed_local = apply_resume(waiting_local, cfg, decision_note="Keep API backwards-compatible")
        self.assertEqual(resumed_local.state, State.LOCAL_FIXING)
        self.assertEqual(resumed_local.pending_human_decision, "Keep API backwards-compatible")

        reverify_local = on_local_fix_done(resumed_local, tree_fp="tree2", status="completed")
        self.assertEqual(reverify_local.state, State.REVERIFYING)
        self.assertEqual(reverify_local.reverify_origin, ReverifyOrigin.RESOLVING)
        self.assertIsNone(reverify_local.pending_human_decision)

        # CI_FIXING -> needs_human -> WAITING_HUMAN -> resume -> REVERIFYING (clears decision)
        ci_fix = RunState(
            run_id="r1",
            repo_name="traceboard",
            state=State.CI_FIXING,
            last_stage_tree_fp="tree10",
        )
        waiting_ci = on_ci_fix_done(
            ci_fix,
            tree_fp="tree10",
            status="needs_human",
            needs_human_reason="CI secret rotation required",
        )
        self.assertEqual(waiting_ci.state, State.WAITING_HUMAN)
        assert waiting_ci.escalation is not None
        self.assertEqual(waiting_ci.escalation.paused_from_state, State.CI_FIXING)

        resumed_ci = apply_resume(waiting_ci, cfg, decision_note="Use mock fixture in CI")
        self.assertEqual(resumed_ci.state, State.CI_FIXING)
        self.assertEqual(resumed_ci.pending_human_decision, "Use mock fixture in CI")

        reverify_ci = on_ci_fix_done(resumed_ci, tree_fp="tree11", status="completed")
        self.assertEqual(reverify_ci.state, State.REVERIFYING)
        self.assertEqual(reverify_ci.reverify_origin, ReverifyOrigin.CI_FIXING)
        self.assertIsNone(reverify_ci.pending_human_decision)

    def test_csr_bridge_rejects_missing_blocking_findings_and_unknown_review_status(self) -> None:
        preflight = {"pr_info": {"head_sha": "sha123"}}
        valid_final = {
            "score_result": {
                "score": 5,
                "merge_allowed": True,
                "blocking_counts": {"P0": 0, "P1": 0, "P2": 0},
            },
            "findings": [],
        }

        # Unknown / non-whitelisted review_result.status must fail closed
        for bad_status in ("needs_human", "partial", "failed", "error", "unknown"):
            with self.assertRaises(CSRVerificationError):
                evaluate_csr_review(
                    {"status": bad_status},
                    preflight,
                    valid_final,
                    expected_head_sha="sha123",
                )

        # blocking_total > 0 with missing findings key -> CSRVerificationError
        with self.assertRaises(CSRVerificationError):
            evaluate_csr_review(
                {"status": "completed"},
                preflight,
                {
                    "score_result": {
                        "score": 2,
                        "merge_allowed": False,
                        "blocking_counts": {"P0": 1, "P1": 0, "P2": 0},
                    },
                },
                expected_head_sha="sha123",
            )

        # blocking_total > 0 with empty findings list -> CSRVerificationError
        with self.assertRaises(CSRVerificationError):
            evaluate_csr_review(
                {"status": "completed"},
                preflight,
                {
                    "score_result": {
                        "score": 3,
                        "merge_allowed": False,
                        "blocking_counts": {"P0": 0, "P1": 1, "P2": 0},
                    },
                    "findings": [],
                },
                expected_head_sha="sha123",
            )

    def test_review_pass_and_merge_rebase_clear_csr_post_push_resolve_and_approval(self) -> None:
        cfg = _make_repo_cfg()
        st = _make_state_in_reviewing()
        st.csr_post_push_resolve = {"comments": "c.json", "decisions": "d.json", "resolutions": "r.json"}
        passed = on_review_done(
            st,
            CSRReviewOutcome(head_sha=st.head_sha or "", merge_allowed=True, score=5),
            cfg,
        )
        self.assertEqual(passed.state, State.CI_WAITING)
        self.assertIsNone(passed.csr_post_push_resolve)
        self.assertTrue(passed.last_review_merge_allowed)

        merging = on_ci_result(
            passed,
            ci_status=CIStatus(head_sha=passed.head_sha or "", state="SUCCESS"),
            repo_cfg=cfg,
        )
        merging.csr_post_push_resolve = {"stale": True}
        rebased = on_merge_behind_rebased(
            merging,
            repo_cfg=cfg,
            head_sha="b" * 40,
            tree_fp="tree-rebased",
            conflict=False,
        )
        self.assertEqual(rebased.state, State.REVERIFYING)
        self.assertEqual(rebased.reverify_origin, ReverifyOrigin.MERGING_REBASE)
        self.assertFalse(rebased.last_review_merge_allowed)
        self.assertIsNone(rebased.csr_post_push_resolve)

    def test_validate_design_doc_accepts_valid_five_sections(self) -> None:
        self.assertEqual(
            REQUIRED_DESIGN_SECTIONS,
            (
                "Intent",
                "Goals / Non-Goals",
                "Constraints",
                "Approaches",
                "What's Left to the Builder",
            ),
        )
        chinese_and_compact_slash = """# 方案设计

## Intent
解决设计冻结缺少结构校验的问题。

## Goals/Non-Goals
- 目标：冻结前强校验五段结构。
- 非目标：不引入外部依赖。

## Constraints
仅使用 Python 3.10+ 标准库。

## Approaches
- 方案 A：在 L2 context_pack 增加纯函数校验（推荐）。
- 方案 B：新增独立校验模块。

## What's Left to the Builder
测试夹具命名与错误提示措辞细节。
"""
        validate_design_doc(_VALID_DESIGN_MD)
        validate_design_doc(chinese_and_compact_slash)

    def test_validate_design_doc_rejects_missing_sections(self) -> None:
        incomplete = """# Incomplete Design

## Intent
Some intent.

## Goals / Non-Goals
Some goals.

## What's Left to the Builder
Builder details.
"""
        with self.assertRaises(ValueError) as ctx:
            validate_design_doc(incomplete)
        msg = str(ctx.exception)
        self.assertIn("Constraints", msg)
        self.assertIn("Approaches", msg)

        with self.assertRaises(ValueError):
            validate_design_doc("   \n\t  ")
        bad_text: Any = None
        with self.assertRaises(ValueError):
            validate_design_doc(bad_text)

        # freeze_design also enforces validate_design_doc
        designing = begin_design(RunState(run_id="r1", repo_name="traceboard", state=State.INTAKE))
        with self.assertRaises(ValueError) as freeze_ctx:
            freeze_design(
                designing,
                _make_intake(frozen=False),
                frozen_at="2026-12-28T10:05:00+08:00",
                design_text=incomplete,
            )
        self.assertIn("Approaches", str(freeze_ctx.exception))

    def test_validate_design_doc_rejects_empty_or_comment_only_section(self) -> None:
        comment_only = """# Design With Empty Constraints

## Intent
Real intent.

## Goals / Non-Goals
Real goals.

## Constraints

<!-- todo: fill in later -->
   <!-- multi-line
        comment -->

## Approaches
Approach A vs B.

## What's Left to the Builder
Builder owns helper names.
"""
        with self.assertRaises(ValueError) as ctx:
            validate_design_doc(comment_only)
        self.assertIn("Constraints", str(ctx.exception))

    def test_validate_design_doc_ignores_headings_inside_fenced_code_blocks(self) -> None:
        fenced_fake_heading = """# Design With Fenced Heading

## Intent
Real intent.

## Goals / Non-Goals
Real goals.

## Constraints
Real constraints.

```markdown
## Approaches
This heading is inside a fenced code block and must not count.
```

~~~text
## What's Left to the Builder
Also inside a tilde fenced block.
~~~
"""
        with self.assertRaises(ValueError) as ctx:
            validate_design_doc(fenced_fake_heading)
        msg = str(ctx.exception)
        self.assertIn("Approaches", msg)
        self.assertIn("What's Left to the Builder", msg)

    def test_validate_design_doc_does_not_treat_inline_triple_backticks_as_fence(self) -> None:
        inline_triple = """# Design With Inline Triple Backticks

## Intent
```code``` appears at the start of a line as inline code.

## Goals / Non-Goals
Goals here.

## Constraints
Constraints here.

## Approaches
Approach A vs B.

## What's Left to the Builder
Builder details.
"""
        validate_design_doc(inline_triple)

    def test_validate_design_doc_ignores_headings_inside_multiline_html_comment(self) -> None:
        commented_template = """# Template Wrapped In HTML Comment

<!--
## Intent
Placeholder intent.

## Goals / Non-Goals
Placeholder goals.

## Constraints
Placeholder constraints.

## Approaches
Placeholder approaches.

## What's Left to the Builder
Placeholder builder notes.
-->
"""
        with self.assertRaises(ValueError) as ctx:
            validate_design_doc(commented_template)
        msg = str(ctx.exception)
        for sec in REQUIRED_DESIGN_SECTIONS:
            self.assertIn(sec, msg)

    def test_resolving_stage_brief_autonomous_and_semi_auto_modes(self) -> None:
        result_path = "/tmp/run/results/resolving-r1.json"
        resolving_state = _make_state_in_reviewing()
        resolving_state.state = State.RESOLVING

        # 1) Autonomous mode (default: repo_cfg.csr_auto_resolve=True, override=None)
        cfg_auto = _make_repo_cfg(brief_max_bytes=12000)
        intake_default = _make_intake(frozen=True)
        auto_brief = render_stage_brief(
            stage=State.RESOLVING,
            substep=None,
            intake=intake_default,
            state=resolving_state,
            repo_cfg=cfg_auto,
            result_path=result_path,
        )
        self.assertIn("autonomous_triage=true", auto_brief)
        self.assertIn("Step 2", auto_brief)
        self.assertIn("triage_report_path", auto_brief)
        self.assertIn("triage.json", auto_brief)
        self.assertIn("apply-reactions", auto_brief)
        self.assertIn('vote == "up"', auto_brief)
        self.assertIn("git commit", auto_brief)
        self.assertIn("git push", auto_brief)
        self.assertIn("csr_post_push_resolve", auto_brief)
        self.assertIn("resolve-comments", auto_brief)
        self.assertIn("needs_human", auto_brief)
        self.assertIn("P0", auto_brief)
        self.assertIn('vote == "down"', auto_brief)
        self.assertIn("resolutions.json", auto_brief)
        self.assertNotIn("若当前技能要求人工确认分诊表且尚未提供人类决策", auto_brief)

        # 2) Semi-automatic mode via repo config (csr_auto_resolve=False, override=None)
        cfg_semi = _make_repo_cfg(brief_max_bytes=12000)
        cfg_semi.csr_auto_resolve = False
        semi_brief = render_stage_brief(
            stage=State.RESOLVING,
            substep=None,
            intake=intake_default,
            state=resolving_state,
            repo_cfg=cfg_semi,
            result_path=result_path,
        )
        self.assertNotIn("autonomous_triage=true", semi_brief)
        self.assertIn("若当前技能要求人工确认分诊表且尚未提供人类决策", semi_brief)
        self.assertIn("triage_report_path", semi_brief)

        # 3) Override precedence matrix
        # 3a) repo_cfg=True + override=False -> semi-automatic
        intake_opt_out = _make_intake(
            frozen=True,
            overrides=IntakeOverrides(csr_auto_resolve=False),
        )
        opt_out_brief = render_stage_brief(
            stage=State.RESOLVING,
            substep=None,
            intake=intake_opt_out,
            state=resolving_state,
            repo_cfg=cfg_auto,
            result_path=result_path,
        )
        self.assertNotIn("autonomous_triage=true", opt_out_brief)
        self.assertIn("若当前技能要求人工确认分诊表且尚未提供人类决策", opt_out_brief)

        # 3b) repo_cfg=False + override=True -> autonomous
        intake_opt_in = _make_intake(
            frozen=True,
            overrides=IntakeOverrides(csr_auto_resolve=True),
        )
        opt_in_brief = render_stage_brief(
            stage=State.RESOLVING,
            substep=None,
            intake=intake_opt_in,
            state=resolving_state,
            repo_cfg=cfg_semi,
            result_path=result_path,
        )
        self.assertIn("autonomous_triage=true", opt_in_brief)
        self.assertNotIn("若当前技能要求人工确认分诊表且尚未提供人类决策", opt_in_brief)

        # 4) Tight brief_max_bytes truncation under State.RESOLVING (autonomous mode)
        full_auto_brief = render_stage_brief(
            stage=State.RESOLVING,
            substep=None,
            intake=intake_default,
            state=resolving_state,
            repo_cfg=_make_repo_cfg(brief_max_bytes=20000),
            result_path=result_path,
            failure_summary="F" * 1500,
            human_decision="D" * 800,
        )
        prefix_part, _, rest = full_auto_brief.partition("## Human Decision")
        _, _, suffix_part = rest.partition("## Required JSON Output")
        fixed_overhead = len(
            f"{prefix_part.rstrip()}\n\n## Required JSON Output{suffix_part}".encode()
        )
        tight_max = fixed_overhead + 120
        tight_brief = render_stage_brief(
            stage=State.RESOLVING,
            substep=None,
            intake=intake_default,
            state=resolving_state,
            repo_cfg=_make_repo_cfg(brief_max_bytes=tight_max),
            result_path=result_path,
            failure_summary="审查失败详情 " * 300,
            human_decision="人工决策补充 " * 100,
        )
        self.assertLessEqual(len(tight_brief.encode("utf-8")), tight_max)
        self.assertIn("autonomous_triage=true", tight_brief)
        self.assertIn("## Required JSON Output", tight_brief)
        self.assertIn(result_path, tight_brief)
        self.assertTrue(tight_brief.rstrip().endswith("```"))

    def test_queued_transitions_workspace_ready_and_resumed_target(self) -> None:
        from factory.queue_scheduler import (
            activate_queued_resume,
            enqueue_run,
            park_resumed_in_queue,
        )

        cfg = _make_repo_cfg()
        frozen = RunState(run_id="r-q1", repo_name="traceboard", state=State.DESIGN_FROZEN)
        queued = enqueue_run(
            frozen,
            queued_at="2026-12-29T01:00:00Z",
            block_reason="CONCURRENCY_LIMIT",
        )
        self.assertEqual(queued.state, State.QUEUED)

        ready = on_workspace_ready(
            queued,
            worktree_path="/tmp/wt-q1",
            branch="factory/q1",
            intake=_make_intake(frozen=True),
        )
        self.assertEqual(ready.state, State.WORKSPACE_READY)
        self.assertIsNone(ready.queued_at)
        self.assertIsNone(ready.queue_block_reason)

        # WAITING_HUMAN -> QUEUED -> REVIEWING via park_resumed_in_queue & activate_queued_resume
        paused = escalate(_make_state_in_reviewing(), "NEEDS_HUMAN", "Confirm fix", [])
        paused.state = State.WAITING_HUMAN
        resumed = apply_resume(paused, cfg, decision_note="Go ahead")
        parked = park_resumed_in_queue(
            paused,
            resumed,
            queued_at="2026-12-29T01:10:00Z",
            block_reason="REPO_BUSY",
        )
        self.assertEqual(parked.state, State.QUEUED)
        self.assertEqual(parked.resume_target_state, State.REVIEWING)

        with self.assertRaises(InvalidTransitionError):
            on_workspace_ready(parked, worktree_path="/tmp/wt-q1", branch="factory/q1")

        activated = activate_queued_resume(parked)
        self.assertEqual(activated.state, State.REVIEWING)
        self.assertIsNone(activated.resume_target_state)
        self.assertIsNone(activated.queued_at)
        self.assertIsNone(activated.queue_block_reason)

    def test_apply_resume_from_queued_infers_budget_key_from_resume_target_state(self) -> None:
        from factory.queue_scheduler import park_resumed_in_queue

        cfg = _make_repo_cfg()
        paused = escalate(_make_state_in_reviewing(), "NEEDS_HUMAN", "Confirm fix", [])
        paused.state = State.WAITING_HUMAN
        resumed = apply_resume(paused, cfg, decision_note="Go ahead")
        parked = park_resumed_in_queue(
            paused,
            resumed,
            queued_at="2026-12-29T01:10:00Z",
            block_reason="REPO_BUSY",
        )
        crashed_in_queue = escalate(parked, "WORKER_CRASHED", "supervisor died", [])
        self.assertEqual(crashed_in_queue.escalation.paused_from_state, State.QUEUED)
        self.assertEqual(crashed_in_queue.resume_target_state, State.REVIEWING)

        re_resumed = apply_resume(crashed_in_queue, cfg, extra_rounds=2)
        self.assertEqual(re_resumed.state, State.REVIEWING)
        self.assertEqual(re_resumed.extra_budgets.review_rounds, 2)

    def test_transitions_clear_phase_wait_and_fixes_clear_awaiting_baseline_rereview(self) -> None:
        from factory.concurrency_models import PhaseWaitState

        cfg = _make_repo_cfg()
        pw = PhaseWaitState(kind="merge_lock", started_at="2026-12-29T00:00:00Z", holders=["other"], resource_key="k")

        # escalate, on_aborted, on_merged, apply_resume all clear phase_wait
        merging = RunState(run_id="r-pw", repo_name="traceboard", state=State.MERGING, phase_wait=pw)
        esc = escalate(merging, "MERGE_CONFLICT", "conflict", [])
        self.assertIsNone(esc.phase_wait)

        aborted = on_aborted(merging, reason="user abort")
        self.assertIsNone(aborted.phase_wait)

        merged = on_merged(merging, merge_commit_sha="msha")
        self.assertIsNone(merged.phase_wait)

        esc_with_pw = copy.deepcopy(esc)
        esc_with_pw.phase_wait = pw
        resumed = apply_resume(esc_with_pw, cfg)
        self.assertIsNone(resumed.phase_wait)

        # on_resolve_done(resolved), on_ci_fix_done, and on_local_fix_done clear awaiting_baseline_rereview
        resolving = RunState(
            run_id="r-abr",
            repo_name="traceboard",
            state=State.RESOLVING,
            last_stage_tree_fp="fp-1",
            phase_wait=pw,
        )
        resolving.concurrency_metrics.awaiting_baseline_rereview = True
        resolved = on_resolve_done(
            resolving,
            CSRResolveOutcome(status="resolved", modified_working_tree=True),
            tree_fp="fp-2",
            repo_cfg=cfg,
        )
        self.assertEqual(resolved.state, State.REVERIFYING)
        self.assertFalse(resolved.concurrency_metrics.awaiting_baseline_rereview)
        self.assertIsNone(resolved.phase_wait)

        ci_fixing = RunState(
            run_id="r-ci-abr",
            repo_name="traceboard",
            state=State.CI_FIXING,
            last_stage_tree_fp="fp-1",
        )
        ci_fixing.concurrency_metrics.awaiting_baseline_rereview = True
        ci_fixed = on_ci_fix_done(ci_fixing, tree_fp="fp-2")
        self.assertEqual(ci_fixed.state, State.REVERIFYING)
        self.assertFalse(ci_fixed.concurrency_metrics.awaiting_baseline_rereview)

        local_fixing = RunState(
            run_id="r-lf-abr",
            repo_name="traceboard",
            state=State.LOCAL_FIXING,
            last_stage_tree_fp="fp-1",
        )
        local_fixing.concurrency_metrics.awaiting_baseline_rereview = True
        local_fixed = on_local_fix_done(local_fixing, tree_fp="fp-2")
        self.assertEqual(local_fixed.state, State.REVERIFYING)
        self.assertFalse(local_fixed.concurrency_metrics.awaiting_baseline_rereview)

    def test_conflict_compensation_four_events_cap_and_manual_extra(self) -> None:
        from factory.review_budget import (
            build_review_budget_summary,
            effective_budget_limit,
            extract_conflict_compensation_events,
        )

        cfg = _make_repo_cfg(max_review_rounds=3, max_conflict_review_compensations=3)
        state = _make_state_in_reviewing(head_sha="sha1", tree_fp="tree1")
        state.budgets.review_rounds = 1

        expected_limits = [4, 5, 6, 6]
        expected_comps = [1, 2, 3, 3]
        for idx in range(4):
            cur_sha = f"sha{idx + 1}"
            nxt_sha = f"sha{idx + 2}"
            state = on_review_done(
                state,
                CSRReviewOutcome(head_sha=cur_sha, merge_allowed=True, score=5),
                cfg,
            )
            self.assertEqual(state.state, State.CI_WAITING)
            state = on_ci_result(
                state,
                ci_status=CIStatus(head_sha=cur_sha, state="SUCCESS"),
                repo_cfg=cfg,
            )
            self.assertEqual(state.state, State.MERGING)

            if idx % 2 == 0:
                state = escalate(
                    state,
                    "MERGE_CONFLICT",
                    "Remote PR mergeable=CONFLICTING",
                    [],
                    conflict_source="merging_pr_conflict",
                )
                expected_source = "merging_pr_conflict"
            else:
                state = on_merge_behind_rebased(state, repo_cfg=cfg, conflict=True)
                expected_source = "merging_rebase_conflict"

            self.assertEqual(state.state, State.ESCALATED)
            self.assertIsNotNone(state.pending_conflict_review_compensation)
            assert state.pending_conflict_review_compensation is not None
            self.assertEqual(state.pending_conflict_review_compensation.invalidated_head_sha, cur_sha)
            self.assertEqual(state.pending_conflict_review_compensation.source, expected_source)

            state = apply_resume(state, cfg, reverify=True)
            self.assertEqual(state.state, State.REVERIFYING)
            self.assertEqual(state.reverify_origin, ReverifyOrigin.MERGING_REBASE)

            state = on_reverify_done(
                state,
                passed=True,
                repo_cfg=cfg,
                head_sha=nxt_sha,
                tree_sha=f"git-tree-{idx + 2}",
                tree_fp=f"tree{idx + 2}",
            )
            self.assertEqual(state.state, State.REVIEWING)
            self.assertIsNone(state.pending_conflict_review_compensation)
            self.assertEqual(state.conflict_review_compensations, expected_comps[idx])
            self.assertEqual(
                effective_budget_limit(state, cfg, "review_rounds", "max_review_rounds"),
                expected_limits[idx],
            )
            self.assertEqual(state.extra_budgets.review_rounds, 0)
            self.assertEqual(state.budgets.review_rounds, 1)

            last_entry = state.history[-1]
            self.assertEqual(last_entry["event"], "reverify_passed")
            self.assertEqual(last_entry["invalidated_review_head_sha"], cur_sha)
            self.assertEqual(last_entry["new_head_sha"], nxt_sha)
            self.assertEqual(last_entry["review_budget_compensation_reason"], expected_source)
            if idx < 3:
                self.assertEqual(last_entry["review_budget_compensated"], 1)
                self.assertEqual(last_entry["effective_review_limit"], expected_limits[idx])
            else:
                self.assertEqual(last_entry["review_budget_compensated"], 0)
                self.assertEqual(last_entry["review_budget_compensation_skipped_reason"], "cap_reached")

        events = extract_conflict_compensation_events(state.history)
        self.assertEqual(len(events), 4)
        self.assertEqual([e["review_budget_compensated"] for e in events], [1, 1, 1, 0])

        # Exhaust review_rounds to 6/6 -> BUDGET_EXHAUSTED -> resume --extra-rounds 2 -> effective_limit=8
        state.budgets.review_rounds = 6
        exhausted = on_review_done(
            state,
            CSRReviewOutcome(
                head_sha="sha5",
                merge_allowed=False,
                score=2,
                open_blocking_fps=["fp-exhaust"],
                blocking_count=1,
            ),
            cfg,
        )
        self.assertEqual(exhausted.state, State.ESCALATED)
        assert exhausted.escalation is not None
        self.assertEqual(exhausted.escalation.code, "BUDGET_EXHAUSTED")

        resumed = apply_resume(exhausted, cfg, extra_rounds=2)
        self.assertEqual(resumed.state, State.REVIEWING)
        self.assertEqual(resumed.extra_budgets.review_rounds, 2)
        self.assertEqual(resumed.conflict_review_compensations, 3)
        self.assertEqual(effective_budget_limit(resumed, cfg, "review_rounds", "max_review_rounds"), 8)
        summary = build_review_budget_summary(resumed, cfg)
        self.assertEqual(
            summary,
            {
                "base_limit": 3,
                "used": 6,
                "manual_extra": 2,
                "conflict_compensated": 3,
                "compensation_cap": 3,
                "effective_limit": 8,
                "remaining": 2,
                "pending_compensation": None,
            },
        )

    def test_conflict_compensation_cap_disabled_and_lowered_cap(self) -> None:
        from factory.review_budget import build_review_budget_summary

        # 1) cap=0 disables grants cleanly
        cfg_disabled = _make_repo_cfg(max_review_rounds=3, max_conflict_review_compensations=0)
        s0 = _make_state_in_reviewing(head_sha="sha1", tree_fp="tree1")
        s0 = on_review_done(s0, CSRReviewOutcome(head_sha="sha1", merge_allowed=True, score=5), cfg_disabled)
        s0 = on_ci_result(s0, ci_status=CIStatus(head_sha="sha1", state="SUCCESS"), repo_cfg=cfg_disabled)
        s0 = on_merge_behind_rebased(s0, repo_cfg=cfg_disabled, conflict=True)
        s0 = apply_resume(s0, cfg_disabled, reverify=True)
        s0 = on_reverify_done(s0, passed=True, repo_cfg=cfg_disabled, head_sha="sha2", tree_sha="t2")
        self.assertEqual(s0.conflict_review_compensations, 0)
        self.assertIsNone(s0.pending_conflict_review_compensation)
        self.assertEqual(s0.history[-1]["review_budget_compensated"], 0)
        self.assertEqual(s0.history[-1]["review_budget_compensation_skipped_reason"], "disabled")

        # 2) Grant 2 rounds under cap=3, then lower cap to 1 -> no rollback, future grants halt, remaining >= 0
        cfg3 = _make_repo_cfg(max_review_rounds=3, max_conflict_review_compensations=3)
        s = _make_state_in_reviewing(head_sha="sha1", tree_fp="tree1")
        for idx in range(2):
            cur, nxt = f"sha{idx + 1}", f"sha{idx + 2}"
            s = on_review_done(s, CSRReviewOutcome(head_sha=cur, merge_allowed=True, score=5), cfg3)
            s = on_ci_result(s, ci_status=CIStatus(head_sha=cur, state="SUCCESS"), repo_cfg=cfg3)
            s = on_merge_behind_rebased(s, repo_cfg=cfg3, conflict=True)
            s = apply_resume(s, cfg3, reverify=True)
            s = on_reverify_done(s, passed=True, repo_cfg=cfg3, head_sha=nxt, tree_sha=f"t{idx + 2}")
        self.assertEqual(s.conflict_review_compensations, 2)

        cfg1 = _make_repo_cfg(max_review_rounds=3, max_conflict_review_compensations=1)
        s = on_review_done(s, CSRReviewOutcome(head_sha="sha3", merge_allowed=True, score=5), cfg1)
        s = on_ci_result(s, ci_status=CIStatus(head_sha="sha3", state="SUCCESS"), repo_cfg=cfg1)
        s = on_merge_behind_rebased(s, repo_cfg=cfg1, conflict=True)
        s = apply_resume(s, cfg1, reverify=True)
        s = on_reverify_done(s, passed=True, repo_cfg=cfg1, head_sha="sha4", tree_sha="t4")
        self.assertEqual(s.conflict_review_compensations, 2)
        self.assertEqual(s.history[-1]["review_budget_compensated"], 0)
        self.assertEqual(s.history[-1]["review_budget_compensation_skipped_reason"], "cap_reached")

        s.budgets.review_rounds = 6  # exceeds effective_limit=5
        summary = build_review_budget_summary(s, cfg1)
        self.assertEqual(summary["effective_limit"], 5)
        self.assertEqual(summary["remaining"], 0)
        s.budgets.review_rounds = 3
        self.assertEqual(build_review_budget_summary(s, cfg1)["remaining"], 2)

    def test_conflict_compensation_non_qualifying_triggers_never_arm_or_grant(self) -> None:
        from factory.review_budget import effective_budget_limit

        cfg = _make_repo_cfg(max_review_rounds=3, max_conflict_review_compensations=3)

        # 1) VERIFYING MERGE_CONFLICT does not arm
        verifying = RunState(
            run_id="r-v", repo_name="traceboard", state=State.VERIFYING,
            pr_number=42, head_sha="sha1", last_review_head_sha="sha1", last_review_merge_allowed=True,
        )
        esc_v = escalate(verifying, "MERGE_CONFLICT", "pre-verify conflict", [])
        self.assertIsNone(esc_v.pending_conflict_review_compensation)

        # 2) REVIEWING MERGE_CONFLICT does not arm
        reviewing = _make_state_in_reviewing(head_sha="sha1")
        reviewing.last_review_head_sha = "sha1"
        reviewing.last_review_merge_allowed = True
        esc_r = escalate(reviewing, "MERGE_CONFLICT", "pre-review conflict", [])
        self.assertIsNone(esc_r.pending_conflict_review_compensation)

        # 3) MERGING MERGE_CONFLICT with unapproved / mismatched head / missing PR does not arm
        base_merging = RunState(
            run_id="r-m", repo_name="traceboard", state=State.MERGING,
            worktree_path="/tmp/wt", branch="factory/m", pr_number=42,
            head_sha="sha1", last_review_head_sha="sha1", last_review_merge_allowed=True,
        )
        m_unapproved = copy.deepcopy(base_merging)
        m_unapproved.last_review_merge_allowed = False
        self.assertIsNone(escalate(m_unapproved, "MERGE_CONFLICT", "c", []).pending_conflict_review_compensation)

        m_mismatch = copy.deepcopy(base_merging)
        m_mismatch.last_review_head_sha = "sha-old"
        self.assertIsNone(escalate(m_mismatch, "MERGE_CONFLICT", "c", []).pending_conflict_review_compensation)

        m_no_pr = copy.deepcopy(base_merging)
        m_no_pr.pr_number = None
        self.assertIsNone(escalate(m_no_pr, "MERGE_CONFLICT", "c", []).pending_conflict_review_compensation)

        # 4) Ordinary MERGING errors (MERGE_REBASE_FAILED / MERGE_GATE_CI_NOT_GREEN) do not arm
        self.assertIsNone(escalate(base_merging, "MERGE_REBASE_FAILED", "err", []).pending_conflict_review_compensation)
        self.assertIsNone(escalate(base_merging, "MERGE_GATE_CI_NOT_GREEN", "ci", []).pending_conflict_review_compensation)

        # 5) Conflict-free BEHIND auto-rebase -> REVERIFYING -> REVIEWING grants 0
        rv_clean = on_merge_behind_rebased(base_merging, repo_cfg=cfg, head_sha="sha-rebased", tree_fp="t2", conflict=False)
        self.assertIsNone(rv_clean.pending_conflict_review_compensation)
        back_clean = on_reverify_done(rv_clean, passed=True, repo_cfg=cfg, head_sha="sha-new", tree_sha="t2")
        self.assertEqual(back_clean.conflict_review_compensations, 0)
        self.assertNotIn("review_budget_compensated", back_clean.history[-1])

        # 6) RESOLVING -> REVERIFYING -> REVIEWING and CI_FIXING -> REVERIFYING -> REVIEWING grant 0
        resolving = RunState(run_id="r-res", repo_name="traceboard", state=State.RESOLVING, pr_number=42, last_stage_tree_fp="t1")
        rv_res = on_resolve_done(resolving, CSRResolveOutcome(status="resolved", modified_working_tree=True), tree_fp="t2", repo_cfg=cfg)
        back_res = on_reverify_done(rv_res, passed=True, repo_cfg=cfg, head_sha="sha2", tree_sha="gt2")
        self.assertEqual(back_res.conflict_review_compensations, 0)

        ci_fix = RunState(run_id="r-ci", repo_name="traceboard", state=State.CI_FIXING, pr_number=42, last_stage_tree_fp="t1")
        rv_ci = on_ci_fix_done(ci_fix, tree_fp="t2")
        back_ci = on_reverify_done(rv_ci, passed=True, repo_cfg=cfg, head_sha="sha3", tree_sha="gt3")
        self.assertEqual(back_ci.conflict_review_compensations, 0)

        # 7) Other 4 budgets are completely unaffected by conflict_review_compensations
        s_comp = copy.deepcopy(base_merging)
        s_comp.conflict_review_compensations = 3
        self.assertEqual(effective_budget_limit(s_comp, cfg, "review_rounds", "max_review_rounds"), 6)
        self.assertEqual(effective_budget_limit(s_comp, cfg, "dev_fix_rounds", "max_dev_fix_rounds"), cfg.budgets.max_dev_fix_rounds)
        self.assertEqual(effective_budget_limit(s_comp, cfg, "local_fix_rounds", "max_local_fix_rounds"), cfg.budgets.max_local_fix_rounds)
        self.assertEqual(effective_budget_limit(s_comp, cfg, "ci_fix_rounds", "max_ci_fix_rounds"), cfg.budgets.max_ci_fix_rounds)
        self.assertEqual(effective_budget_limit(s_comp, cfg, "rebase_rounds", "max_rebase_rounds"), cfg.budgets.max_rebase_rounds)

    def test_conflict_compensation_retry_queue_park_and_idempotent_dedup(self) -> None:
        from factory.queue_scheduler import activate_queued_resume, park_resumed_in_queue
        from factory.review_budget import (
            arm_conflict_review_compensation,
            settle_conflict_review_compensation,
        )

        cfg = _make_repo_cfg(max_review_rounds=3, max_conflict_review_compensations=3)
        s = _make_state_in_reviewing(head_sha="sha1", tree_fp="tree1")
        s = on_review_done(s, CSRReviewOutcome(head_sha="sha1", merge_allowed=True, score=5), cfg)
        s = on_ci_result(s, ci_status=CIStatus(head_sha="sha1", state="SUCCESS"), repo_cfg=cfg)

        # MERGING MERGE_CONFLICT arms pending without granting yet
        paused = on_merge_behind_rebased(s, repo_cfg=cfg, conflict=True)
        self.assertEqual(paused.conflict_review_compensations, 0)
        self.assertIsNotNone(paused.pending_conflict_review_compensation)

        # resume --reverify -> park in QUEUED -> crash in QUEUED -> resume -> park -> activate
        resumed = apply_resume(paused, cfg, reverify=True)
        self.assertEqual(resumed.conflict_review_compensations, 0)
        self.assertIsNotNone(resumed.pending_conflict_review_compensation)

        parked = park_resumed_in_queue(paused, resumed, queued_at="2026-12-29T01:00:00Z", block_reason="REPO_BUSY")
        self.assertEqual(parked.state, State.QUEUED)
        self.assertEqual(parked.conflict_review_compensations, 0)
        self.assertIsNotNone(parked.pending_conflict_review_compensation)

        crashed_q = escalate(parked, "WORKER_CRASHED", "worker died in queue", [])
        self.assertIsNotNone(crashed_q.pending_conflict_review_compensation)
        resumed_from_q = apply_resume(crashed_q, cfg)
        self.assertEqual(resumed_from_q.state, State.REVERIFYING)
        self.assertEqual(resumed_from_q.reverify_origin, ReverifyOrigin.MERGING_REBASE)
        self.assertIsNotNone(resumed_from_q.pending_conflict_review_compensation)

        parked2 = park_resumed_in_queue(crashed_q, resumed_from_q, queued_at="2026-12-29T01:05:00Z", block_reason="REPO_BUSY")
        rv = activate_queued_resume(parked2)
        self.assertEqual(rv.state, State.REVERIFYING)
        self.assertEqual(rv.conflict_review_compensations, 0)
        self.assertIsNotNone(rv.pending_conflict_review_compensation)

        # POST_REBASE_VERIFY_FAILED, GIT_PUSH_FAILED, WORKER_CRASHED preserve pending and grant 0
        for fail_step in ("verify", "push", "crash"):
            if fail_step == "verify":
                failed = on_reverify_done(rv, passed=False, repo_cfg=cfg, failure_summary="test failed")
                self.assertEqual(failed.escalation.code, "POST_REBASE_VERIFY_FAILED")
            elif fail_step == "push":
                failed = escalate(rv, "GIT_PUSH_FAILED", "push rejected", [])
            else:
                failed = escalate(rv, "WORKER_CRASHED", "crashed during reverify", [])
            self.assertEqual(failed.conflict_review_compensations, 0)
            self.assertIsNotNone(failed.pending_conflict_review_compensation)
            rv = apply_resume(failed, cfg)
            self.assertEqual(rv.state, State.REVERIFYING)
            self.assertEqual(rv.reverify_origin, ReverifyOrigin.MERGING_REBASE)
            self.assertIsNotNone(rv.pending_conflict_review_compensation)

        # Succeeding with new HEAD grants +1 exactly once and records dedup key
        done = on_reverify_done(rv, passed=True, repo_cfg=cfg, head_sha="sha2", tree_sha="gt2")
        self.assertEqual(done.conflict_review_compensations, 1)
        self.assertIsNone(done.pending_conflict_review_compensation)
        self.assertIn("pr:42:head:sha1", done.compensated_review_keys)

        # Duplicate arm or settle for same (pr_number=42, head=sha1) is a no-op
        dup_merging = copy.deepcopy(s)
        dup_merging.compensated_review_keys = list(done.compensated_review_keys)
        dup_merging.conflict_review_compensations = done.conflict_review_compensations
        self.assertIsNone(arm_conflict_review_compensation(dup_merging))

        dup_rv = copy.deepcopy(rv)
        dup_rv.compensated_review_keys = list(done.compensated_review_keys)
        dup_rv.conflict_review_compensations = done.conflict_review_compensations
        delta, meta = settle_conflict_review_compensation(dup_rv, repo_cfg=cfg, new_head_sha="sha3")
        self.assertEqual(delta, 0)
        self.assertEqual(dup_rv.conflict_review_compensations, 1)
        self.assertEqual(meta["review_budget_compensation_skipped_reason"], "duplicate_conflict_head")

    def test_conflict_compensation_clears_pending_on_unchanged_head_and_unrelated_paths(self) -> None:
        cfg = _make_repo_cfg(max_review_rounds=3, max_conflict_review_compensations=3)
        base = _make_state_in_reviewing(head_sha="sha1", tree_fp="tree1")
        base = on_review_done(base, CSRReviewOutcome(head_sha="sha1", merge_allowed=True, score=5), cfg)
        base = on_ci_result(base, ci_status=CIStatus(head_sha="sha1", state="SUCCESS"), repo_cfg=cfg)
        paused = on_merge_behind_rebased(base, repo_cfg=cfg, conflict=True)
        self.assertIsNotNone(paused.pending_conflict_review_compensation)

        # 1) Unchanged HEAD clears pending and does not leak to later RESOLVING -> REVERIFYING
        rv_same = apply_resume(paused, cfg, reverify=True)
        done_same = on_reverify_done(rv_same, passed=True, repo_cfg=cfg, head_sha="sha1", tree_sha="gt1")
        self.assertEqual(done_same.conflict_review_compensations, 0)
        self.assertIsNone(done_same.pending_conflict_review_compensation)
        self.assertEqual(done_same.history[-1]["review_budget_compensation_skipped_reason"], "head_unchanged")

        after_fail = on_review_done(
            done_same,
            CSRReviewOutcome(head_sha="sha1", merge_allowed=False, score=2, open_blocking_fps=["fp1"], blocking_count=1),
            cfg,
        )
        rv_res = on_resolve_done(
            after_fail,
            CSRResolveOutcome(status="resolved", modified_working_tree=True),
            tree_fp="tree-res",
            repo_cfg=cfg,
        )
        done_res = on_reverify_done(rv_res, passed=True, repo_cfg=cfg, head_sha="sha2", tree_sha="gt2")
        self.assertEqual(done_res.conflict_review_compensations, 0)

        # 2) Empty HEAD clears pending with skipped_reason="empty_head"
        rv_empty = apply_resume(paused, cfg, reverify=True)
        done_empty = on_reverify_done(rv_empty, passed=True, repo_cfg=cfg, head_sha="", tree_sha="gt1")
        self.assertEqual(done_empty.conflict_review_compensations, 0)
        self.assertIsNone(done_empty.pending_conflict_review_compensation)
        self.assertEqual(done_empty.history[-1]["review_budget_compensation_skipped_reason"], "empty_head")

        # 3) Plain resume (reverify=False) -> target=MERGING clears pending, so clean BEHIND rebase grants 0
        back_merging = apply_resume(paused, cfg, reverify=False)
        self.assertEqual(back_merging.state, State.MERGING)
        self.assertIsNone(back_merging.pending_conflict_review_compensation)
        rv_clean = on_merge_behind_rebased(back_merging, repo_cfg=cfg, head_sha="sha2", tree_fp="t2", conflict=False)
        done_clean = on_reverify_done(rv_clean, passed=True, repo_cfg=cfg, head_sha="sha2", tree_sha="gt2")
        self.assertEqual(done_clean.conflict_review_compensations, 0)

        # 4) on_aborted and on_merged clear pending
        aborted = on_aborted(paused, reason="user abort")
        self.assertIsNone(aborted.pending_conflict_review_compensation)
        merging_with_pending = copy.deepcopy(base)
        merging_with_pending.pending_conflict_review_compensation = copy.deepcopy(paused.pending_conflict_review_compensation)
        merged = on_merged(merging_with_pending, merge_commit_sha="msha")
        self.assertIsNone(merged.pending_conflict_review_compensation)

    def test_conflict_compensation_preserves_no_progress_invalidates_approval_and_isolates_manual_extra(self) -> None:
        cfg = _make_repo_cfg(max_review_rounds=3, max_conflict_review_compensations=3)
        s = _make_state_in_reviewing(head_sha="sha1", tree_fp="tree1")
        s.budgets.review_rounds = 2
        s = on_review_done(s, CSRReviewOutcome(head_sha="sha1", merge_allowed=True, score=5), cfg)
        s = on_ci_result(s, ci_status=CIStatus(head_sha="sha1", state="SUCCESS"), repo_cfg=cfg)
        s = on_merge_behind_rebased(s, repo_cfg=cfg, conflict=True)
        s = apply_resume(s, cfg, reverify=True)
        s = on_reverify_done(s, passed=True, repo_cfg=cfg, head_sha="sha2", tree_sha="gt2")

        # 1) Stale approval from sha1 is invalidated on re-entering REVIEWING
        self.assertEqual(s.state, State.REVIEWING)
        self.assertEqual(s.conflict_review_compensations, 1)
        self.assertFalse(s.last_review_merge_allowed)

        # 2) NO_PROGRESS still takes priority even with compensated remaining budget (used=2, effective_limit=4)
        resolving = on_review_done(
            s,
            CSRReviewOutcome(head_sha="sha2", merge_allowed=False, score=2, open_blocking_fps=["fp-a"], blocking_count=1),
            cfg,
        )
        self.assertEqual(resolving.state, State.RESOLVING)
        self.assertEqual(resolving.budgets.review_rounds, 3)
        rereview = on_resolve_done(
            resolving,
            CSRResolveOutcome(status="dismissed_only", modified_working_tree=False),
            tree_fp="tree1",
            repo_cfg=cfg,
        )
        no_prog = on_review_done(
            rereview,
            CSRReviewOutcome(head_sha="sha2", merge_allowed=False, score=2, open_blocking_fps=["fp-a"], blocking_count=1),
            cfg,
        )
        self.assertEqual(no_prog.state, State.ESCALATED)
        assert no_prog.escalation is not None
        self.assertEqual(no_prog.escalation.code, "NO_PROGRESS")

        # 3) Manual extra_rounds mutates only extra_budgets.review_rounds, never conflict_review_compensations
        resumed = apply_resume(no_prog, cfg, extra_rounds=1)
        self.assertEqual(resumed.extra_budgets.review_rounds, 1)
        self.assertEqual(resumed.conflict_review_compensations, 1)


if __name__ == "__main__":
    unittest.main()
