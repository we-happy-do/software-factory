import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from factory import git_ops, machine, ui_store
from factory.engine import FactoryEngine
from factory.engine_helpers import StageContext
from factory.engine_stages import handle_reverifying, handle_verifying
from factory.models import PendingConflictReviewCompensation, PendingDispatch, UIEvidenceConfig
from factory.runner.paseo import PaseoRunner
from factory.states import ReverifyOrigin, State, VerifySubstep
from tests import ui_fixtures as fixture
from tests.test_audit_regressions import _init_repo, _make_repo_cfg
from tests.test_engine_e2e import StubRunner, _seed_frozen_run


class TestUIFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        wt = _init_repo(Path(tmp.name) / "repo")
        self.store, intake, self.state = _seed_frozen_run(wt)
        self.state.worktree_path = str(wt)
        self.state.branch = "main"
        self.state.ui_scope = fixture.scope()
        self.state.state = State.VERIFYING
        self.state.verify_substep = VerifySubstep.CAPTURE_AND_CHECK_UI
        self.state.last_verified_head_sha = self.state.head_sha = git_ops.current_head_sha(wt)
        self.state.last_verified_tree_sha = git_ops.current_head_tree(wt)
        self.stamp = wt / ".git/verify-pass-tree"
        self.stamp.write_text(self.state.last_verified_tree_sha)
        self.cfg = _make_repo_cfg(wt, commands={"ui_evidence": [sys.executable, fixture.__file__, "partial"]},
                                  ui_evidence=UIEvidenceConfig(protocol_version=1, supports_retake=True))
        self.runner = StubRunner(lambda spec, *_: fixture.visual_result(spec.prompt))
        engine = FactoryEngine(self.store, self.cfg, self.runner, None)
        self.ctx = StageContext(self.store, self.cfg, intake, self.runner, None, None, None, None,
                                lambda *a, **kw: engine._dispatch_stage_agent(intake, *a, **kw), self.store.save_state)
        self.root = self.store.run_dir
        self.base = f"ui/{self.state.head_sha}/1"

    def reverify(self, origin):
        self.state.state = State.REVERIFYING
        self.state.reverify_origin = origin
        self.state.pr_number = 1
        self.state.head_sha = "old"
        self.state.verify_substep = None

    def test_inflight_ui_verification_skips_recapture(self):
        self.runner.wait_hooks["stub-agent-1"] = lambda: sys.exit(1)
        with self.assertRaises(SystemExit):
            handle_verifying(self.ctx, self.state)
        state = self.store.load_state()
        ref = state.active_agent
        state.history.append({"from": "VERIFYING", "to": "ESCALATED"})
        seen = []

        def interrupt(current, stage, sub, number, **kw):
            seen.append((stage, sub, number))
            return machine.escalate(current, "PASEO_DISPATCH_UNCERTAIN", "test", [])

        ctx = replace(self.ctx, dispatch_agent=interrupt)
        with patch("factory.engine_ui_flow.capture", side_effect=AssertionError("duplicate capture")):
            paused = handle_verifying(ctx, state)
            self.assertEqual(paused.ui_checkpoint["phase"], "reviewing")
            self.assertEqual(paused.active_agent, ref)
            state = machine.apply_resume(paused, self.cfg)
            state.active_agent = None
            state.pending_dispatch = PendingDispatch(
                "token", ref.state, ref.substep, ref.round_num, "codex", ref.result_path,
            )
            paused = handle_verifying(ctx, state)
            self.assertEqual(paused.ui_checkpoint["phase"], "reviewing")
            state = machine.apply_resume(paused, self.cfg)
            state.pending_dispatch.result_path = "wrong.json"
            blocked = handle_verifying(ctx, state)
        self.assertEqual(seen, [(State.VERIFYING, VerifySubstep.CAPTURE_AND_CHECK_UI, 1)] * 2)
        self.assertEqual(blocked.escalation.code, "INVALID_STAGE_OUTPUT")
        self.assertEqual(blocked.pending_dispatch.token, "token")

    def test_visual_preflight_failure_keeps_live_agent(self):
        self.runner.wait_hooks["stub-agent-1"] = lambda: sys.exit(1)
        with self.assertRaises(SystemExit):
            handle_verifying(self.ctx, self.state)
        ctx = replace(self.ctx, runner=PaseoRunner(binary="/missing/paseo"))
        for failure in ("checkpoint", "config"):
            with self.subTest(failure=failure):
                state = self.store.load_state()
                if failure == "checkpoint":
                    state.ui_checkpoint["head_sha"] = "wrong"
                else:
                    self.cfg.ui_evidence = None
                paused = handle_verifying(ctx, state)
                self.assertEqual(paused.state, State.ESCALATED)
                self.assertIsNotNone(paused.active_agent)
                self.assertEqual(paused.active_agent, state.active_agent)
                with self.assertRaisesRegex(ValueError, "unfinished dispatch"):
                    machine.apply_resume(paused, self.cfg, reverify=True)
                self.assertEqual(len(self.runner.launches), 1)

    def test_reverify_resume_matches_inflight_ui_checkpoint(self):
        self.reverify(ReverifyOrigin.MERGING_REBASE)
        for phase, substep in (("scope_audit", VerifySubstep.AUDIT_AND_WIKI),
                               ("reviewing", VerifySubstep.CAPTURE_AND_CHECK_UI)):
            with self.subTest(phase=phase):
                self.state.ui_checkpoint = {"stage": "REVERIFYING", "phase": phase}
                self.state.pending_dispatch = PendingDispatch(
                    "token", State.REVERIFYING, substep, 1, "codex", "result.json",
                )
                paused = machine.escalate(self.state, "PASEO_DISPATCH_UNCERTAIN", "test", [])
                resumed = machine.apply_resume(paused, self.cfg)
                self.assertEqual(resumed.pending_dispatch, self.state.pending_dispatch)
                paused.ui_checkpoint["closed"] = True
                with self.assertRaisesRegex(ValueError, "unfinished dispatch"):
                    machine.apply_resume(paused, self.cfg)

    def test_retake_archives_after_last_checkpoint_only(self):
        from factory.stage_archive import decide_archives, reconcile_archives
        self.cfg.runner.archive_agent_on_done = True
        self.runner.wait_hooks["stub-agent-2"] = lambda: sys.exit(1)
        with self.assertRaises(SystemExit):
            handle_verifying(self.ctx, self.state)
        before = self.store.load_state()
        self.assertEqual(self.runner.archived, [])
        self.assertEqual(before.stage_archives[0].decision, "pending")
        out = handle_verifying(self.ctx, before)
        self.assertEqual(self.runner.archived, [])
        decide_archives(out, before.state, len(before.history))
        reconcile_archives(self.store, self.cfg, out, self.runner)
        self.assertEqual(self.runner.archived, [])
        self.store.save_state(out)
        reconcile_archives(self.store, self.cfg, out, self.runner)
        self.assertEqual(self.runner.archived, ["stub-agent-1", "stub-agent-2"])

    def test_frozen_off_cannot_be_overridden_by_runner(self):
        self.cfg.runner.archive_agent_on_done = True
        self.state.archive_agent_on_done = False
        out = handle_verifying(self.ctx, self.state)
        self.assertEqual(out.stage_archives, [])

    def test_resume_retake(self):
        self.runner.wait_hooks["stub-agent-2"] = lambda: sys.exit(1)
        with self.assertRaises(SystemExit):
            handle_verifying(self.ctx, self.state)
        before = self.store.load_state()
        out = handle_verifying(self.ctx, before)
        self.assertEqual(out.verify_substep, VerifySubstep.GATES)
        self.assertEqual(len(self.runner.launches), 2)
        self.assertEqual(out.budgets, before.budgets)
        req = ui_store.read_json(self.root, self.base + "/a1/request.json")
        self.assertEqual(req["gaps"], [dict(scene_id="closed", viewport_id="c", reason="未返回计划图片")])
        approved = ui_store.read_json(self.root, self.base + "/approved.json")
        self.assertEqual([i["attempt"] for i in approved["files"]], [0]*5 + [1])

    def test_no_retake(self):
        self.cfg.ui_evidence.supports_retake = False
        out = handle_verifying(self.ctx, self.state)
        self.assertEqual(out.budgets, self.state.budgets)
        self.assertEqual(out.escalation.code, "UI_EVIDENCE_INCOMPLETE")
        self.assertIn("closed", out.escalation.reason)

    def test_wrong_twice(self):
        self.cfg.commands["ui_evidence"][-1] = "wrong"
        self.runner.handler = lambda spec, *_: fixture.visual_result(spec.prompt, "gap")
        out = handle_verifying(self.ctx, self.state)
        self.assertEqual(out.escalation.code, "UI_EVIDENCE_INCOMPLETE")
        self.assertEqual(len(self.runner.launches), 2)
        retry = handle_verifying(self.ctx, machine.apply_resume(out, self.cfg))
        self.assertEqual(retry.escalation.code, "UI_EVIDENCE_INCOMPLETE")
        self.assertEqual(len(self.runner.launches), 2)

    def test_old_protocol(self):
        self.cfg.ui_evidence.protocol_version = None
        out = handle_verifying(self.ctx, self.state)
        self.assertEqual(out.escalation.code, "UI_CAPABILITY_MISSING")
        self.assertFalse((self.root / "ui").exists())

    def test_stamp_removed_on_resume(self):
        self.runner.wait_hooks["stub-agent-1"] = lambda: sys.exit(1)
        with self.assertRaises(SystemExit):
            handle_verifying(self.ctx, self.state)
        self.stamp.unlink()
        out = handle_verifying(self.ctx, self.store.load_state())
        self.assertEqual(out.escalation.code, "INVALID_STAGE_OUTPUT")
        self.assertEqual(len(self.runner.launches), 1)

    def test_defects(self):
        self.cfg.commands["ui_evidence"][-1] = "ok"
        self.runner.handler = lambda spec, *_: fixture.visual_result(spec.prompt, "defect")
        self.assertEqual(handle_verifying(self.ctx, self.state).state, State.IMPLEMENTING)
        for origin, target in [(ReverifyOrigin.RESOLVING, State.LOCAL_FIXING),
                               (ReverifyOrigin.CI_FIXING, State.CI_FIXING),
                               (ReverifyOrigin.MERGING_REBASE, State.ESCALATED)]:
            with self.subTest(origin=origin), patch("factory.engine_stages.commit_and_verify",
                                                 return_value=(True, "title", "", [], None)):
                self.reverify(origin)
                out = handle_reverifying(self.ctx, self.state)
                self.assertEqual(out.state, target)
                if target == State.ESCALATED:
                    self.assertEqual(out.escalation.code, "POST_REBASE_VERIFY_FAILED")
                self.state = out

    def test_rebase_human(self):
        self.reverify(ReverifyOrigin.MERGING_REBASE)
        self.state.pending_conflict_review_compensation = PendingConflictReviewCompensation(1, "old")
        self.runner.handler = lambda *_: dict(status="needs_human", needs_human_reason="layout?")
        with patch("factory.engine_stages.commit_and_verify", return_value=(True, "title", "", [], None)) as verify:
            out = handle_reverifying(self.ctx, self.state)
            self.assertEqual(out.state, State.WAITING_HUMAN)
            self.assertEqual(out.head_sha, "old")
            prompt = self.runner.launches[0][1].prompt
            self.assertIn(f"**HEAD SHA**: `{self.state.last_verified_head_sha}`", prompt)
            self.assertNotIn("**HEAD SHA**: `old`", prompt)
            retry = machine.apply_resume(out, self.cfg, decision_note="panel ok")
            paused = handle_reverifying(self.ctx, retry)
            self.assertEqual(paused.state, State.WAITING_HUMAN)
            self.assertIsNone(paused.pending_human_decision)
            self.assertEqual(paused.pending_conflict_review_compensation, PendingConflictReviewCompensation(1, "old"))
            self.assertIn("panel ok", self.runner.launches[1][1].prompt)
            self.assertEqual(verify.call_count, 1)

    def test_visible_context_only_and_history(self):
        out = handle_verifying(self.ctx, self.state)
        self.assertEqual(out.verify_substep, VerifySubstep.GATES)
        review = ui_store.read_json(self.root, self.base + "/a1/review-input.json")
        req = ui_store.read_json(self.root, self.base + "/a1/request.json")
        self.assertNotIn(self.ctx.intake.design.spec_path, str(req))
        self.assertEqual(req["design_context"][0], {"source": "ac:1", "expected": "open"})
        self.assertEqual(review["spec_path"], self.ctx.intake.design.spec_path)
        self.assertEqual(len(review["prior_approved"]), 5)

    def test_recover_command_success_no_replay(self):
        with patch("factory.engine_ui.register", side_effect=SystemExit), self.assertRaises(SystemExit):
            handle_verifying(self.ctx, self.state)
        persisted = self.store.load_state()
        self.assertEqual(persisted.ui_checkpoint["phase"], "captured")
        out = handle_verifying(self.ctx, persisted)
        self.assertEqual(out.verify_substep, VerifySubstep.GATES)

    def test_in_flight_never_replayed(self):
        with patch("factory.engine_ui.run_cmd", side_effect=SystemExit), self.assertRaises(SystemExit):
            handle_verifying(self.ctx, self.state)
        out = handle_verifying(self.ctx, self.store.load_state())
        self.assertEqual(out.escalation.code, "INVALID_STAGE_OUTPUT")
        self.assertIn("禁止重放", out.escalation.reason)
        self.assertFalse((self.root / self.base / "a0/out/called").exists())
        restart = machine.apply_resume(out, self.cfg, reverify=True)
        self.assertEqual(restart.verify_substep, VerifySubstep.COMMIT_AND_VERIFY)
        with patch("factory.engine_stages.commit_and_verify", return_value=(True, "title", "", [], None)):
            nxt = handle_verifying(self.ctx, restart)
        self.assertEqual(nxt.ui_checkpoint["cycle"], 2)
        self.assertEqual(handle_verifying(self.ctx, nxt).verify_substep, VerifySubstep.GATES)

    def test_empty_first_batch(self):
        self.cfg.commands["ui_evidence"][-1] = "empty"
        out = handle_verifying(self.ctx, self.state)
        self.assertEqual(out.verify_substep, VerifySubstep.GATES)
        self.assertEqual(len(self.runner.launches), 1)

    def test_retake_cannot_redefine_viewports_or_overwrite_passes(self):
        for mode in ("shrink", "overwrite"):
            with self.subTest(mode=mode):
                self.cfg.commands["ui_evidence"][-1] = mode
                self.runner.handler = lambda spec, *_: fixture.visual_result(spec.prompt, "gap")
                out = handle_verifying(self.ctx, self.state)
                self.assertEqual(out.escalation.code, "INVALID_STAGE_OUTPUT")
                self.state = machine.apply_resume(out, self.cfg, reverify=True)
                with patch("factory.engine_stages.commit_and_verify", return_value=(True, "title", "", [], None)):
                    self.state = handle_verifying(self.ctx, self.state)

    def test_same_head_additions_correct_non_visual(self):
        self.ctx.intake.acceptance_criteria.append("disabled")
        self.state.ui_scope["non_visual"].append(dict(source="ac:2", reason="backend"))
        self.cfg.commands["ui_evidence"][-1] = "expand"

        def review(spec, *_):
            result = fixture.visual_result(spec.prompt)
            if len(self.runner.launches) == 1:
                result.update(status="failed", additions=[
                    dict(id="disabled", source="ac:2", expected="grey", exclusive_group="mode")])
            return result

        self.runner.handler = review
        out = handle_verifying(self.ctx, self.state)
        self.assertEqual(out.verify_substep, VerifySubstep.GATES)
        self.assertEqual(out.ui_scope["non_visual"], [])
        self.assertEqual(out.ui_scope["items"][-1]["id"], "disabled")

    def test_reject_manifest_swap_after_recorded_command(self):
        with patch("factory.engine_ui.register", side_effect=SystemExit), self.assertRaises(SystemExit):
            handle_verifying(self.ctx, self.state)
        path = self.base + "/a0/out/capture.json"
        data = ui_store.read_json(self.root, path)
        data["files"][0]["source"] = "substitute"
        ui_store.write_json(self.root, path, data)
        out = handle_verifying(self.ctx, self.store.load_state())
        self.assertEqual(out.state, State.ESCALATED)
        self.assertFalse(self.runner.launches)

    def test_invalid_result_retry_new_round(self):
        self.runner.handler = lambda *_: dict(status="passed")
        paused = handle_verifying(self.ctx, self.state)
        self.assertEqual(paused.escalation.code, "INVALID_STAGE_OUTPUT")
        self.runner.handler = lambda spec, *_: fixture.visual_result(spec.prompt)
        out = handle_verifying(self.ctx, machine.apply_resume(paused, self.cfg))
        self.assertEqual(out.verify_substep, VerifySubstep.GATES)
        self.assertEqual([s.labels["factory_round"] for _, s in self.runner.launches], ["1", "2", "3"])

    def test_retake_requires_same_command_on_recovery(self):
        def crash(st):
            self.store.save_state(st)
            if st.ui_checkpoint["attempt"] and st.ui_checkpoint["phase"] == "verified":
                raise SystemExit

        self.ctx.save_state = crash
        with self.assertRaises(SystemExit):
            handle_verifying(self.ctx, self.state)
        self.cfg.commands["ui_evidence"][-1] = "wrong"
        self.ctx.save_state = self.store.save_state
        out = handle_verifying(self.ctx, self.store.load_state())
        self.assertEqual(out.state, State.ESCALATED)
        self.assertFalse((self.root / self.base / "a1").exists())

    def test_resume_without_ui_rejects_changed_identity_before_gates(self):
        self.reverify(ReverifyOrigin.RESOLVING)
        self.ctx.intake.ui_touched = False
        with patch("factory.engine_stages.commit_and_verify", return_value=(True, "title", "", [], None)), \
                patch("factory.engine_stages._run_gates_and_redlines", side_effect=SystemExit), \
                self.assertRaises(SystemExit):
            handle_reverifying(self.ctx, self.state)
        for field in ("head_sha", "tree_sha", "origin"):
            with self.subTest(field=field):
                persisted = self.store.load_state()
                self.assertFalse(persisted.ui_checkpoint["required"])
                persisted.ui_checkpoint[field] = "stale"
                with patch("factory.engine_stages._run_gates_and_redlines", return_value=(True, "", [], None)) as gates, \
                        patch("factory.engine_stages.git_ops.push_branch") as push:
                    out = handle_reverifying(self.ctx, persisted)
                self.assertEqual(out.state, State.ESCALATED)
                self.assertEqual(out.escalation.code, "INVALID_STAGE_OUTPUT")
                gates.assert_not_called()
                push.assert_not_called()

    def _add_disabled(self, verdict):
        def review(spec, *_):
            result = fixture.visual_result(spec.prompt, verdict)
            if result["items"][-1]["covered"] or verdict == "defect":
                result.update(status="failed", additions=[
                    dict(id="disabled", source="ac:2", expected="grey", exclusive_group="mode")])
            return result

        self.ctx.intake.acceptance_criteria.append("disabled")
        self.state.ui_scope["non_visual"].append(dict(source="ac:2", reason="backend"))
        self.runner.handler = review
        return handle_verifying(self.ctx, self.state)

    def _assert_gap_survives_reverify(self):
        paused = self._add_disabled("pass")
        self.assertEqual(paused.escalation.code, "UI_EVIDENCE_INCOMPLETE")
        self.assertEqual(paused.ui_scope["non_visual"], [])
        self.assertEqual(paused.ui_scope["items"][-1]["id"], "disabled")
        self.assertEqual(self.store.load_state().ui_scope, paused.ui_scope)
        resumed = handle_verifying(self.ctx, machine.apply_resume(paused, self.cfg))
        self.assertEqual(resumed.escalation.code, "UI_EVIDENCE_INCOMPLETE")
        self.assertEqual(resumed.ui_scope, paused.ui_scope)
        retry = machine.apply_resume(paused, self.cfg, reverify=True)
        with patch("factory.engine_stages.commit_and_verify", return_value=(True, "title", "", [], None)):
            new_cycle = handle_verifying(self.ctx, retry)
        out = handle_verifying(self.ctx, new_cycle)
        self.assertEqual(out.state, State.ESCALATED)
        self.assertIn("disabled", out.escalation.reason)
        self.assertEqual(out.ui_checkpoint["cycle"], 2)

    def test_no_retake_keeps_additions(self):
        self.cfg.commands["ui_evidence"][-1] = "ok"
        self.cfg.ui_evidence.supports_retake = False
        self._assert_gap_survives_reverify()

    def test_exhausted_retake_keeps_additions(self):
        self._assert_gap_survives_reverify()

    def test_defect_keeps_additions(self):
        self.cfg.commands["ui_evidence"][-1] = "ok"
        out = self._add_disabled("defect")
        self.assertEqual(out.state, State.IMPLEMENTING)
        self.assertEqual(out.ui_scope["non_visual"], [])
        self.assertEqual(out.ui_scope["items"][-1]["id"], "disabled")

    def test_resume_missing_scope_reconnects_audit(self):
        self.state.ui_scope = None
        paused = handle_verifying(self.ctx, self.state)
        self.assertEqual(paused.escalation.code, "INVALID_STAGE_OUTPUT")
        self.assertFalse(self.runner.launches)
        self.runner.handler = lambda spec, *_: (dict(status="passed", ui_scope=fixture.scope())
                                               if spec.labels["factory_stage"] == "verifying_audit"
                                               else fixture.visual_result(spec.prompt))
        self.runner.wait_hooks["stub-agent-1"] = lambda: sys.exit(1)
        with self.assertRaises(SystemExit):
            handle_verifying(self.ctx, machine.apply_resume(paused, self.cfg, decision_note="include panel"))
        out = handle_verifying(self.ctx, self.store.load_state())
        self.assertEqual(out.verify_substep, VerifySubstep.GATES)
        self.assertEqual(self.runner.launch_count_for_stage("verifying_audit"), 1)
        prompt = self.runner.launches[0][1].prompt
        self.assertIn("include panel", prompt)
        self.assertIn("只读", prompt)
        self.assertIn(f"{self.state.head_sha}..{self.state.head_sha}", prompt)
        self.assertEqual(out.budgets, self.state.budgets)

    def test_reverify_invalid_scope_can_reaudit_after_full_verify(self):
        self.reverify(ReverifyOrigin.MERGING_REBASE)
        self.state.ui_scope = {}
        self.state.pending_conflict_review_compensation = PendingConflictReviewCompensation(1, "old")
        self.runner.handler = lambda spec, *_: (dict(status="passed", ui_scope=fixture.scope())
                                               if spec.labels["factory_stage"] == "verifying_audit"
                                               else dict(status="needs_human", needs_human_reason="layout?"))
        with patch("factory.engine_stages.commit_and_verify", return_value=(True, "title", "", [], None)) as verify:
            paused = handle_reverifying(self.ctx, self.state)
            self.assertIn("resume", paused.escalation.reason)
            out = handle_reverifying(self.ctx, machine.apply_resume(paused, self.cfg, reverify=True))
        self.assertEqual(verify.call_count, 2)
        self.assertEqual(out.state, State.WAITING_HUMAN)
        self.assertEqual(out.head_sha, "old")
        self.assertEqual(out.reverify_origin, ReverifyOrigin.MERGING_REBASE)
        self.assertEqual(out.pending_conflict_review_compensation, self.state.pending_conflict_review_compensation)

    def test_scope_repair_detects_worktree_changes(self):
        self.state.ui_scope = None
        paused = handle_verifying(self.ctx, self.state)

        def modify(spec, *_):
            (Path(spec.cwd) / "unexpected").write_text("change")
            return dict(status="passed", ui_scope=fixture.scope())

        self.runner.handler = modify
        out = handle_verifying(self.ctx, machine.apply_resume(paused, self.cfg))
        self.assertEqual(len(self.runner.launches), 1)
        self.assertEqual(out.state, State.ESCALATED)
        self.assertFalse((self.root / self.base / "a0").exists())

    def test_invalid_oversize_candidate_does_not_block_repair(self):
        self.state.ui_scope = {"bad": "x" * 15000}
        self.state.ui_scope_baseline = fixture.scope()
        self.runner.handler = lambda *_: dict(status="needs_human", needs_human_reason="scope?")
        paused = handle_verifying(self.ctx, self.state)
        out = handle_verifying(self.ctx, machine.apply_resume(paused, self.cfg))
        self.assertEqual(out.state, State.WAITING_HUMAN)
        ref = self.store.prompts_dir / "verifying_audit-scope-r1-input.json"
        self.assertIn(str(ref), self.runner.launches[0][1].prompt)
        self.assertEqual(self.store.read_json_strict(ref)["ui_scope_baseline"], fixture.scope())

    def test_invalid_repair_preserves_decision_for_retry(self):
        self.state.ui_scope = None
        paused = handle_verifying(self.ctx, self.state)
        self.runner.handler = lambda *_: dict(status="passed", ui_scope={})
        invalid = handle_verifying(self.ctx, machine.apply_resume(paused, self.cfg, decision_note="include panel"))
        self.assertEqual(invalid.pending_human_decision, "include panel")
        self.runner.handler = lambda *_: dict(status="needs_human", needs_human_reason="scope?")
        out = handle_verifying(self.ctx, machine.apply_resume(invalid, self.cfg))
        self.assertIn("include panel", self.runner.launches[-1][1].prompt)
        self.assertIsNone(out.pending_human_decision)

    def test_return_to_development_clears_repair(self):
        self.state.ui_checkpoint = dict(phase="scope_audit", cycle=2, published=True)
        dev = machine.on_verifying_step_done(self.state, substep=self.state.verify_substep,
                                             passed=False, repo_cfg=self.cfg, tree_fp="failed")
        self.assertNotEqual(dev.ui_checkpoint.get("phase"), "scope_audit")
        self.assertEqual(dev.ui_checkpoint["cycle"], 2)
        self.assertTrue(dev.ui_checkpoint["published"])

    def test_normal_audit_ignores_closed_repair(self):
        self.state.ui_checkpoint = dict(phase="scope_audit", closed=True)
        self.state.verify_substep = VerifySubstep.AUDIT_AND_WIKI
        self.runner.handler = lambda *_: dict(status="passed", ui_scope=fixture.scope())
        out = handle_verifying(self.ctx, self.state)
        self.assertEqual(out.verify_substep, VerifySubstep.COMMIT_AND_VERIFY)
        self.assertIn("verifying_audit-r1.json", self.runner.launches[0][1].prompt)

    def test_large_scope_is_readable_in_both_audits(self):
        self.state.ui_scope_baseline = fixture.scope()
        self.state.ui_scope_baseline["items"][0]["expected"] = "完整" * 15000
        self.state.verify_substep = VerifySubstep.AUDIT_AND_WIKI
        self.runner.handler = lambda *_: dict(status="needs_human", needs_human_reason="scope?")
        handle_verifying(self.ctx, replace(self.state))
        self.state.verify_substep = VerifySubstep.CAPTURE_AND_CHECK_UI
        self.state.ui_scope = None
        paused = handle_verifying(self.ctx, self.state)
        handle_verifying(self.ctx, machine.apply_resume(paused, self.cfg))
        self.assertEqual(len(self.runner.launches), 2)
        for _, spec in self.runner.launches:
            refs = [p for p in self.store.prompts_dir.glob("*.json") if str(p) in spec.prompt]
            self.assertEqual(len(refs), 1)
            data = self.store.read_json_strict(refs[0])
            self.assertEqual(data["ui_scope_baseline"], self.state.ui_scope_baseline)
            self.assertLessEqual(len(spec.prompt.encode()), self.cfg.budgets.brief_max_bytes)

    def test_long_summary_keeps_criteria_and_decision_in_both_audits(self):
        self.ctx.intake.summary = "长" * 50000
        self.ctx.intake.acceptance_criteria = ["原文" * 20000, "末条"]
        self.state.ui_scope = None
        self.state.pending_human_decision = "保留" * 500
        self.runner.handler = lambda *_: dict(status="needs_human", needs_human_reason="scope?")
        self.state.verify_substep = VerifySubstep.AUDIT_AND_WIKI
        handle_verifying(self.ctx, replace(self.state))
        self.state.verify_substep = VerifySubstep.CAPTURE_AND_CHECK_UI
        paused = handle_verifying(self.ctx, self.state)
        handle_verifying(self.ctx, machine.apply_resume(paused, self.cfg, decision_note="保留" * 500))
        self.assertEqual(len(self.runner.launches), 2)
        for _, spec in self.runner.launches:
            self.assertIn("保留" * 500, spec.prompt)
            self.assertLessEqual(len(spec.prompt.encode()), self.cfg.budgets.brief_max_bytes)
            refs = [p for p in self.store.prompts_dir.glob("*.json") if str(p) in spec.prompt]
            self.assertEqual(len(refs), 1)
            self.assertEqual(self.store.read_json_strict(refs[0])["acceptance_criteria"],
                             self.ctx.intake.acceptance_criteria)

    def test_initial_audit_rejects_duplicate_items(self):
        import json

        def duplicate(spec, path, agent):
            scope = json.dumps(fixture.scope())
            path.write_text('{"status":"passed","ui_scope":{"items":[],' + scope[1:] + '}')

        self.state.verify_substep = VerifySubstep.AUDIT_AND_WIKI
        self.runner.handler = duplicate
        out = handle_verifying(self.ctx, self.state)
        self.assertEqual(out.state, State.ESCALATED)
        self.assertIn("重复", out.escalation.reason)

    def test_resume_before_capture_rechecks_scope_base(self):
        from factory.engine_ui_flow import begin_cycle
        begin_cycle(self.ctx, self.state, "title", required=True)
        self.state.ui_checkpoint["scope_base"] = "previous"
        self.store.save_state(self.state)
        paused = handle_verifying(self.ctx, self.store.load_state())
        self.assertEqual(paused.ui_checkpoint["phase"], "scope_audit")
        self.assertFalse((self.root / self.base / "a0").exists())
        self.runner.handler = lambda *_: dict(status="needs_human", needs_human_reason="scope?")
        handle_verifying(self.ctx, machine.apply_resume(paused, self.cfg))
        self.assertEqual(self.runner.launch_count_for_stage("verifying_audit"), 1)
