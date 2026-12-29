"""Unit tests for L0 state topology, domain models, and adapter protocols."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any

from factory.models import (
    VALID_PASEO_NOTIFY_EVENTS,
    ActiveAgentRef,
    AgentLaunchSpec,
    AgentStatus,
    BudgetLedger,
    BudgetsConfig,
    CIStatus,
    CSRResolveOutcome,
    CSRReviewOutcome,
    DesignRef,
    EscalationInfo,
    IntakeOverrides,
    IntakeSource,
    IntakeSpec,
    PRSnapshot,
    RepoConfig,
    RunnerConfig,
    RunState,
    StageResult,
    TargetRepoRef,
    UIEvidenceConfig,
    UploadedAsset,
)
from factory.runner.base import AgentRunner, RunnerError
from factory.scm.base import SCMAdapter, SCMError
from factory.states import (
    ACTIVE_STATES,
    ALLOWED_TRANSITIONS,
    PAUSED_STATES,
    TERMINAL_STATES,
    InvalidTransitionError,
    ReverifyOrigin,
    State,
    VerifySubstep,
    assert_transition,
)


class _DummyRunner:
    def launch(self, spec: AgentLaunchSpec) -> str:
        return f"agent-{spec.title}"

    def wait(self, agent_id: str, timeout_sec: int) -> AgentStatus:
        return AgentStatus(agent_id=agent_id, status="completed", exit_code=0)

    def inspect(self, agent_id: str) -> AgentStatus:
        return AgentStatus(agent_id=agent_id, status="idle", exit_code=0)

    def logs(self, agent_id: str, tail: int = 40) -> str:
        return f"logs:{agent_id}:{tail}"

    def stop(self, agent_id: str) -> None:
        return None

    def archive(self, agent_id: str) -> None:
        return None


class _DummySCM:
    def find_open_pr(self, repo_root: Path, head_branch: str) -> PRSnapshot | None:
        return None

    def create_or_update_pr(
        self,
        repo_root: Path,
        base_branch: str,
        head_branch: str,
        title: str,
        body: str,
    ) -> PRSnapshot:
        return PRSnapshot(
            number=1,
            url="https://github.com/example/repo/pull/1",
            state="OPEN",
            head_sha="abc123",
            head_branch=head_branch,
            base_branch=base_branch,
            title=title,
            body=body,
        )

    def get_pr_status(self, repo_root: Path, pr_number: int) -> PRSnapshot:
        return PRSnapshot(
            number=pr_number,
            url=f"https://github.com/example/repo/pull/{pr_number}",
            state="OPEN",
            head_sha="abc123",
        )

    def get_ci_status(self, repo_root: Path, pr_number: int, head_sha: str) -> CIStatus:
        return CIStatus(head_sha=head_sha, state="SUCCESS", total_checks=1, passed_checks=1)

    def upload_evidence(
        self,
        png_paths: list[Path],
        gist_id: str | None = None,
        description: str = "",
    ) -> tuple[str, list[UploadedAsset]]:
        return (
            gist_id or "gist-123",
            [UploadedAsset(filename=p.name, raw_url=f"https://gist.example/{p.name}") for p in png_paths],
        )

    def merge_pr(
        self,
        repo_root: Path,
        pr_number: int,
        method: str,
        delete_branch: bool,
        expected_head_sha: str | None = None,
    ) -> str:
        return "merged-sha-123"


class TestStatesAndTransitions(unittest.TestCase):
    def test_state_counts_and_terminal_states(self) -> None:
        self.assertEqual(len(State), 19)
        self.assertEqual(len(ACTIVE_STATES), 15)
        self.assertEqual(len(PAUSED_STATES), 2)
        self.assertEqual(len(TERMINAL_STATES), 2)
        self.assertEqual(ACTIVE_STATES | PAUSED_STATES | TERMINAL_STATES, set(State))
        self.assertEqual(set(ALLOWED_TRANSITIONS.keys()), set(State))
        self.assertEqual(ALLOWED_TRANSITIONS[State.MERGED], frozenset())
        self.assertEqual(ALLOWED_TRANSITIONS[State.ABORTED], frozenset())

        self.assertEqual(
            {s.name for s in VerifySubstep},
            {"AUDIT_AND_WIKI", "COMMIT_AND_VERIFY", "CAPTURE_AND_CHECK_UI", "GATES"},
        )
        self.assertEqual(
            {o.name for o in ReverifyOrigin},
            {"RESOLVING", "CI_FIXING", "MERGING_REBASE"},
        )

    def test_illegal_transitions_raise(self) -> None:
        illegal_pairs = [
            (State.DESIGNING, State.IMPLEMENTING),
            (State.VERIFYING, State.MERGING),
            (State.REVERIFYING, State.PR_OPENING),
            (State.MERGED, State.REVIEWING),
            (State.ABORTED, State.INTAKE),
            (State.PLANNING, State.PR_OPENING),
            (State.CI_WAITING, State.REVIEWING),
        ]
        for src, dst in illegal_pairs:
            with self.subTest(src=src, dst=dst):
                with self.assertRaises(InvalidTransitionError) as ctx:
                    assert_transition(src, dst)
                self.assertEqual(ctx.exception.src, src)
                self.assertEqual(ctx.exception.dst, dst)

    def test_legal_post_pr_edges(self) -> None:
        legal_pairs = [
            (State.INTAKE, State.DESIGNING),
            (State.DESIGNING, State.DESIGN_FROZEN),
            (State.DESIGN_FROZEN, State.WORKSPACE_READY),
            (State.WORKSPACE_READY, State.PLANNING),
            (State.PLANNING, State.IMPLEMENTING),
            (State.IMPLEMENTING, State.VERIFYING),
            (State.VERIFYING, State.IMPLEMENTING),
            (State.VERIFYING, State.PR_OPENING),
            (State.PR_OPENING, State.REVIEWING),
            (State.REVIEWING, State.RESOLVING),
            (State.REVIEWING, State.CI_WAITING),
            (State.RESOLVING, State.REVERIFYING),
            (State.RESOLVING, State.REVIEWING),
            (State.REVERIFYING, State.REVIEWING),
            (State.REVERIFYING, State.LOCAL_FIXING),
            (State.LOCAL_FIXING, State.REVERIFYING),
            (State.REVERIFYING, State.CI_FIXING),
            (State.CI_WAITING, State.CI_FIXING),
            (State.CI_FIXING, State.REVERIFYING),
            (State.CI_WAITING, State.MERGING),
            (State.MERGING, State.MERGED),
            (State.MERGING, State.REVERIFYING),
            (State.WAITING_HUMAN, State.RESOLVING),
            (State.WAITING_HUMAN, State.REVERIFYING),
            (State.ESCALATED, State.IMPLEMENTING),
            (State.ESCALATED, State.REVERIFYING),
            (State.WAITING_HUMAN, State.ABORTED),
            (State.ESCALATED, State.ABORTED),
        ]
        for src, dst in legal_pairs:
            with self.subTest(src=src, dst=dst):
                assert_transition(src, dst)

    def test_every_active_state_can_pause_escalate_or_abort(self) -> None:
        for state in ACTIVE_STATES:
            for target in (State.WAITING_HUMAN, State.ESCALATED, State.ABORTED):
                with self.subTest(src=state, dst=target):
                    assert_transition(state, target)


class TestModelsAndProtocols(unittest.TestCase):
    def _sample_intake(self) -> IntakeSpec:
        return IntakeSpec(
            schema_version=1,
            run_id="20261228-093500-add-filter-preset",
            created_at="2026-12-28T09:35:00+08:00",
            source=IntakeSource(
                type="conversation",
                ref="session:current",
                author="owner",
                external_url=None,
                metadata={"channel": "cli"},
            ),
            target_repo=TargetRepoRef(
                name="traceboard",
                root="/home/lv5railgun/code/traceboard",
                base_branch="main",
            ),
            title="Add filter preset",
            summary="Allow users to save and switch filter presets.",
            risk_tier="tier_a",
            ui_touched=True,
            acceptance_criteria=["1280x800 toolbar fits cleanly", "Persists across refresh"],
            design=DesignRef(
                spec_path=".factory/runs/20261228-093500-add-filter-preset/design.md",
                frozen=True,
                frozen_by="human",
                frozen_at="2026-12-28T09:42:00+08:00",
            ),
            overrides=IntakeOverrides(provider="codex", merge_method="squash"),
        )

    def test_intake_spec_roundtrip_and_validation(self) -> None:
        spec = self._sample_intake()
        spec.validate()
        raw_json = json.dumps(spec.to_dict(), ensure_ascii=False)
        restored = IntakeSpec.from_dict(json.loads(raw_json))
        self.assertEqual(restored, spec)

        bad_version = spec.to_dict()
        bad_version["schema_version"] = 2
        with self.assertRaises(ValueError):
            IntakeSpec.from_dict(bad_version)

        bad_source = spec.to_dict()
        bad_source["source"]["type"] = "unknown_bot"
        with self.assertRaises(ValueError):
            IntakeSpec.from_dict(bad_source)

        bad_tier = spec.to_dict()
        bad_tier["risk_tier"] = "tier_z"
        with self.assertRaises(ValueError):
            IntakeSpec.from_dict(bad_tier)

    def test_run_state_roundtrip(self) -> None:
        run_state = RunState(
            run_id="20261228-093500-add-filter-preset",
            repo_name="traceboard",
            state=State.REVERIFYING,
            created_at="2026-12-28T09:35:00+08:00",
            updated_at="2026-12-28T10:15:00+08:00",
            base_branch="main",
            worktree_path="/home/lv5railgun/code/traceboard/.worktrees/factory-20261228",
            branch="factory/add-filter-preset",
            created_worktree_by_factory=True,
            commit_message="feat(traceboard): add filter preset",
            verify_substep=VerifySubstep.CAPTURE_AND_CHECK_UI,
            reverify_origin=ReverifyOrigin.RESOLVING,
            pr_number=42,
            pr_url="https://github.com/we-happy-do/traceboard/pull/42",
            head_sha="deadbeef01",
            last_verified_head_sha="deadbeef01",
            last_verified_tree_sha="cafebabe01",
            last_stage_tree_fp="treefp01",
            ui_evidence_gist_id="gist987654",
            last_review_head_sha="deadbeef01",
            last_review_blocking_fps=["fp:p0:a", "fp:p1:b"],
            last_review_merge_allowed=False,
            allowed_ratchet_fingerprint="ratchet-sha-01",
            pending_human_decision="Approve items 1 and 2",
            csr_post_push_resolve={"csr_run_dir": "/tmp/csr", "resolved_ids": ["c1"]},
            budgets=BudgetLedger(
                dev_fix_rounds=1,
                review_rounds=2,
                local_fix_rounds=1,
                ci_fix_rounds=0,
                rebase_rounds=1,
            ),
            extra_budgets=BudgetLedger(review_rounds=1),
            active_agent=ActiveAgentRef(
                agent_id="paseo-agent-001",
                state=State.RESOLVING,
                substep=None,
                round_num=2,
                provider="better-paseo-antigravity",
                result_path=".factory/runs/r1/resolve-r2.json",
                launched_at="2026-12-28T10:10:00+08:00",
            ),
            escalation=EscalationInfo(
                code="BUDGET_EXHAUSTED",
                reason="review_rounds reached limit",
                paused_from_state=State.REVIEWING,
                evidence_paths=["logs/review-r2.log"],
                suggested_actions=["resume --extra-rounds 1"],
            ),
        )
        raw_json = json.dumps(run_state.to_dict(), ensure_ascii=False)
        restored = RunState.from_dict(json.loads(raw_json))
        self.assertEqual(restored, run_state)
        self.assertIsInstance(restored.state, State)
        self.assertIsInstance(restored.verify_substep, VerifySubstep)
        self.assertIsInstance(restored.reverify_origin, ReverifyOrigin)
        self.assertIsNotNone(restored.active_agent)
        assert restored.active_agent is not None
        self.assertIsInstance(restored.active_agent.state, State)
        self.assertIsNotNone(restored.escalation)
        assert restored.escalation is not None
        self.assertIsInstance(restored.escalation.paused_from_state, State)

    def test_auxiliary_models_roundtrip(self) -> None:
        models = [
            RepoConfig(
                name="traceboard",
                root="~/code/traceboard",
                workspace_setup=[["bash", "-lc", "npm ci"]],
                command_env_template_files=[".env.example"],
                commands={"check": ["npm", "run", "check"], "ui_evidence": None},
                ui_evidence=UIEvidenceConfig(path_globs=["src/ui/**"]),
                runner=RunnerConfig(provider_modes={"codex": "Full Access"}),
                stage_skills={"planning": ["writing-plans"]},
                budgets=BudgetsConfig(max_review_rounds=3),
            ),
            StageResult(
                status="resolved",
                summary="Applied fixes",
                modified_working_tree=True,
                csr_post_push_resolve={"comment_ids": ["1"]},
            ),
            CSRReviewOutcome(
                head_sha="abc123",
                merge_allowed=False,
                score=72,
                open_blocking_fps=["fp1"],
                blocking_count=1,
            ),
            CSRResolveOutcome(status="dismissed_only", modified_working_tree=False),
            PRSnapshot(
                number=7,
                url="https://github.com/o/r/pull/7",
                state="OPEN",
                head_sha="abc123",
                merge_state_status="BEHIND",
            ),
            CIStatus(head_sha="abc123", state="FAILURE", failed_checks=[{"name": "ci"}]),
            UploadedAsset(filename="home.png", raw_url="https://gist.githubusercontent.com/x/home.png"),
            AgentLaunchSpec(
                cwd="/tmp/wt",
                prompt="hello",
                title="[factory:tb] planning r1",
                provider="codex",
                labels={"factory_run": "r1"},
            ),
            AgentStatus(agent_id="a1", status="completed", exit_code=0, raw={"ok": True}),
        ]
        for model in models:
            with self.subTest(cls=type(model).__name__):
                encoded = json.loads(json.dumps(model.to_dict()))
                self.assertEqual(type(model).from_dict(encoded), model)

    def test_runner_and_scm_protocols_and_errors(self) -> None:
        self.assertIsInstance(_DummyRunner(), AgentRunner)
        self.assertIsInstance(_DummySCM(), SCMAdapter)

        r_err = RunnerError("daemon offline", code="RUNNER_UNAVAILABLE")
        self.assertEqual(r_err.code, "RUNNER_UNAVAILABLE")
        self.assertIn("daemon offline", str(r_err))

        s_err = SCMError("pr conflict", code="MERGE_CONFLICT")
        self.assertEqual(s_err.code, "MERGE_CONFLICT")
        self.assertIn("pr conflict", str(s_err))

    def test_deserialization_rejects_malformed_payloads(self) -> None:
        with self.assertRaises(ValueError):
            RunState.from_dict(json.loads('"not-a-dict"'))

        with self.assertRaises(ValueError):
            RunState.from_dict({"repo_name": "traceboard"})

        with self.assertRaises(ValueError):
            RunState.from_dict({"run_id": "r1", "repo_name": "tb", "state": "NOT_A_STATE"})

        with self.assertRaises(ValueError):
            RunState.from_dict({"run_id": "r1", "repo_name": "tb", "schema_version": True})

        with self.assertRaises(ValueError):
            BudgetLedger.from_dict({"review_rounds": "2"})

        bad_spec = self._sample_intake()
        bad_spec.overrides.merge_method = "fast-forward"
        with self.assertRaises(ValueError):
            bad_spec.validate()

    def test_runner_config_rejects_invalid_default_fields(self) -> None:
        # Valid defaults and explicit non-empty values pass
        RunnerConfig().validate()
        RunnerConfig.from_dict(
            {
                "default_provider": "codex",
                "default_model": "gpt-5",
                "default_thinking": "high",
                "provider_modes": {"codex": "Full Access"},
                "stage_timeout_sec": 600,
            }
        )

        invalid_payloads: list[tuple[str, dict[str, object]]] = [
            ("blank type empty", {"type": ""}),
            ("blank type spaces", {"type": "   "}),
            ("int type", {"type": 123}),
            ("blank default_provider empty", {"default_provider": ""}),
            ("blank default_provider spaces", {"default_provider": "   "}),
            ("blank default_model empty", {"default_model": ""}),
            ("blank default_model spaces", {"default_model": "  "}),
            ("int default_model", {"default_model": 123}),
            ("bool default_model", {"default_model": True}),
            ("bool default_thinking", {"default_thinking": True}),
            ("int default_thinking", {"default_thinking": 123}),
            ("empty default_thinking", {"default_thinking": ""}),
            ("spaces default_thinking", {"default_thinking": "   "}),
            ("zero stage_timeout_sec", {"stage_timeout_sec": 0}),
            ("negative stage_timeout_sec", {"stage_timeout_sec": -5}),
            ("bool stage_timeout_sec", {"stage_timeout_sec": True}),
            ("blank provider_modes key", {"provider_modes": {"": "auto"}}),
            ("spaces provider_modes key", {"provider_modes": {"   ": "auto"}}),
            ("blank provider_modes value", {"provider_modes": {"codex": ""}}),
            ("spaces provider_modes value", {"provider_modes": {"codex": "   "}}),
        ]
        for label, payload in invalid_payloads:
            with self.subTest(case=label), self.assertRaises(ValueError):
                RunnerConfig.from_dict(payload)

        # Direct construction also fails validate() for bool/non-str values
        bad_int: Any = 123
        bad_bool: Any = True
        direct_cases = [
            RunnerConfig(default_provider="  "),
            RunnerConfig(default_model=bad_int),
            RunnerConfig(default_thinking=bad_bool),
            RunnerConfig(stage_timeout_sec=True),
            RunnerConfig(provider_modes={"codex": "   "}),
        ]
        for cfg in direct_cases:
            with self.subTest(direct_cfg=cfg), self.assertRaises(ValueError):
                cfg.validate()

    def test_runner_config_rejects_invalid_stage_overrides(self) -> None:
        # None values in stage_overrides fields are explicitly accepted
        valid_cfg = RunnerConfig.from_dict(
            {
                "stage_overrides": {
                    "planning": {
                        "provider": None,
                        "model": None,
                        "thinking": None,
                        "mode": None,
                        "timeout_sec": None,
                    },
                    "implementing": {
                        "provider": "codex",
                        "model": "o3",
                        "thinking": "high",
                        "mode": "Full Access",
                        "timeout_sec": 900,
                    },
                }
            }
        )
        valid_cfg.validate()

        invalid_overrides: list[tuple[str, dict[str, object]]] = [
            ("non-dict entry str", {"planning": "high"}),
            ("non-dict entry list", {"planning": ["high"]}),
            ("blank stage key", {"   ": {}}),
            ("thinking True", {"planning": {"thinking": True}}),
            ("thinking False", {"planning": {"thinking": False}}),
            ("thinking int", {"planning": {"thinking": 123}}),
            ("thinking list", {"planning": {"thinking": ["high"]}}),
            ("thinking empty", {"planning": {"thinking": ""}}),
            ("thinking spaces", {"planning": {"thinking": "   "}}),
            ("provider int", {"planning": {"provider": 123}}),
            ("provider blank", {"planning": {"provider": "  "}}),
            ("model bool", {"planning": {"model": True}}),
            ("model empty", {"planning": {"model": ""}}),
            ("mode int", {"planning": {"mode": 42}}),
            ("mode blank", {"planning": {"mode": "   "}}),
            ("timeout_sec True", {"planning": {"timeout_sec": True}}),
            ("timeout_sec False", {"planning": {"timeout_sec": False}}),
            ("timeout_sec zero", {"planning": {"timeout_sec": 0}}),
            ("timeout_sec negative", {"planning": {"timeout_sec": -1}}),
            ("timeout_sec str", {"planning": {"timeout_sec": "60"}}),
        ]
        for label, overrides in invalid_overrides:
            with self.subTest(case=label), self.assertRaises(ValueError):
                RunnerConfig.from_dict({"stage_overrides": overrides})

    def test_csr_auto_resolve_model_defaults_roundtrip_and_validation(self) -> None:
        self.assertIs(RepoConfig(name="demo", root="/tmp/demo").csr_auto_resolve, True)
        self.assertIs(
            RepoConfig.from_dict({"name": "demo", "root": "/tmp/demo"}).csr_auto_resolve,
            True,
        )

        repo_false = RepoConfig(name="demo", root="/tmp/demo", csr_auto_resolve=False)
        restored_repo = RepoConfig.from_dict(json.loads(json.dumps(repo_false.to_dict())))
        self.assertIs(restored_repo.csr_auto_resolve, False)

        for bad in ("true", "false", 1, 0, None):
            with self.subTest(repo_bad=bad), self.assertRaises(ValueError):
                RepoConfig.from_dict({"name": "demo", "root": "/tmp/demo", "csr_auto_resolve": bad})

        self.assertIsNone(IntakeOverrides().csr_auto_resolve)
        self.assertIsNone(IntakeOverrides.from_dict({}).csr_auto_resolve)

        for flag in (False, True):
            with self.subTest(override_flag=flag):
                spec = self._sample_intake()
                spec.overrides = IntakeOverrides(
                    provider="codex",
                    merge_method="squash",
                    csr_auto_resolve=flag,
                )
                encoded = json.dumps(spec.to_dict(), ensure_ascii=False)
                restored_spec = IntakeSpec.from_dict(json.loads(encoded))
                self.assertEqual(restored_spec, spec)
                self.assertIs(restored_spec.overrides.csr_auto_resolve, flag)

        for bad in ("false", 0, 1):
            with self.subTest(intake_bad=bad):
                payload = self._sample_intake().to_dict()
                payload["overrides"]["csr_auto_resolve"] = bad
                with self.assertRaises(ValueError):
                    IntakeSpec.from_dict(payload)

                bad_direct = self._sample_intake()
                bad_any: Any = bad
                bad_direct.overrides = IntakeOverrides(csr_auto_resolve=bad_any)
                with self.assertRaises(ValueError):
                    bad_direct.validate()

    def test_paseo_notify_models_and_legacy_state_compat(self) -> None:
        self.assertEqual(
            VALID_PASEO_NOTIFY_EVENTS,
            frozenset({"WAITING_HUMAN", "ESCALATED", "MERGED", "PR_OPENED"}),
        )
        self.assertEqual(
            RepoConfig(name="demo", root="/tmp/demo").paseo_notify_events,
            ["WAITING_HUMAN", "ESCALATED", "MERGED"],
        )

        state = RunState(run_id="r1", repo_name="demo", caller_agent_id="agt-123")
        encoded = json.loads(json.dumps(state.to_dict()))
        restored = RunState.from_dict(encoded)
        self.assertEqual(restored.caller_agent_id, "agt-123")

        legacy = RunState.from_dict({"run_id": "r1", "repo_name": "demo"})
        self.assertIsNone(legacy.caller_agent_id)


if __name__ == "__main__":
    unittest.main()
