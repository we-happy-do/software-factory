"""Tests for local review oscillation early-stop and human accept-review waiver."""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from factory import cli, engine_merge, machine, progress, reporting
from factory.csr_bridge import evaluate_csr_review
from factory.engine_helpers import StageContext
from factory.models import (
    ActiveAgentRef,
    BudgetsConfig,
    CIStatus,
    CSRResolveOutcome,
    CSRReviewOutcome,
    DesignRef,
    IntakeSource,
    IntakeSpec,
    PendingDispatch,
    PRSnapshot,
    RepoConfig,
    RunState,
    TargetRepoRef,
)
from factory.states import State
from factory.store import RunStore


def _cfg(*, max_review_rounds: int = 3) -> RepoConfig:
    return RepoConfig(
        name="demo",
        root="/tmp/demo",
        budgets=BudgetsConfig(max_review_rounds=max_review_rounds),
    )


def _detail(
    fp: str,
    *,
    fid: str = "F-1",
    file: str = "src/app.py",
    category: str = "error_handling",
    severity: str = "P1",
    title: str = "Issue title",
) -> dict[str, Any]:
    return {
        "fp": fp,
        "id": fid,
        "file": file,
        "category": category,
        "severity": severity,
        "title": title,
    }


def _outcome(
    sha: str,
    details: list[dict[str, Any]],
    *,
    merge_allowed: bool = False,
    score: int = 3,
    fps: list[str] | None = None,
    blocking_count: int | None = None,
) -> CSRReviewOutcome:
    resolved_fps = [d["fp"] for d in details] if fps is None else list(fps)
    count = len(resolved_fps) if blocking_count is None else blocking_count
    return CSRReviewOutcome(
        head_sha=sha,
        merge_allowed=merge_allowed,
        score=score,
        open_blocking_fps=resolved_fps,
        open_blocking_details=details,
        blocking_count=count,
        csr_run_dir=f"/tmp/csr/{sha}",
        final_json_path=f"/tmp/csr/{sha}/final.json",
        summary=f"review {sha}",
    )


def _reviewing_state(sha: str = "sha-1", *, review_rounds: int = 0) -> RunState:
    st = RunState(
        run_id="run-1",
        repo_name="demo",
        state=State.REVIEWING,
        worktree_path="/tmp/demo-wt",
        branch="factory/run-1",
        pr_number=42,
        pr_url="https://github.com/org/demo/pull/42",
        head_sha=sha,
        last_verified_head_sha=sha,
        last_verified_tree_sha="tree-1",
    )
    st.budgets.review_rounds = review_rounds
    return st


class TestCSRBridgeDetailsAndModelCompat(unittest.TestCase):
    def test_evaluate_csr_review_extracts_compact_blocking_details(self) -> None:
        final_data = {
            "strictness": 2,
            "score_result": {
                "merge_allowed": False,
                "score": 3,
                "blocking_counts": {"P0": 0, "P1": 2},
                "verdict": "Changes requested",
            },
            "findings": [
                {
                    "id": "F-2",
                    "fp": "fp-b",
                    "file": "src/service.py",
                    "category": "concurrency",
                    "severity": "p1",
                    "title": "Race condition on cache update",
                    "status": "open",
                },
                {
                    "id": "F-1",
                    "fp": "fp-a",
                    "file": "./src/service.py",
                    "category": "error_handling",
                    "severity": "P1",
                    "title": "Swallowed exception",
                    "status": "still_open",
                },
                {
                    "id": "F-3",
                    "fp": "fp-p2",
                    "file": "src/service.py",
                    "category": "style",
                    "severity": "P2",
                    "title": "Advisory only",
                    "status": "open",
                },
            ],
        }
        outcome = evaluate_csr_review(
            {"status": "completed", "final_json_path": "/tmp/final.json"},
            {"pr_info": {"head_sha": "sha-abc"}},
            final_data,
            expected_head_sha="sha-abc",
        )
        self.assertEqual(outcome.open_blocking_fps, ["fp-a", "fp-b"])
        self.assertEqual(
            outcome.open_blocking_details,
            [
                {
                    "fp": "fp-a",
                    "id": "F-1",
                    "file": "./src/service.py",
                    "category": "error_handling",
                    "severity": "P1",
                    "title": "Swallowed exception",
                },
                {
                    "fp": "fp-b",
                    "id": "F-2",
                    "file": "src/service.py",
                    "category": "concurrency",
                    "severity": "P1",
                    "title": "Race condition on cache update",
                },
            ],
        )

    def test_evaluate_csr_review_compatible_with_minimal_fixture(self) -> None:
        final_data = {
            "strictness": 2,
            "score_result": {"merge_allowed": False, "score": 3, "blocking_counts": {"P1": 1}},
            "findings": [{"fp": "fp-min", "severity": "P1", "status": "open"}],
        }
        outcome = evaluate_csr_review(
            {"status": "completed"},
            {"pr_info": {"head_sha": "sha-min"}},
            final_data,
            expected_head_sha="sha-min",
        )
        self.assertEqual(
            outcome.open_blocking_details,
            [{"fp": "fp-min", "id": "", "file": "", "category": "", "severity": "P1", "title": ""}],
        )

    def test_legacy_run_state_loads_with_empty_blocking_details(self) -> None:
        raw = RunState(run_id="legacy", repo_name="demo", state=State.REVIEWING).to_dict()
        raw.pop("last_review_blocking_details", None)
        loaded = RunState.from_dict(raw)
        self.assertEqual(loaded.last_review_blocking_details, [])


class TestReviewOscillationEarlyStop(unittest.TestCase):
    def test_two_round_oscillation_early_stops_without_consuming_extra_budget(self) -> None:
        cfg = _cfg(max_review_rounds=3)
        st = _reviewing_state("sha-1")
        r1 = machine.on_review_done(
            st,
            _outcome(
                "sha-1",
                [
                    _detail(
                        "fp-1",
                        fid="F-10",
                        file="./src/foo.py",
                        category="validation",
                        severity="P1",
                        title="Missing nil check",
                    )
                ],
            ),
            cfg,
        )
        self.assertEqual(r1.state, State.RESOLVING)
        self.assertEqual(r1.budgets.review_rounds, 1)

        # Simulate resolve + reverify producing sha-2
        r2_in = copy.deepcopy(r1)
        r2_in.state = State.REVIEWING
        r2_in.head_sha = "sha-2"

        r2 = machine.on_review_done(
            r2_in,
            _outcome(
                "sha-2",
                [
                    _detail(
                        "fp-2",
                        fid="F-21",
                        file="src/foo.py",
                        category="Validation",
                        severity="P1",
                        title="Over-strict guard breaks empty list",
                    )
                ],
            ),
            cfg,
        )
        self.assertEqual(r2.state, State.WAITING_HUMAN)
        self.assertEqual(r2.budgets.review_rounds, 1)  # Did NOT consume next review_rounds
        self.assertEqual(r2.last_review_head_sha, "sha-2")
        self.assertEqual(r2.last_review_blocking_fps, ["fp-2"])
        self.assertEqual(len(r2.last_review_blocking_details), 1)
        self.assertFalse(r2.last_review_merge_allowed)
        self.assertIsNotNone(r2.escalation)
        assert r2.escalation is not None
        self.assertEqual(r2.escalation.code, "NEEDS_HUMAN")
        self.assertEqual(r2.escalation.paused_from_state, State.REVIEWING)
        for token in (
            "src/foo.py",
            "validation",
            "sha-1",
            "sha-2",
            "F-10",
            "Missing nil check",
            "F-21",
            "Over-strict guard breaks empty list",
        ):
            self.assertIn(token, r2.escalation.reason)
        actions_text = "\n".join(r2.escalation.suggested_actions)
        self.assertIn("--note", actions_text)
        self.assertIn("--accept-review", actions_text)

        # Path 1: resume --note continues directly to RESOLVING (avoids same-SHA NO_PROGRESS), consumes budget
        resumed_resolve = machine.apply_resume(
            r2, cfg, decision_note="Keep empty list allowed and guard None only"
        )
        self.assertEqual(resumed_resolve.state, State.RESOLVING)
        self.assertEqual(resumed_resolve.budgets.review_rounds, 2)
        self.assertEqual(resumed_resolve.budgets.local_fix_rounds, 0)
        self.assertIn("Keep empty list allowed", resumed_resolve.pending_human_decision or "")

        # Path 1 budget check when exhausted
        tight_cfg = _cfg(max_review_rounds=1)
        with self.assertRaises(ValueError):
            machine.apply_resume(r2, tight_cfg, decision_note="Try again without extra rounds")
        resumed_with_extra = machine.apply_resume(
            r2, tight_cfg, decision_note="Try again", extra_rounds=1
        )
        self.assertEqual(resumed_with_extra.state, State.RESOLVING)
        self.assertEqual(resumed_with_extra.budgets.review_rounds, 2)
        self.assertEqual(resumed_with_extra.extra_budgets.review_rounds, 1)

        # Path 2: resume --accept-review enters CI_WAITING
        accepted = machine.apply_resume(
            r2, cfg, decision_note="Verified trade-off is acceptable", accept_review=True
        )
        self.assertEqual(accepted.state, State.CI_WAITING)
        self.assertTrue(accepted.last_review_merge_allowed)
        self.assertEqual(accepted.last_review_head_sha, "sha-2")

    def test_counterexamples_do_not_early_stop(self) -> None:
        cfg = _cfg(max_review_rounds=4)

        def _after_r1(details1: list[dict[str, Any]]) -> RunState:
            st = _reviewing_state("sha-1")
            r1 = machine.on_review_done(st, _outcome("sha-1", details1), cfg)
            self.assertEqual(r1.state, State.RESOLVING)
            r1.state = State.REVIEWING
            r1.head_sha = "sha-2"
            return r1

        # 1. Same SHA -> NO_PROGRESS (not early-stop)
        r1_same = _after_r1([_detail("fp-1")])
        r1_same.head_sha = "sha-1"
        same_res = machine.on_review_done(r1_same, _outcome("sha-1", [_detail("fp-1")]), cfg)
        self.assertEqual(same_res.state, State.ESCALATED)
        assert same_res.escalation is not None
        self.assertEqual(same_res.escalation.code, "NO_PROGRESS")

        # 2. Add-only (old fp still present, no old fp disappeared)
        r2_add = machine.on_review_done(
            _after_r1([_detail("fp-1")]),
            _outcome("sha-2", [_detail("fp-1"), _detail("fp-2", fid="F-2")]),
            cfg,
        )
        self.assertEqual(r2_add.state, State.RESOLVING)

        # 3. Blocking count decreased (2 -> 1)
        r2_dec = machine.on_review_done(
            _after_r1([_detail("fp-1", fid="F-1"), _detail("fp-2", fid="F-2")]),
            _outcome("sha-2", [_detail("fp-3", fid="F-3")]),
            cfg,
        )
        self.assertEqual(r2_dec.state, State.RESOLVING)

        # 4. Different files
        r2_file = machine.on_review_done(
            _after_r1([_detail("fp-1", file="src/a.py")]),
            _outcome("sha-2", [_detail("fp-2", file="src/b.py")]),
            cfg,
        )
        self.assertEqual(r2_file.state, State.RESOLVING)

        # 5. Different categories
        r2_cat = machine.on_review_done(
            _after_r1([_detail("fp-1", category="security")]),
            _outcome("sha-2", [_detail("fp-2", category="performance")]),
            cfg,
        )
        self.assertEqual(r2_cat.state, State.RESOLVING)

        # 6. Contains P0 (round 2 or round 1)
        r2_p0 = machine.on_review_done(
            _after_r1([_detail("fp-1", severity="P1")]),
            _outcome("sha-2", [_detail("fp-2", severity="P0")]),
            cfg,
        )
        self.assertEqual(r2_p0.state, State.RESOLVING)

        r2_prev_p0 = machine.on_review_done(
            _after_r1([_detail("fp-1", severity="P0")]),
            _outcome("sha-2", [_detail("fp-2", severity="P1")]),
            cfg,
        )
        self.assertEqual(r2_prev_p0.state, State.RESOLVING)

        # 7. Legacy state (missing last_review_blocking_details)
        legacy = _after_r1([_detail("fp-1")])
        legacy.last_review_blocking_details = []
        r2_legacy = machine.on_review_done(legacy, _outcome("sha-2", [_detail("fp-2")]), cfg)
        self.assertEqual(r2_legacy.state, State.RESOLVING)

        # 8. Incomplete evidence (blocking_count mismatch with details/fps)
        r2_incomplete = machine.on_review_done(
            _after_r1([_detail("fp-1")]),
            _outcome("sha-2", [_detail("fp-2")], blocking_count=2),
            cfg,
        )
        self.assertEqual(r2_incomplete.state, State.RESOLVING)

        # 9. Round 1 blocking_count mismatch clears stored details so round 2 does not early-stop
        st_m = _reviewing_state("sha-1")
        r1_mismatch = machine.on_review_done(
            st_m,
            _outcome("sha-1", [_detail("fp-1")], blocking_count=2),
            cfg,
        )
        self.assertEqual(r1_mismatch.state, State.RESOLVING)
        self.assertEqual(r1_mismatch.last_review_head_sha, "sha-1")
        self.assertEqual(r1_mismatch.last_review_blocking_fps, ["fp-1"])
        self.assertEqual(r1_mismatch.last_review_blocking_details, [])
        r1_mismatch.state = State.REVIEWING
        r1_mismatch.head_sha = "sha-2"
        r2_after_mismatch = machine.on_review_done(
            r1_mismatch,
            _outcome("sha-2", [_detail("fp-2", fid="F-2")]),
            cfg,
        )
        self.assertEqual(r2_after_mismatch.state, State.RESOLVING)


class TestAcceptReviewWaiver(unittest.TestCase):
    def _paused_budget_exhausted(
        self,
        details: list[dict[str, Any]],
        *,
        sha: str = "sha-2",
        max_review_rounds: int = 1,
    ) -> RunState:
        cfg = _cfg(max_review_rounds=max_review_rounds)
        st = _reviewing_state(sha, review_rounds=max_review_rounds)
        esc = machine.on_review_done(st, _outcome(sha, details), cfg)
        self.assertEqual(esc.state, State.ESCALATED)
        assert esc.escalation is not None
        self.assertEqual(esc.escalation.code, "BUDGET_EXHAUSTED")
        return esc

    def test_budget_exhausted_syncs_new_p0_and_blocks_accept_review(self) -> None:
        cfg = _cfg(max_review_rounds=1)
        st = _reviewing_state("sha-1", review_rounds=0)
        r1 = machine.on_review_done(st, _outcome("sha-1", [_detail("fp-1", severity="P1")]), cfg)
        r1.state = State.REVIEWING
        r1.head_sha = "sha-2"
        # Round 2 exhausts budget AND introduces a P0 finding
        esc = machine.on_review_done(r1, _outcome("sha-2", [_detail("fp-p0", severity="P0")]), cfg)
        self.assertEqual(esc.state, State.ESCALATED)
        self.assertEqual(esc.last_review_head_sha, "sha-2")
        self.assertEqual(esc.last_review_blocking_fps, ["fp-p0"])
        self.assertFalse(esc.last_review_merge_allowed)
        with self.assertRaises(ValueError):
            machine.apply_resume(esc, cfg, decision_note="Try to waive P0", accept_review=True)

    def test_budget_exhausted_count_mismatch_clears_details_and_blocks_accept_review(self) -> None:
        cfg = _cfg(max_review_rounds=1)
        st = _reviewing_state("sha-2", review_rounds=1)
        esc = machine.on_review_done(
            st,
            _outcome("sha-2", [_detail("fp-1", severity="P1")], blocking_count=2),
            cfg,
        )
        self.assertEqual(esc.state, State.ESCALATED)
        self.assertEqual(esc.last_review_head_sha, "sha-2")
        self.assertEqual(esc.last_review_blocking_fps, ["fp-1"])
        self.assertEqual(esc.last_review_blocking_details, [])
        self.assertFalse(esc.last_review_merge_allowed)
        with self.assertRaises(ValueError):
            machine.apply_resume(
                esc, cfg, decision_note="Try waive partial snapshot", accept_review=True
            )

    def test_legacy_minimal_details_readable_but_rejected_by_accept_review(self) -> None:
        cfg = _cfg(max_review_rounds=1)
        final_data = {
            "strictness": 2,
            "score_result": {"merge_allowed": False, "score": 3, "blocking_counts": {"P1": 1}},
            "findings": [{"fp": "fp-min", "severity": "P1", "status": "open"}],
        }
        outcome = evaluate_csr_review(
            {"status": "completed"},
            {"pr_info": {"head_sha": "sha-min"}},
            final_data,
            expected_head_sha="sha-min",
        )
        st = _reviewing_state("sha-min", review_rounds=1)
        esc = machine.on_review_done(st, outcome, cfg)
        self.assertEqual(esc.state, State.ESCALATED)
        self.assertEqual(esc.last_review_blocking_fps, ["fp-min"])
        self.assertEqual(esc.last_review_blocking_details, [])
        with self.assertRaises(ValueError):
            machine.apply_resume(
                esc, cfg, decision_note="Try waive legacy minimal", accept_review=True
            )

        # Even if a legacy RunState loaded from disk contains partial details, accept-review rejects it
        for missing_field in ("id", "file", "category", "title"):
            partial_detail = _detail("fp-min", severity="P1")
            partial_detail[missing_field] = ""
            raw = self._paused_budget_exhausted(
                [_detail("fp-min", severity="P1")], sha="sha-min"
            ).to_dict()
            raw["last_review_blocking_details"] = [partial_detail]
            loaded = RunState.from_dict(raw)
            self.assertEqual(loaded.last_review_blocking_details, [partial_detail])
            with self.assertRaises(ValueError):
                machine.apply_resume(
                    loaded, cfg, decision_note="Try waive incomplete detail", accept_review=True
                )

    def test_accept_review_rejects_all_invalid_conditions(self) -> None:
        cfg = _cfg(max_review_rounds=1)
        valid_esc = self._paused_budget_exhausted([_detail("fp-1", severity="P1")])

        # Missing reason
        with self.assertRaises(ValueError):
            machine.apply_resume(valid_esc, cfg, decision_note="   ", accept_review=True)

        # Mutex with --reverify / --extra-rounds
        with self.assertRaises(ValueError):
            machine.apply_resume(
                valid_esc, cfg, decision_note="ok", reverify=True, accept_review=True
            )
        with self.assertRaises(ValueError):
            machine.apply_resume(
                valid_esc, cfg, decision_note="ok", extra_rounds=1, accept_review=True
            )

        # Active agent or pending dispatch
        with_active = copy.deepcopy(valid_esc)
        with_active.active_agent = ActiveAgentRef(agent_id="a1", state=State.REVIEWING)
        with self.assertRaises(ValueError):
            machine.apply_resume(with_active, cfg, decision_note="ok", accept_review=True)

        with_pending = copy.deepcopy(valid_esc)
        with_pending.pending_dispatch = PendingDispatch(
            "t1", State.REVIEWING, None, 1, "codex", "/tmp/r.json"
        )
        with self.assertRaises(ValueError):
            machine.apply_resume(with_pending, cfg, decision_note="ok", accept_review=True)

        # Missing PR
        no_pr = copy.deepcopy(valid_esc)
        no_pr.pr_number = None
        with self.assertRaises(ValueError):
            machine.apply_resume(no_pr, cfg, decision_note="ok", accept_review=True)

        # Missing or mismatched last_review_head_sha (never backfill with current head_sha)
        missing_sha = copy.deepcopy(valid_esc)
        missing_sha.last_review_head_sha = None
        with self.assertRaises(ValueError):
            machine.apply_resume(missing_sha, cfg, decision_note="ok", accept_review=True)

        stale_sha = copy.deepcopy(valid_esc)
        stale_sha.last_review_head_sha = "sha-old"
        with self.assertRaises(ValueError):
            machine.apply_resume(stale_sha, cfg, decision_note="ok", accept_review=True)

        # Unknown severity
        unk_sev = copy.deepcopy(valid_esc)
        unk_sev.last_review_blocking_details = [_detail("fp-1", severity="HIGH")]
        with self.assertRaises(ValueError):
            machine.apply_resume(unk_sev, cfg, decision_note="ok", accept_review=True)

        # Incomplete details (missing details or fp mismatch)
        no_details = copy.deepcopy(valid_esc)
        no_details.last_review_blocking_details = []
        with self.assertRaises(ValueError):
            machine.apply_resume(no_details, cfg, decision_note="ok", accept_review=True)

        # Unrelated escalation code from REVIEWING (e.g. RUNTIME_ERROR, REVIEW_GATE_PR_NOT_OPEN)
        unrelated = copy.deepcopy(valid_esc)
        assert unrelated.escalation is not None
        unrelated.escalation.code = "RUNTIME_ERROR"
        with self.assertRaises(ValueError):
            machine.apply_resume(unrelated, cfg, decision_note="ok", accept_review=True)

        # Wrong paused_from_state (e.g. MERGING)
        wrong_stage = copy.deepcopy(valid_esc)
        assert wrong_stage.escalation is not None
        wrong_stage.escalation.paused_from_state = State.MERGING
        with self.assertRaises(ValueError):
            machine.apply_resume(wrong_stage, cfg, decision_note="ok", accept_review=True)

        # Non-blocking REVIEWING WAITING_HUMAN (ordinary needs_human without oscillation)
        rev_st = _reviewing_state("sha-2")
        rev_st.last_review_head_sha = "sha-2"
        rev_st.last_review_blocking_fps = ["fp-1"]
        rev_st.last_review_blocking_details = [_detail("fp-1", severity="P1")]
        ord_pause = machine.on_review_done(
            rev_st, None, cfg, needs_human_reason="Agent needs clarification"
        )
        with self.assertRaises(ValueError):
            machine.apply_resume(ord_pause, cfg, decision_note="ok", accept_review=True)

    def test_accept_review_allows_resolving_waiting_human_and_no_progress(self) -> None:
        cfg = _cfg(max_review_rounds=2)
        st = _reviewing_state("sha-1")
        resolving = machine.on_review_done(
            st, _outcome("sha-1", [_detail("fp-1", severity="P1")]), cfg
        )
        paused = machine.on_resolve_done(
            resolving,
            CSRResolveOutcome(status="needs_human", summary="Need human decision"),
            "tree-1",
            cfg,
        )
        self.assertEqual(paused.state, State.WAITING_HUMAN)
        accepted = machine.apply_resume(
            paused, cfg, decision_note="Accepted as known trade-off", accept_review=True
        )
        self.assertEqual(accepted.state, State.CI_WAITING)
        self.assertTrue(accepted.last_review_merge_allowed)
        self.assertEqual(accepted.last_review_head_sha, "sha-1")
        last_ev = accepted.history[-1]
        self.assertTrue(last_ev.get("accept_review"))
        self.assertEqual(last_ev.get("accept_review_reason"), "Accepted as known trade-off")
        self.assertEqual(last_ev.get("head_sha"), "sha-1")
        self.assertEqual(last_ev.get("waived_blocking_fps"), ["fp-1"])

        # RESOLVING NO_PROGRESS also eligible
        no_prog = machine.on_resolve_done(
            resolving,
            CSRResolveOutcome(status="no_actionable_changes", summary="All disputed"),
            "tree-1",
            cfg,
        )
        self.assertEqual(no_prog.state, State.ESCALATED)
        accepted_np = machine.apply_resume(
            no_prog, cfg, decision_note="Accept disputed P1", accept_review=True
        )
        self.assertEqual(accepted_np.state, State.CI_WAITING)
        self.assertTrue(accepted_np.last_review_merge_allowed)

    def test_accept_review_full_lifecycle_ci_merge_report_and_re_review_on_new_sha(self) -> None:
        cfg = _cfg(max_review_rounds=1)
        esc = self._paused_budget_exhausted(
            [
                _detail(
                    "fp-1",
                    fid="F-7",
                    file="src/x.py",
                    category="design",
                    severity="P1",
                    title="Minor coupling",
                )
            ],
            sha="sha-2",
        )
        accepted = machine.apply_resume(
            esc, cfg, decision_note="Acceptable coupling for this slice", accept_review=True
        )
        self.assertEqual(accepted.state, State.CI_WAITING)

        # CI failure cannot merge and routes to CI_FIXING -> REVERIFYING -> new SHA invalidates waiver
        ci_fail = machine.on_ci_result(
            accepted,
            ci_status=CIStatus(head_sha="sha-2", state="FAILURE", summary="unit test failed"),
            repo_cfg=cfg,
        )
        self.assertEqual(ci_fail.state, State.CI_FIXING)
        reverify = machine.on_ci_fix_done(ci_fail, tree_fp="tree-new", status="completed")
        re_review = machine.on_reverify_done(
            reverify, passed=True, repo_cfg=cfg, head_sha="sha-3", tree_sha="t3"
        )
        self.assertEqual(re_review.state, State.REVIEWING)
        self.assertFalse(re_review.last_review_merge_allowed)

        # Happy path: CI passes -> MERGING -> MERGED -> delivery report traces human acceptance
        merging = machine.on_ci_result(
            accepted,
            ci_status=CIStatus(head_sha="sha-2", state="SUCCESS", summary="all green"),
            repo_cfg=cfg,
        )
        self.assertEqual(merging.state, State.MERGING)
        merged = machine.on_merged(merging, merge_commit_sha="merge-sha-999")
        intake = IntakeSpec(
            run_id="run-1",
            created_at="2026-01-01T00:00:00Z",
            source=IntakeSource(),
            target_repo=TargetRepoRef(name="demo", root="/tmp/demo"),
            title="Test waiver delivery",
            summary="summary",
            design=DesignRef(spec_path="/tmp/design.md", frozen=True),
        )
        report = reporting.render_delivery_report(intake, merged, repo_cfg=cfg)
        self.assertIn("人工接受", report)
        self.assertIn("Acceptable coupling for this slice", report)
        self.assertIn("sha-2", report)
        self.assertIn("fp-1", report)

        clean = machine.on_merge_behind_rebased(
            merging, repo_cfg=cfg, head_sha="new", preserve_review=True
        )
        self.assertIsNone(clean.review_carryover_head_sha)
        done = machine.on_reverify_done(clean, passed=True, repo_cfg=cfg, head_sha="new")
        self.assertEqual(done.state, State.REVIEWING)
        self.assertFalse(done.last_review_merge_allowed)

        # Merge conflict re-review invalidates prior approval and does not add automatic review budget
        conflict_esc = machine.escalate(merging, "MERGE_CONFLICT", "conflict", [])
        resumed_rev = machine.apply_resume(conflict_esc, cfg, reverify=True)
        re_reviewed = machine.on_reverify_done(
            resumed_rev, passed=True, repo_cfg=cfg, head_sha="sha-rebased", tree_sha="tr"
        )
        self.assertEqual(re_reviewed.state, State.REVIEWING)
        self.assertFalse(re_reviewed.last_review_merge_allowed)
        self.assertEqual(re_reviewed.extra_budgets.review_rounds, 0)

    def test_cli_resume_accept_review_flag_and_decision_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / ".factory" / "runs" / "run-cli"
            store = RunStore(run_dir)
            store.ensure_layout()
            design_file = run_dir / "design.md"
            design_file.write_text("# Design\nBody\n", encoding="utf-8")
            dec_file = root / "decision.md"
            dec_file.write_text("Approved after manual verification\n", encoding="utf-8")
            empty_dec = root / "empty.md"
            empty_dec.write_text("   \n", encoding="utf-8")

            intake = IntakeSpec(
                run_id="run-cli",
                created_at="2026-01-01T00:00:00Z",
                source=IntakeSource(),
                target_repo=TargetRepoRef(name="demo", root=str(root)),
                title="CLI waiver test",
                summary="summary",
                design=DesignRef(spec_path=str(design_file), frozen=True),
            )
            cfg = _cfg(max_review_rounds=1)
            esc = self._paused_budget_exhausted([_detail("fp-cli", severity="P1")], sha="sha-cli")
            esc.run_id = "run-cli"
            store.save_intake(intake)
            store.save_state(esc)

            with (
                patch.object(cli, "_load_run_repo_config", return_value=cfg),
                patch.object(cli, "check_resume_checkout", return_value=None),
                patch.object(cli.caller_title, "sync_caller_title_transition", return_value=None),
            ):
                # Empty decision file rejected
                rc_empty = cli.main(
                    [
                        "resume",
                        "--run",
                        str(run_dir),
                        "--accept-review",
                        "--decision-file",
                        str(empty_dec),
                    ]
                )
                self.assertNotEqual(rc_empty, 0)

                # Valid decision file succeeds
                rc_ok = cli.main(
                    [
                        "resume",
                        "--run",
                        str(run_dir),
                        "--accept-review",
                        "--decision-file",
                        str(dec_file),
                    ]
                )
                self.assertEqual(rc_ok, 0)

            saved = store.load_state()
            self.assertEqual(saved.state, State.CI_WAITING)
            self.assertTrue(saved.last_review_merge_allowed)
            self.assertEqual(saved.last_review_head_sha, "sha-cli")
            self.assertTrue(saved.history[-1].get("accept_review"))
            self.assertEqual(saved.history[-1].get("waived_blocking_fps"), ["fp-cli"])

            pv = progress.build_progress(saved, cfg)
            self.assertTrue(any(label == "人工接受审查" for label, _ in pv.rows))

    def test_engine_merge_gate2_passes_after_accept_review_and_blocks_on_ci_failure(self) -> None:
        cfg = _cfg(max_review_rounds=1)
        esc = self._paused_budget_exhausted([_detail("fp-m", severity="P1")], sha="sha-merge")
        accepted = machine.apply_resume(esc, cfg, decision_note="Verified safe", accept_review=True)
        merging = machine.on_ci_result(
            accepted,
            ci_status=CIStatus(head_sha="sha-merge", state="SUCCESS", summary="green"),
            repo_cfg=cfg,
        )

        class _FakeSCM:
            def __init__(self, ci_state: str) -> None:
                self.ci_state = ci_state
                self.merged_called = False

            def get_pr_status(self, _wt: Path, pr_number: int) -> PRSnapshot:
                return PRSnapshot(
                    number=pr_number,
                    url="https://github.com/org/demo/pull/42",
                    state="OPEN",
                    head_sha="sha-merge",
                    base_branch="main",
                    is_draft=False,
                    mergeable="MERGEABLE",
                    merge_state_status="CLEAN",
                )

            def get_ci_status(self, _wt: Path, _pr: int, head_sha: str) -> CIStatus:
                return CIStatus(head_sha=head_sha, state=self.ci_state, summary=self.ci_state)

            def merge_pr(
                self, _wt: Path, _pr: int, _method: str, _delete: bool, *, expected_head_sha: str
            ) -> str:
                self.merged_called = True
                return f"merged-{expected_head_sha}"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = RunStore(root / "run")
            store.ensure_layout()
            intake = IntakeSpec(
                run_id="run-1",
                created_at="2026-01-01T00:00:00Z",
                source=IntakeSource(),
                target_repo=TargetRepoRef(name="demo", root=str(root)),
                title="Merge gate check",
                summary="s",
                design=DesignRef(spec_path=str(root / "d.md"), frozen=True),
            )
            merging.worktree_path = str(root)
            merging.last_verified_head_sha = "sha-merge"
            merging.last_verified_tree_sha = "tree-merge"

            def _run_merge(ci_state: str) -> tuple[RunState, _FakeSCM]:
                scm = _FakeSCM(ci_state)
                ctx = StageContext(
                    store=store,
                    repo_cfg=cfg,
                    intake=intake,
                    runner=object(),
                    scm=scm,
                    sleep_fn=lambda _d: None,
                    clock_fn=lambda: 0.0,
                    sync_skills_script=None,
                    dispatch_agent=lambda *_a, **_kw: None,
                    save_state=lambda _s: None,
                )
                with (
                    patch.object(engine_merge, "git_stdout", side_effect=[(0, ""), (1, "")]),
                    patch.object(
                        engine_merge.git_ops, "current_head_sha", return_value="sha-merge"
                    ),
                    patch.object(
                        engine_merge.git_ops, "current_head_tree", return_value="tree-merge"
                    ),
                    patch.object(
                        engine_merge, "_run_gates_and_redlines", return_value=(True, "", [], None)
                    ),
                    patch.object(
                        engine_merge,
                        "fetch_and_check_base_included",
                        return_value=(True, "base-sha", "origin/main"),
                    ),
                ):
                    res = engine_merge._execute_merging_under_lock(ctx, root, "main", merging)
                return res, scm

            # CI FAILURE -> blocked, never merged
            fail_res, fail_scm = _run_merge("FAILURE")
            self.assertEqual(fail_res.state, State.ESCALATED)
            assert fail_res.escalation is not None
            self.assertEqual(fail_res.escalation.code, "MERGE_GATE_CI_NOT_GREEN")
            self.assertFalse(fail_scm.merged_called)

            # CI SUCCESS -> Gate 2 passes and PR merges
            ok_res, ok_scm = _run_merge("SUCCESS")
            self.assertEqual(ok_res.state, State.MERGED)
            self.assertTrue(ok_scm.merged_called)


if __name__ == "__main__":
    unittest.main()
