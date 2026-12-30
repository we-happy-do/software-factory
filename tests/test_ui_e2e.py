"""Lightweight UI evidence & visual review E2E tests (offline)."""

from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path

from factory.engine import FactoryEngine
from factory.git_ops import current_head_sha
from factory.machine import apply_resume
from factory.models import RunState, UIEvidenceConfig
from factory.states import State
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
