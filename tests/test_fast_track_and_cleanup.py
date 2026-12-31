"""Focused TDD tests for unified lightweight main-track and delivery-preview removal (PR 2)."""

from __future__ import annotations

import argparse
import json
import tempfile
import unittest
from pathlib import Path

from factory import context_pack, machine
from factory.cli_parser import register_commands
from factory.context_pack import render_stage_brief, validate_design_doc
from factory.engine import FactoryEngine
from factory.execution import describe_execution
from factory.git_ops import current_head_sha
from factory.machine import apply_resume, freeze_design, on_implementing_done, start_planning
from factory.models import (
    DesignRef,
    EscalationInfo,
    IntakeSource,
    IntakeSpec,
    RepoConfig,
    RunState,
    TargetRepoRef,
)
from factory.progress import _PROGRESS_EDGES, build_progress
from factory.queue_relay_helpers import build_run_status_payload
from factory.repo_registry import load_repo_config
from factory.reporting import render_escalation_report
from factory.states import ACTIVE_STATES, ALLOWED_TRANSITIONS, State, VerifySubstep
from factory.store import RunStore, StoreCorruptionError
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

    def test_zombie_planning_and_audit_states_and_constants_are_physically_removed(self) -> None:
        self.assertFalse(hasattr(State, "PLANNING"))
        self.assertFalse(hasattr(VerifySubstep, "AUDIT_AND_WIKI"))
        self.assertEqual(len(ACTIVE_STATES), 15)
        self.assertEqual(len(State), 19)
        self.assertEqual(
            {s.value for s in VerifySubstep},
            {"COMMIT_AND_VERIFY", "CAPTURE_AND_CHECK_UI", "GATES"},
        )
        self.assertEqual(
            ALLOWED_TRANSITIONS[State.WORKSPACE_READY],
            frozenset({State.IMPLEMENTING, State.WAITING_HUMAN, State.ESCALATED, State.ABORTED}),
        )
        self.assertFalse(hasattr(machine, "on_planning_done"))
        self.assertFalse(hasattr(FactoryEngine, "_handle_planning"))
        self.assertFalse(hasattr(context_pack, "REQUIRED_DESIGN_SECTIONS"))
        self.assertNotIn("planning", context_pack._DEFAULT_STAGE_SKILLS)
        self.assertNotIn("verifying_audit", context_pack._DEFAULT_STAGE_SKILLS)

        # Resume to VERIFYING with verify_substep=None defaults to COMMIT_AND_VERIFY
        paused = RunState(
            run_id="r-resume-verify",
            repo_name="demo",
            state=State.WAITING_HUMAN,
            verify_substep=None,
            escalation=EscalationInfo(
                code="NEEDS_HUMAN",
                reason="check",
                paused_from_state=State.VERIFYING,
            ),
        )
        resumed = apply_resume(paused, RepoConfig(name="demo", root="/tmp/demo"))
        self.assertEqual(resumed.state, State.VERIFYING)
        self.assertEqual(resumed.verify_substep, VerifySubstep.COMMIT_AND_VERIFY)

    def test_example_config_drops_zombie_stage_keys_and_user_config_tolerates_legacy_keys(self) -> None:
        example_raw = json.loads((REPO_ROOT / "config" / "repos.example.json").read_text(encoding="utf-8"))
        defaults = example_raw["defaults"]
        self.assertNotIn("planning", defaults["runner"]["stage_overrides"])
        self.assertNotIn("verifying_audit", defaults["runner"]["stage_overrides"])
        self.assertNotIn("planning", defaults["stage_skills"])
        self.assertNotIn("verifying_audit", defaults["stage_skills"])

        with tempfile.TemporaryDirectory(prefix="sf-legacy-cfg-") as tmp:
            repo_dir = Path(tmp) / "demo"
            repo_dir.mkdir()
            user_cfg = Path(tmp) / "repos.json"
            user_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {
                            "runner": {
                                "stage_overrides": {
                                    "planning": {"thinking": "high"},
                                    "verifying_audit": {"timeout_sec": 900},
                                }
                            },
                            "stage_skills": {
                                "planning": ["writing-plans"],
                                "verifying_audit": ["verification-before-completion"],
                            },
                        },
                        "repos": {"demo": {"root": str(repo_dir)}},
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_repo_config("demo", user_config_path=user_cfg)
            self.assertEqual(cfg.name, "demo")

    def test_historical_terminal_state_json_with_legacy_planning_history_loads_and_renders(self) -> None:
        cfg = RepoConfig(name="demo", root="/tmp/demo")
        for terminal in ("MERGED", "ABORTED"):
            legacy_dict = {
                "run_id": f"20260101-000000-legacy-{terminal.lower()}",
                "repo_name": "demo",
                "state": terminal,
                "verify_substep": None,
                "history": [
                    {"from": "WORKSPACE_READY", "to": "PLANNING", "event": "start_planning"},
                    {"from": "PLANNING", "to": "IMPLEMENTING", "event": "planning_done"},
                    {"from": "IMPLEMENTING", "to": "VERIFYING", "event": "implementing_done"},
                    {"from": "VERIFYING", "to": "VERIFYING", "event": "verify_substep_done", "substep": "AUDIT_AND_WIKI"},
                    {"from": "VERIFYING", "to": "PR_OPENING", "event": "verifying_passed"},
                    {"from": "MERGING", "to": terminal, "event": terminal.lower()},
                ],
            }
            st = RunState.from_dict(legacy_dict)
            self.assertEqual(st.state.value, terminal)
            view = build_progress(st, cfg)
            self.assertTrue(view.summary)
            exec_view = describe_execution(st)
            self.assertEqual(exec_view.actor, "terminal")

    def test_historical_aborted_states_with_removed_enum_fields_load_and_render_while_active_stays_strict(self) -> None:
        cfg = RepoConfig(name="demo", root="/tmp/demo")
        intake = _make_intake("tier_a")

        audit_aborted = {
            "run_id": "20260101-000000-legacy-audit-aborted",
            "repo_name": "demo",
            "state": "ABORTED",
            "verify_substep": "AUDIT_AND_WIKI",
            "history": [
                {"from": "VERIFYING", "to": "ABORTED", "event": "aborted", "reason": "user abort"},
            ],
        }
        planning_paused_then_aborted = {
            "run_id": "20260101-000000-legacy-planning-aborted",
            "repo_name": "demo",
            "state": "ABORTED",
            "verify_substep": None,
            "resume_target_state": "PLANNING",
            "escalation": {
                "code": "NEEDS_HUMAN",
                "reason": "planning clarification",
                "paused_from_state": "PLANNING",
                "evidence_paths": [],
                "suggested_actions": [],
            },
            "history": [
                {"from": "PLANNING", "to": "WAITING_HUMAN", "event": "waiting_human"},
                {"from": "WAITING_HUMAN", "to": "ABORTED", "event": "aborted", "reason": "user abort"},
            ],
        }

        with tempfile.TemporaryDirectory(prefix="sf-legacy-aborted-") as tmp:
            for name, raw in (
                ("audit-aborted", audit_aborted),
                ("planning-aborted", planning_paused_then_aborted),
            ):
                run_dir = Path(tmp) / name
                store = RunStore(run_dir)
                store.ensure_layout()
                store.write_json_atomic(store.state_path, raw)
                loaded = store.load_state()
                self.assertEqual(loaded.state, State.ABORTED)
                self.assertIsNone(loaded.verify_substep)
                self.assertIsNone(loaded.resume_target_state)
                if raw.get("escalation") is not None:
                    self.assertIsNotNone(loaded.escalation)
                    self.assertEqual(loaded.escalation.code, "NEEDS_HUMAN")
                    self.assertIsNone(loaded.escalation.paused_from_state)
                else:
                    self.assertIsNone(loaded.escalation)
                payload = build_run_status_payload(loaded, cfg)
                self.assertEqual(payload["execution"]["actor"], "terminal")
                self.assertTrue(payload["progress"]["summary"])
                report = render_escalation_report(intake, loaded, run_dir, repo_cfg=cfg)
                self.assertIn("ABORTED", report)

            # Active and paused states must remain strict against removed/invalid enum values.
            for bad_name, bad_raw in (
                (
                    "active-bad-substep",
                    {
                        "run_id": "20260101-000000-bad-active",
                        "repo_name": "demo",
                        "state": "VERIFYING",
                        "verify_substep": "AUDIT_AND_WIKI",
                    },
                ),
                (
                    "paused-bad-escalation",
                    {
                        "run_id": "20260101-000000-bad-paused",
                        "repo_name": "demo",
                        "state": "WAITING_HUMAN",
                        "escalation": {
                            "code": "NEEDS_HUMAN",
                            "reason": "clarify",
                            "paused_from_state": "PLANNING",
                        },
                    },
                ),
                (
                    "paused-null-escalation-state",
                    {
                        "run_id": "20260101-000000-bad-paused-none",
                        "repo_name": "demo",
                        "state": "WAITING_HUMAN",
                        "escalation": {
                            "code": "NEEDS_HUMAN",
                            "reason": "clarify",
                            "paused_from_state": None,
                        },
                    },
                ),
            ):
                bad_store = RunStore(Path(tmp) / bad_name)
                bad_store.ensure_layout()
                bad_store.write_json_atomic(bad_store.state_path, bad_raw)
                with self.assertRaises(StoreCorruptionError, msg=bad_name):
                    bad_store.load_state()

    def test_historical_aborted_nested_legacy_dispatch_loads_and_non_terminal_rejects(self) -> None:
        cfg = RepoConfig(name="demo", root="/tmp/demo")
        samples = [
            (
                "active-planning",
                {
                    "run_id": "20260101-000000-legacy-active-plan",
                    "repo_name": "demo",
                    "state": "ABORTED",
                    "active_agent": {
                        "agent_id": "ag-plan-1",
                        "state": "PLANNING",
                        "substep": None,
                        "round_num": 1,
                        "dispatch_token": "tok-plan-1",
                    },
                },
                "planning",
                None,
            ),
            (
                "active-audit",
                {
                    "run_id": "20260101-000000-legacy-active-audit",
                    "repo_name": "demo",
                    "state": "ABORTED",
                    "active_agent": {
                        "agent_id": "ag-audit-1",
                        "state": "VERIFYING",
                        "substep": "AUDIT_AND_WIKI",
                        "round_num": 1,
                        "dispatch_token": "tok-audit-1",
                    },
                },
                "verifying_audit",
                State.VERIFYING,
            ),
            (
                "pending-planning",
                {
                    "run_id": "20260101-000000-legacy-pending-plan",
                    "repo_name": "demo",
                    "state": "ABORTED",
                    "pending_dispatch": {
                        "token": "tok-pending-plan",
                        "stage": "PLANNING",
                        "substep": None,
                        "round_num": 1,
                        "provider": "codex",
                        "result_path": "/tmp/planning-r1.json",
                    },
                },
                "planning",
                None,
            ),
            (
                "pending-audit",
                {
                    "run_id": "20260101-000000-legacy-pending-audit",
                    "repo_name": "demo",
                    "state": "ABORTED",
                    "pending_dispatch": {
                        "token": "tok-pending-audit",
                        "stage": "VERIFYING",
                        "substep": "AUDIT_AND_WIKI",
                        "round_num": 1,
                        "provider": "codex",
                        "result_path": "/tmp/verifying_audit-r1.json",
                    },
                },
                "verifying_audit",
                State.VERIFYING,
            ),
        ]

        with tempfile.TemporaryDirectory(prefix="sf-legacy-dispatch-") as tmp:
            for name, raw, expected_label, expected_state in samples:
                store = RunStore(Path(tmp) / name)
                store.ensure_layout()
                store.write_json_atomic(store.state_path, raw)
                loaded = store.load_state()
                # Round-trip save + reload must preserve identity, token, and legacy stage label.
                store.save_state(loaded)
                reloaded = store.load_state()
                if "active_agent" in raw:
                    self.assertIsNotNone(reloaded.active_agent)
                    self.assertEqual(reloaded.active_agent.agent_id, raw["active_agent"]["agent_id"])
                    self.assertEqual(reloaded.active_agent.dispatch_token, raw["active_agent"]["dispatch_token"])
                    self.assertEqual(reloaded.active_agent.state, expected_state)
                    self.assertIsNone(reloaded.active_agent.substep)
                    self.assertEqual(reloaded.active_agent.legacy_stage_label, expected_label)
                else:
                    self.assertIsNotNone(reloaded.pending_dispatch)
                    self.assertEqual(reloaded.pending_dispatch.token, raw["pending_dispatch"]["token"])
                    self.assertEqual(reloaded.pending_dispatch.stage, expected_state)
                    self.assertIsNone(reloaded.pending_dispatch.substep)
                    self.assertEqual(reloaded.pending_dispatch.legacy_stage_label, expected_label)
                payload = build_run_status_payload(reloaded, cfg)
                self.assertEqual(payload["state"], "ABORTED")

            for bad_name, bad_raw in (
                (
                    "non-terminal-active-planning",
                    {
                        "run_id": "20260101-000000-bad-1",
                        "repo_name": "demo",
                        "state": "IMPLEMENTING",
                        "active_agent": {"agent_id": "a1", "state": "PLANNING"},
                    },
                ),
                (
                    "non-terminal-active-none",
                    {
                        "run_id": "20260101-000000-bad-2",
                        "repo_name": "demo",
                        "state": "IMPLEMENTING",
                        "active_agent": {"agent_id": "a1", "state": None, "legacy_stage_label": "planning"},
                    },
                ),
                (
                    "non-terminal-pending-audit",
                    {
                        "run_id": "20260101-000000-bad-3",
                        "repo_name": "demo",
                        "state": "VERIFYING",
                        "pending_dispatch": {
                            "token": "t1",
                            "stage": "VERIFYING",
                            "substep": "AUDIT_AND_WIKI",
                            "round_num": 1,
                            "provider": "codex",
                            "result_path": "/tmp/r.json",
                        },
                    },
                ),
                (
                    "non-terminal-pending-none",
                    {
                        "run_id": "20260101-000000-bad-4",
                        "repo_name": "demo",
                        "state": "WAITING_HUMAN",
                        "pending_dispatch": {
                            "token": "t1",
                            "stage": None,
                            "substep": None,
                            "round_num": 1,
                            "provider": "codex",
                            "result_path": "/tmp/r.json",
                            "legacy_stage_label": "planning",
                        },
                    },
                ),
            ):
                bad_store = RunStore(Path(tmp) / bad_name)
                bad_store.ensure_layout()
                bad_store.write_json_atomic(bad_store.state_path, bad_raw)
                with self.assertRaises(StoreCorruptionError, msg=bad_name):
                    bad_store.load_state()
