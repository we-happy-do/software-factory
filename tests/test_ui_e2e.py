"""Lightweight UI evidence & visual review E2E tests (offline)."""

from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory.context_pack import render_stage_brief
from factory.engine import FactoryEngine
from factory.engine_helpers import StageContext
from factory.engine_ui import begin_cycle, check_ui
from factory.git_ops import current_head_sha
from factory.machine import apply_resume
from factory.models import RunState, UIEvidenceConfig
from factory.states import State, VerifySubstep
from tests import ui_fixtures
from tests.test_engine_e2e import (
    StubRunner,
    StubSCM,
    _create_temp_git_env,
    _make_repo_cfg,
    _seed_frozen_run,
    _write_csr_artifacts,
)


def _extract_ui_dir(prompt: str) -> Path:
    match = re.search(r"UI 截图目录：`([^`]+)`", prompt)
    if not match:
        raise AssertionError(f"Missing UI screenshot directory in prompt:\n{prompt}")
    return Path(match.group(1))


class TestLightweightUIE2E(unittest.TestCase):
    def _setup_env(self, *, with_command: bool = True, embed: bool = True):
        tmp = tempfile.TemporaryDirectory(prefix="sf-ui-lite-")
        self.addCleanup(tmp.cleanup)
        queue_patch = mock.patch.dict(os.environ, {"FACTORY_QUEUE_DIR": str(Path(tmp.name) / "queue")})
        queue_patch.start()
        self.addCleanup(queue_patch.stop)
        origin_bare, target_repo, csr_home = _create_temp_git_env(Path(tmp.name))
        store, _, _ = _seed_frozen_run(target_repo, run_id="20261231-ui-lite", ui_touched=True)
        cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
        cfg.ui_evidence = UIEvidenceConfig(
            path_globs=["ui/**"],
            embed_in_pr_body=embed,
            upload_strategy="gist_git",
        )
        if with_command:
            cfg.commands["ui_evidence"] = [sys.executable, ui_fixtures.__file__, "ok"]
        return origin_bare, target_repo, store, cfg

    def test_ui_task_skips_audit_runs_command_visual_and_embeds_gist_in_pr(self) -> None:
        origin_bare, _, store, cfg = self._setup_env(with_command=True, embed=True)
        stages: list[str] = []

        def handler(spec, _res_path, _agent_id):
            stage = spec.labels["factory_stage"]
            stages.append(stage)
            wt = Path(spec.cwd)
            if stage == "implementing":
                (wt / "ui").mkdir(exist_ok=True)
                (wt / "ui" / "panel.tsx").write_text("export const Panel = () => 'ok';\n", encoding="utf-8")
                return {"status": "completed", "modified_working_tree": True, "summary": "impl ui"}
            if stage == "verifying_visual":
                ui_dir = _extract_ui_dir(spec.prompt)
                pngs = sorted(ui_dir.glob("*.png"))
                self.assertGreaterEqual(len(pngs), 1)
                return {"status": "passed", "defects": [], "needs_human_reason": None, "summary": "looks good"}
            if stage == "reviewing":
                csr_dir = store.run_dir / "csr-r1"
                _, final_p = _write_csr_artifacts(csr_dir, head_sha=current_head_sha(wt), merge_allowed=True)
                return {
                    "status": "completed",
                    "csr_run_dir": str(csr_dir),
                    "final_json_path": str(final_p),
                    "publish_json_path": None,
                    "summary": "approved",
                }
            raise AssertionError(f"Unexpected stage: {stage}")

        scm = StubSCM(origin_bare)
        engine = FactoryEngine(store, cfg, runner=StubRunner(handler), scm=scm, sleep_fn=lambda _: None)
        final = engine.run_until_pause()

        self.assertEqual(final.state, State.MERGED)
        self.assertEqual(stages, ["implementing", "verifying_visual", "reviewing"])
        self.assertIsNotNone(final.ui_evidence_gist_id)
        pr = scm.prs[final.pr_number]
        self.assertIn("<!-- factory-ui:start -->", pr.body)
        self.assertIn("gist.githubusercontent.com", pr.body)

    def test_agent_captures_on_demand_without_ui_command(self) -> None:
        origin_bare, _, store, cfg = self._setup_env(with_command=False, embed=True)
        stages: list[str] = []

        def handler(spec, _res_path, _agent_id):
            stage = spec.labels["factory_stage"]
            stages.append(stage)
            wt = Path(spec.cwd)
            if stage == "implementing":
                (wt / "ui").mkdir(exist_ok=True)
                (wt / "ui" / "view.tsx").write_text("export const View = () => 'hi';\n", encoding="utf-8")
                return {"status": "completed", "modified_working_tree": True, "summary": "impl"}
            if stage == "verifying_visual":
                ui_dir = _extract_ui_dir(spec.prompt)
                ui_dir.mkdir(parents=True, exist_ok=True)
                (ui_dir / "agent-shot.png").write_bytes(ui_fixtures.png(7))
                return {"status": "passed", "defects": [], "needs_human_reason": None, "summary": "agent shot ok"}
            if stage == "reviewing":
                csr_dir = store.run_dir / "csr-r1"
                _, final_p = _write_csr_artifacts(csr_dir, head_sha=current_head_sha(wt), merge_allowed=True)
                return {
                    "status": "completed",
                    "csr_run_dir": str(csr_dir),
                    "final_json_path": str(final_p),
                    "publish_json_path": None,
                    "summary": "approved",
                }
            raise AssertionError(f"Unexpected stage: {stage}")

        scm = StubSCM(origin_bare)
        engine = FactoryEngine(store, cfg, runner=StubRunner(handler), scm=scm, sleep_fn=lambda _: None)
        final = engine.run_until_pause()

        self.assertEqual(final.state, State.MERGED)
        self.assertEqual(stages, ["implementing", "verifying_visual", "reviewing"])
        self.assertIn("agent-shot.png", scm.prs[final.pr_number].body)

    def test_visual_failed_reworks_via_dev_fix_rounds_and_needs_human_pauses(self) -> None:
        origin_bare, _, store, cfg = self._setup_env(with_command=False, embed=False)
        visual_calls = 0
        impl_calls = 0

        def handler(spec, _res_path, _agent_id):
            nonlocal visual_calls, impl_calls
            stage = spec.labels["factory_stage"]
            wt = Path(spec.cwd)
            if stage == "implementing":
                impl_calls += 1
                (wt / "ui").mkdir(exist_ok=True)
                (wt / "ui" / "card.tsx").write_text(f"export const V = {impl_calls};\n", encoding="utf-8")
                return {"status": "completed", "modified_working_tree": True, "summary": f"impl {impl_calls}"}
            if stage == "verifying_visual":
                visual_calls += 1
                ui_dir = _extract_ui_dir(spec.prompt)
                ui_dir.mkdir(parents=True, exist_ok=True)
                (ui_dir / f"shot-{visual_calls}.png").write_bytes(ui_fixtures.png(visual_calls))
                if visual_calls == 1:
                    return {"status": "failed", "defects": ["button overlaps label"], "needs_human_reason": None, "summary": "defect"}
                if visual_calls == 2:
                    return {"status": "needs_human", "defects": [], "needs_human_reason": "confirm copy tone", "summary": "ask human"}
                return {"status": "passed", "defects": [], "needs_human_reason": None, "summary": "fixed and approved"}
            if stage == "reviewing":
                csr_dir = store.run_dir / "csr-r1"
                _, final_p = _write_csr_artifacts(csr_dir, head_sha=current_head_sha(wt), merge_allowed=True)
                return {
                    "status": "completed",
                    "csr_run_dir": str(csr_dir),
                    "final_json_path": str(final_p),
                    "publish_json_path": None,
                    "summary": "approved",
                }
            raise AssertionError(f"Unexpected stage: {stage}")

        engine = FactoryEngine(store, cfg, runner=StubRunner(handler), scm=StubSCM(origin_bare), sleep_fn=lambda _: None)
        paused = engine.run_until_pause()
        self.assertEqual(paused.state, State.WAITING_HUMAN)
        self.assertEqual(paused.budgets.dev_fix_rounds, 1)
        self.assertEqual(impl_calls, 2)
        self.assertEqual(visual_calls, 2)

        resumed = apply_resume(paused, cfg, decision_note="copy tone approved")
        store.save_state(resumed)
        final = engine.run_until_pause()
        self.assertEqual(final.state, State.MERGED)
        self.assertEqual(visual_calls, 3)

    def test_kernel_rejects_passed_without_nonempty_png_or_dirty_worktree(self) -> None:
        origin_bare, _, store, cfg = self._setup_env(with_command=False, embed=False)
        cfg.budgets.max_dev_fix_rounds = 0

        def handler(spec, _res_path, _agent_id):
            stage = spec.labels["factory_stage"]
            wt = Path(spec.cwd)
            if stage == "implementing":
                (wt / "ui").mkdir(exist_ok=True)
                (wt / "ui" / "empty.tsx").write_text("export const E = 1;\n", encoding="utf-8")
                return {"status": "completed", "modified_working_tree": True, "summary": "impl"}
            if stage == "verifying_visual":
                # Claim passed without writing any PNG -> kernel must reject
                return {"status": "passed", "defects": [], "needs_human_reason": None, "summary": "no png"}
            raise AssertionError(f"Unexpected stage: {stage}")

        engine = FactoryEngine(store, cfg, runner=StubRunner(handler), scm=StubSCM(origin_bare), sleep_fn=lambda _: None)
        out = engine.run_until_pause()
        self.assertEqual(out.state, State.ESCALATED)
        self.assertIn("PNG", out.escalation.reason)

    def test_legacy_state_json_with_ui_scope_deserializes_cleanly(self) -> None:
        raw = {
            "run_id": "legacy-1",
            "repo_name": "demo",
            "state": "IMPLEMENTING",
            "ui_scope": {"items": [{"id": "a", "source": "ac:1", "expected": "x", "exclusive_group": None}], "non_visual": []},
            "ui_scope_baseline": {"items": [], "non_visual": []},
        }
        restored = RunState.from_dict(raw)
        self.assertEqual(restored.run_id, "legacy-1")
        self.assertIsNotNone(restored.ui_scope)

    def test_visual_brief_raises_when_fixed_section_exceeds_budget(self) -> None:
        _, _, store, cfg = self._setup_env(with_command=False, embed=False)
        intake = store.load_intake()
        state = store.load_state()
        cfg.budgets.brief_max_bytes = 200
        with self.assertRaises(ValueError):
            render_stage_brief(
                stage=State.VERIFYING,
                substep=VerifySubstep.CAPTURE_AND_CHECK_UI,
                intake=intake,
                state=state,
                repo_cfg=cfg,
                result_path=str(store.results_dir / "verifying_visual-r1.json"),
                ui_review_ref=str(store.run_dir / "ui" / "abc" / "1"),
            )

    def test_approved_ui_recovery_rechecks_when_images_changed_or_missing(self) -> None:
        origin_bare, target_repo, store, cfg = self._setup_env(with_command=False, embed=True)
        intake = store.load_intake()
        state = store.load_state()
        state.state = State.VERIFYING
        state.worktree_path = str(target_repo)
        dispatched: list[int] = []

        def fake_dispatch(st, _stage, _substep, seq, **_kw):
            dispatched.append(seq)
            res = store.results_dir / f"verifying_visual-r{seq}.json"
            return (
                type("Res", (), {"status": "passed", "defects": [], "needs_human_reason": None, "summary": "ok"})(),
                res,
            )

        ctx = StageContext(
            store=store, repo_cfg=cfg, intake=intake, runner=StubRunner(lambda *_: {}),
            scm=StubSCM(origin_bare), sleep_fn=lambda _: None, clock_fn=lambda: 0.0,
            sync_skills_script=None, dispatch_agent=fake_dispatch, save_state=store.save_state,
        )
        begin_cycle(ctx, state, "feat(demo): ui", required=True)
        cp = state.ui_checkpoint
        ui_dir = store.run_dir / cp["ui_dir"]
        ui_dir.mkdir(parents=True, exist_ok=True)
        (ui_dir / "a.png").write_bytes(ui_fixtures.png(1))
        cp["images"] = [f"{cp['ui_dir']}/a.png"]
        cp["phase"] = "approved"
        cp["delivery"] = {"head_sha": cp["head_sha"], "names": ["a.png"], "assets": []}

        # Extra unreviewed PNG added during recovery -> must clear delivery cache and re-dispatch visual review.
        (ui_dir / "b.png").write_bytes(ui_fixtures.png(2))
        out = check_ui(ctx, state)
        self.assertIsInstance(out, dict)
        self.assertEqual(dispatched, [1])
        self.assertNotIn("delivery", out)
        self.assertEqual(out["images"], [f"{cp['ui_dir']}/a.png", f"{cp['ui_dir']}/b.png"])

        # Empty directory during recovery -> must reset to verified and re-run capture command.
        for p in ui_dir.glob("*.png"):
            p.unlink()
        cfg.commands["ui_evidence"] = [sys.executable, ui_fixtures.__file__, "ok"]
        out2 = check_ui(ctx, state)
        self.assertIsInstance(out2, dict)
        self.assertEqual(dispatched, [1, 2])
        self.assertEqual(out2["images"], [f"{cp['ui_dir']}/shot-0.png"])

    def test_ui_command_failure_reports_dirty_worktree_alongside_command_error(self) -> None:
        origin_bare, _, store, cfg = self._setup_env(with_command=True, embed=False)
        cfg.budgets.max_dev_fix_rounds = 0
        cfg.commands["ui_evidence"] = [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; Path('dirty-ui.tmp').write_text('oops'); sys.stderr.write('boom\\n'); sys.exit(1)",
        ]

        def handler(spec, _res_path, _agent_id):
            stage = spec.labels["factory_stage"]
            wt = Path(spec.cwd)
            if stage == "implementing":
                (wt / "ui").mkdir(exist_ok=True)
                (wt / "ui" / "dirty.tsx").write_text("export const D = 1;\n", encoding="utf-8")
                return {"status": "completed", "modified_working_tree": True, "summary": "impl"}
            raise AssertionError(f"Unexpected stage: {stage}")

        engine = FactoryEngine(store, cfg, runner=StubRunner(handler), scm=StubSCM(origin_bare), sleep_fn=lambda _: None)
        out = engine.run_until_pause()
        self.assertEqual(out.state, State.ESCALATED)
        self.assertIn("工作区被污染", out.escalation.reason)
        self.assertIn("ui_evidence", out.escalation.reason)

    def test_verified_retry_capture_clears_stale_pngs_before_running_command(self) -> None:
        origin_bare, target_repo, store, cfg = self._setup_env(with_command=False, embed=False)
        out_dir = store.run_dir / "external-ui-out"
        out_dir.mkdir(parents=True, exist_ok=True)
        cfg.ui_evidence.output_dir = str(out_dir)
        fresh_png = ui_fixtures.png(99)
        cfg.commands["ui_evidence"] = [
            sys.executable,
            "-c",
            (
                "import os; from pathlib import Path; "
                "ui_out = Path(os.environ['FACTORY_UI_OUTPUT_DIR']); "
                "assert list(ui_out.rglob('*.png')) == [], f'stale pngs remained: {list(ui_out.rglob(\"*.png\"))}'; "
                f"Path({str(out_dir / 'shot-0.png')!r}).write_bytes({fresh_png!r})"
            ),
        ]
        intake = store.load_intake()
        state = store.load_state()
        state.state = State.VERIFYING
        state.worktree_path = str(target_repo)

        def fake_dispatch(_st, _stage, _substep, seq, **_kw):
            res = store.results_dir / f"verifying_visual-r{seq}.json"
            return (
                type("Res", (), {"status": "passed", "defects": [], "needs_human_reason": None, "summary": "ok"})(),
                res,
            )

        ctx = StageContext(
            store=store, repo_cfg=cfg, intake=intake, runner=StubRunner(lambda *_: {}),
            scm=StubSCM(origin_bare), sleep_fn=lambda _: None, clock_fn=lambda: 0.0,
            sync_skills_script=None, dispatch_agent=fake_dispatch, save_state=store.save_state,
        )
        begin_cycle(ctx, state, "feat(demo): ui retry", required=True)
        cp = state.ui_checkpoint
        ui_dir = store.run_dir / cp["ui_dir"]
        ui_dir.mkdir(parents=True, exist_ok=True)
        # Seed stale PNGs from a prior failed/aborted capture attempt
        (ui_dir / "stale-old.png").write_bytes(ui_fixtures.png(1))
        (ui_dir / "shot-0.png").write_bytes(ui_fixtures.png(2))

        out = check_ui(ctx, state)
        self.assertIsInstance(out, dict)
        self.assertEqual(out["images"], [f"{cp['ui_dir']}/shot-0.png"])
        self.assertFalse((ui_dir / "stale-old.png").exists())
        self.assertEqual((ui_dir / "shot-0.png").read_bytes(), fresh_png)

    def test_check_ui_rejects_tampered_or_symlinked_ui_dir_without_deleting_outside_pngs(self) -> None:
        from factory.engine_ui import _clear_ui_dir_pngs

        origin_bare, target_repo, store, cfg = self._setup_env(with_command=True, embed=False)
        outside = store.run_dir.parent / "outside-keep"
        outside.mkdir(parents=True, exist_ok=True)
        keep_png = outside / "keep.png"
        keep_png.write_bytes(ui_fixtures.png(7))

        intake = store.load_intake()
        state = store.load_state()
        state.state = State.VERIFYING
        state.worktree_path = str(target_repo)
        ctx = StageContext(
            store=store, repo_cfg=cfg, intake=intake, runner=StubRunner(lambda *_: {}),
            scm=StubSCM(origin_bare), sleep_fn=lambda _: None, clock_fn=lambda: 0.0,
            sync_skills_script=None, dispatch_agent=lambda *_, **__: None, save_state=store.save_state,
        )
        begin_cycle(ctx, state, "feat(demo): ui path guard", required=True)
        expected_rel = state.ui_checkpoint["ui_dir"]

        # Case 1: tampered ui_dir pointing outside run_dir
        state.ui_checkpoint["ui_dir"] = "../outside-keep"
        out1 = check_ui(ctx, state)
        self.assertIsInstance(out1, RunState)
        self.assertEqual(out1.state, State.ESCALATED)
        self.assertEqual(out1.escalation.code, "INVALID_STAGE_OUTPUT")
        self.assertTrue(keep_png.is_file())

        # Case 2: symlinked ui ancestor pointing outside run_dir
        state.state = State.VERIFYING
        state.escalation = None
        state.ui_checkpoint["ui_dir"] = expected_rel
        ui_root = store.run_dir / "ui"
        ui_root.symlink_to(outside, target_is_directory=True)
        out2 = check_ui(ctx, state)
        self.assertIsInstance(out2, RunState)
        self.assertEqual(out2.state, State.ESCALATED)
        self.assertEqual(out2.escalation.code, "INVALID_STAGE_OUTPUT")
        self.assertTrue(keep_png.is_file())
        ui_root.unlink()

        # Case 3: nested symlinked subdirectory inside real ui_dir must not be traversed on cleanup
        real_ui_dir = store.run_dir / expected_rel
        real_ui_dir.mkdir(parents=True, exist_ok=True)
        (real_ui_dir / "stale.png").write_bytes(ui_fixtures.png(1))
        (real_ui_dir / "nested-link").symlink_to(outside, target_is_directory=True)
        _clear_ui_dir_pngs(real_ui_dir, store.run_dir)
        self.assertFalse((real_ui_dir / "stale.png").exists())
        self.assertTrue(keep_png.is_file())
