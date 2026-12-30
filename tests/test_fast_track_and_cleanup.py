"""Focused TDD tests for unified lightweight main-track and delivery-preview removal (PR 2)."""

from __future__ import annotations

import argparse
import tempfile
import unittest
from pathlib import Path

from factory.cli_parser import register_commands
from factory.context_pack import render_stage_brief, validate_design_doc
from factory.engine import FactoryEngine
from factory.git_ops import current_head_sha
from factory.machine import freeze_design, on_implementing_done, start_planning
from factory.models import (
    DesignRef,
    IntakeSource,
    IntakeSpec,
    RepoConfig,
    RunState,
    TargetRepoRef,
)
from factory.progress import _PROGRESS_EDGES
from factory.states import State, VerifySubstep
from tests.test_engine_e2e import (
    StubRunner,
    StubSCM,
    _create_temp_git_env,
    _make_repo_cfg,
    _seed_frozen_run,
    _write_csr_artifacts,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_intake(risk_tier: str = "tier_a", *, ui_touched: bool = False) -> IntakeSpec:
    return IntakeSpec(
        run_id="20261231-005000-fast-0001",
        created_at="2026-12-31T00:50:00Z",
        source=IntakeSource(type="conversation"),
        target_repo=TargetRepoRef(name="demo", root="/tmp/demo", base_branch="main"),
        title="修复空值边界小 bug",
        summary="修复一处边界空值处理",
        design=DesignRef(spec_path="/tmp/demo/.factory/runs/r1/design.md", frozen=False),
        risk_tier=risk_tier,
        ui_touched=ui_touched,
        acceptance_criteria=["单测覆盖空值路径并全绿"],
    )


class UnifiedLightweightMainTrackTests(unittest.TestCase):
    def test_delivery_preview_modules_and_cli_are_removed(self) -> None:
        for rel in (
            "factory/delivery_cli.py",
            "factory/delivery_contract.py",
            "factory/delivery_inputs.py",
            "factory/delivery_plan.py",
            "factory/delivery_review.py",
            "factory/delivery_scope.py",
            "factory/ui_contract.py",
            "factory/ui_review.py",
            "factory/ui_store.py",
            "factory/engine_ui_flow.py",
            "docs/wiki/delivery-preview.md",
        ):
            self.assertFalse((REPO_ROOT / rel).exists(), f"{rel} should be removed")

        parser = argparse.ArgumentParser()
        register_commands(parser)
        subparsers_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        choices = set(subparsers_actions[0].choices)
        self.assertNotIn("delivery-preview", choices)
        self.assertNotIn("delivery-freeze", choices)

    def test_design_validation_allows_concise_spec_for_all_tiers_and_rejects_empty(self) -> None:
        concise = "# 修复超时参数\n把默认超时从 120s 调整为 1800s，并补充单测。\n"
        validate_design_doc(concise)

        with self.assertRaises(ValueError):
            validate_design_doc("<!-- only comment -->\n   ")

        for tier in ("tier_a", "tier_b"):
            state = RunState(run_id="r1", repo_name="demo", state=State.DESIGNING)
            frozen = freeze_design(
                state,
                _make_intake(tier),
                frozen_at="2026-12-31T00:50:00Z",
                frozen_by="human",
                design_text=concise,
            )
            self.assertEqual(frozen.state, State.DESIGN_FROZEN)

    def test_all_tasks_enter_implementing_directly_and_delegate_planning_and_wiki_to_skills(self) -> None:
        ready = RunState(run_id="r1", repo_name="demo", state=State.WORKSPACE_READY)
        impl = start_planning(ready)
        self.assertEqual(impl.state, State.IMPLEMENTING)
        self.assertEqual(impl.history[-1]["event"], "fast_track_implementing")
        self.assertIn(("fast_track_implementing", State.WORKSPACE_READY, State.IMPLEMENTING), _PROGRESS_EDGES)

        # Both non-UI and UI tasks go straight to deterministic COMMIT_AND_VERIFY
        verifying_direct = on_implementing_done(impl, tree_fp="tree-1", status="completed", ui_touched=False)
        self.assertEqual(verifying_direct.state, State.VERIFYING)
        self.assertEqual(verifying_direct.verify_substep, VerifySubstep.COMMIT_AND_VERIFY)

        verifying_ui = on_implementing_done(impl, tree_fp="tree-1", status="completed", ui_touched=True)
        self.assertEqual(verifying_ui.state, State.VERIFYING)
        self.assertEqual(verifying_ui.verify_substep, VerifySubstep.COMMIT_AND_VERIFY)

        brief = render_stage_brief(
            stage=State.IMPLEMENTING,
            substep=None,
            intake=_make_intake("tier_b"),
            state=impl,
            repo_cfg=RepoConfig(name="demo", root="/tmp/demo", base_branch="main"),
            result_path="/tmp/run/results/implementing-r1.json",
        )
        self.assertIn("writing-plans", brief)
        self.assertIn("docs/wiki/", brief)
        self.assertNotIn("按 `plan.json`", brief)

    def test_unified_main_track_e2e_merges_with_only_two_agent_sessions(self) -> None:
        for tier in ("tier_a", "tier_b"):
            with tempfile.TemporaryDirectory(prefix=f"sf-unified-{tier}-") as tmp:
                origin_bare, target_repo, csr_home = _create_temp_git_env(Path(tmp))
                store, intake, _state = _seed_frozen_run(
                    target_repo,
                    run_id=f"20261231-005000-{tier}",
                    ui_touched=False,
                )
                intake.risk_tier = tier
                store.save_intake(intake)

                launched_stages: list[str] = []

                def _handler(spec, _res_path, _agent_id, _stages=launched_stages, _store=store):
                    stage = spec.labels["factory_stage"]
                    _stages.append(stage)
                    wt = Path(spec.cwd)
                    if stage == "implementing":
                        (wt / "src").mkdir(exist_ok=True)
                        (wt / "src" / "fix.py").write_text("VALUE = 1\n", encoding="utf-8")
                        return {"status": "completed", "modified_working_tree": True, "summary": "fixed"}
                    if stage == "reviewing":
                        head = current_head_sha(wt)
                        csr_dir = _store.run_dir / "csr-r1"
                        _, final_p = _write_csr_artifacts(csr_dir, head_sha=head, merge_allowed=True)
                        return {
                            "status": "completed",
                            "csr_run_dir": str(csr_dir),
                            "final_json_path": str(final_p),
                            "publish_json_path": None,
                            "summary": "approved",
                        }
                    raise AssertionError(f"Unexpected stage launched on unified main track: {stage}")

                runner = StubRunner(_handler)
                scm = StubSCM(origin_bare)
                cfg = _make_repo_cfg(target_repo, csr_home, ui=False)
                engine = FactoryEngine(store, cfg, runner=runner, scm=scm, sleep_fn=lambda _: None)
                final = engine.run_until_pause()

                self.assertEqual(final.state, State.MERGED)
                self.assertEqual(launched_stages, ["implementing", "reviewing"])
