"""Focused TDD tests for lightweight factory governance (PR 1)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.cmd_runner import CommandResult
from factory.context_pack import render_stage_brief
from factory.engine import FactoryEngine
from factory.engine_helpers import StageContext, run_csr_resolve_comments
from factory.git_ops import current_head_sha
from factory.machine import on_implementing_done, on_review_done
from factory.models import (
    BudgetsConfig,
    DesignRef,
    IntakeSource,
    IntakeSpec,
    PRSnapshot,
    RepoConfig,
    RunnerConfig,
    RunState,
    TargetRepoRef,
)
from factory.states import State, VerifySubstep
from factory.store import RunStore
from tests.test_cli_e2e import _init_git_repo
from tests.test_engine_e2e import StubRunner, StubSCM

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_intake(risk_tier: str = "tier_a") -> IntakeSpec:
    return IntakeSpec(
        run_id="20261231-000001-lightweight-0001",
        created_at="2026-12-31T00:00:01Z",
        source=IntakeSource(type="conversation"),
        target_repo=TargetRepoRef(name="demo", root="/tmp/demo", base_branch="main"),
        title="精简测试任务",
        summary="验证轻量化治理契约",
        design=DesignRef(spec_path="/tmp/demo/.factory/runs/r1/design.md", frozen=True, frozen_by="human"),
        risk_tier=risk_tier,
        acceptance_criteria=["单测全绿"],
    )


def _make_cfg(stage_timeout_sec: int = 1800) -> RepoConfig:
    return RepoConfig(
        name="demo",
        root="/tmp/demo",
        base_branch="main",
        runner=RunnerConfig(stage_timeout_sec=stage_timeout_sec),
        budgets=BudgetsConfig(max_dev_fix_rounds=2, max_review_rounds=3),
    )


class LightweightGovernanceTests(unittest.TestCase):
    def test_implementing_default_drops_sdd_and_adds_anti_overengineering_constraints(self) -> None:
        cfg = _make_cfg()
        intake = _make_intake("tier_a")
        state = RunState(run_id=intake.run_id, repo_name="demo", state=State.IMPLEMENTING)

        impl_brief = render_stage_brief(
            stage=State.IMPLEMENTING,
            substep=None,
            intake=intake,
            state=state,
            repo_cfg=cfg,
            result_path="/tmp/run/results/implementing-r1.json",
        )
        self.assertNotIn("subagent-driven-development", impl_brief)
        self.assertIn("test-driven-development", impl_brief)
        self.assertIn("刚刚好", impl_brief)

        plan_brief = render_stage_brief(
            stage=State.PLANNING,
            substep=None,
            intake=intake,
            state=RunState(run_id=intake.run_id, repo_name="demo", state=State.PLANNING),
            repo_cfg=cfg,
            result_path="/tmp/run/results/planning-r1.json",
        )
        self.assertIn("tier_a", plan_brief)

        audit_brief = render_stage_brief(
            stage=State.VERIFYING,
            substep=VerifySubstep.AUDIT_AND_WIKI,
            intake=intake,
            state=RunState(run_id=intake.run_id, repo_name="demo", state=State.VERIFYING),
            repo_cfg=cfg,
            result_path="/tmp/run/results/audit-r1.json",
        )
        self.assertIn("过度设计", audit_brief)
        self.assertIn("防内鬼", audit_brief)

        example_cfg = json.loads((REPO_ROOT / "config/repos.example.json").read_text(encoding="utf-8"))
        self.assertEqual(
            example_cfg["defaults"]["stage_skills"]["implementing"],
            ["test-driven-development"],
        )

    def test_implementing_failed_retries_within_dev_fix_budget(self) -> None:
        cfg = _make_cfg()
        state = RunState(run_id="r1", repo_name="demo", state=State.IMPLEMENTING)

        r1 = on_implementing_done(
            state,
            tree_fp="tree-1",
            status="failed",
            repo_cfg=cfg,
            failure_summary="剩 1 个边界测试未修完",
            evidence_paths=["results/implementing-r1.json"],
        )
        self.assertEqual(r1.state, State.IMPLEMENTING)
        self.assertEqual(r1.budgets.dev_fix_rounds, 1)
        self.assertIn("边界测试", r1.last_error_summary or "")

        r2 = on_implementing_done(
            r1,
            tree_fp="tree-2",
            status="failed",
            repo_cfg=cfg,
            failure_summary="仍未修完",
        )
        self.assertEqual(r2.state, State.IMPLEMENTING)
        self.assertEqual(r2.budgets.dev_fix_rounds, 2)

        r3 = on_implementing_done(
            r2,
            tree_fp="tree-3",
            status="failed",
            repo_cfg=cfg,
            failure_summary="第三次失败",
        )
        self.assertEqual(r3.state, State.ESCALATED)
        self.assertIsNotNone(r3.escalation)
        self.assertEqual(r3.escalation.code, "BUDGET_EXHAUSTED")

    def test_reviewing_needs_human_pauses_cleanly_without_escalating(self) -> None:
        cfg = _make_cfg()
        state = RunState(
            run_id="r1",
            repo_name="demo",
            state=State.REVIEWING,
            pr_number=42,
            head_sha="abc1234",
        )

        paused = on_review_done(
            state,
            None,
            cfg,
            needs_human_reason="审查发布需人工确认外网权限",
            evidence_paths=["results/reviewing-r1.json"],
        )
        self.assertEqual(paused.state, State.WAITING_HUMAN)
        self.assertEqual(paused.budgets.review_rounds, 0)
        self.assertIsNotNone(paused.escalation)
        self.assertEqual(paused.escalation.code, "NEEDS_HUMAN")
        self.assertIn("外网权限", paused.escalation.reason)

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_git_repo(Path(tmp) / "repo")
            head_sha = current_head_sha(repo)
            run_dir = repo / ".factory/runs/r-rev-human"
            store = RunStore(run_dir)
            intake = _make_intake("tier_a")
            intake.run_id = "r-rev-human"
            intake.target_repo.root = str(repo)
            store.save_intake(intake)
            st = RunState(
                run_id="r-rev-human",
                repo_name="demo",
                state=State.REVIEWING,
                worktree_path=str(repo),
                branch="main",
                pr_number=7,
                head_sha=head_sha,
            )
            store.save_state(st)

            def _handler(_spec, _res_path, _stage):
                return {
                    "status": "needs_human",
                    "needs_human_reason": "需人工决定是否跳过发布",
                    "summary": "审查等待人工确认",
                }

            runner = StubRunner(_handler)
            scm = StubSCM(repo)
            scm.prs[7] = PRSnapshot(
                number=7,
                url="https://example.test/pr/7",
                head_branch="main",
                base_branch="main",
                head_sha=head_sha,
                state="OPEN",
                is_draft=False,
                mergeable="MERGEABLE",
                merge_state_status="CLEAN",
                body="",
            )
            repo_cfg = _make_cfg()
            repo_cfg.root = str(repo)
            engine = FactoryEngine(store, repo_cfg, runner=runner, scm=scm)
            final = engine.run_until_pause()
            self.assertEqual(final.state, State.WAITING_HUMAN)
            self.assertEqual(final.budgets.review_rounds, 0)
            self.assertIsNotNone(final.escalation)
            self.assertEqual(final.escalation.code, "NEEDS_HUMAN")
            self.assertIn("跳过发布", final.escalation.reason)

    def test_resolve_comments_uses_stage_timeout_and_ci_timeout_is_1800(self) -> None:
        self.assertEqual(BudgetsConfig().ci_timeout_sec, 1800)
        example_cfg = json.loads((REPO_ROOT / "config/repos.example.json").read_text(encoding="utf-8"))
        self.assertEqual(example_cfg["defaults"]["budgets"]["ci_timeout_sec"], 1800)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = RunStore(root / "run")
            cfg = _make_cfg(stage_timeout_sec=1800)
            ctx = StageContext(
                store=store,
                repo_cfg=cfg,
                intake=_make_intake(),
                runner=StubRunner(lambda *_a: {}),
                scm=StubSCM(root),
                sleep_fn=lambda _s: None,
                clock_fn=lambda: 0.0,
                sync_skills_script=None,
                save_state=lambda _s: None,
                dispatch_agent=lambda *_a, **_k: None,
            )
            captured: dict[str, object] = {}

            def _fake_obs(_ctx, _state, _op, _cmd, _cwd, log_path, **kwargs):
                captured.update(kwargs)
                return CommandResult(returncode=0, duration_sec=0.1, log_path=log_path, tail="")

            with patch("factory.engine_helpers._observed_command", side_effect=_fake_obs):
                ok, err, _ = run_csr_resolve_comments(
                    ctx,
                    root,
                    {"comments": "c.json", "decisions": "t.json", "resolutions": "r.json"},
                    "rev-r1",
                )
            self.assertTrue(ok, err)
            self.assertEqual(captured.get("timeout_sec"), 1800)

    def test_constitution_and_skill_encode_trust_boundary(self) -> None:
        agents_text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        skill_text = (REPO_ROOT / "skills/factory-deliver/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("防粗心", agents_text)
        self.assertIn("防内鬼", agents_text)
        self.assertIn("防内鬼", skill_text)
        self.assertIn("默认 `tier_a`", skill_text)
