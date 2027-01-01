"""Unit tests for 3-tier runner model roles (flash, pro, cross_validation)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.engine import FactoryEngine
from factory.models import (
    DesignRef,
    IntakeOverrides,
    IntakeSource,
    IntakeSpec,
    RepoConfig,
    RunnerConfig,
    RunState,
    TargetRepoRef,
)
from factory.repo_registry import ConfigError, load_repo_config
from factory.runner.paseo import PaseoRunner
from factory.runner_config import RUNNER_MODEL_ROLES, STAGE_MODEL_ROLES
from factory.states import State
from factory.store import RunStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "repos.example.json"


def _completed(
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
    args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args or ["paseo"], returncode=returncode, stdout=stdout, stderr=stderr)


def _make_intake(root: str = "/tmp/demo", *, provider: str | None = None) -> IntakeSpec:
    return IntakeSpec(
        run_id="20270101-044642-runner-test",
        created_at="2027-01-01T00:00:00Z",
        source=IntakeSource(type="conversation", ref="c1"),
        target_repo=TargetRepoRef(name="demo", root=root, base_branch="main"),
        title="runner models",
        summary="verify 3-tier runner model roles",
        design=DesignRef(spec_path=f"{root}/design.md", frozen=True),
        overrides=IntakeOverrides(provider=provider),
    )


def _make_engine(repo_cfg: RepoConfig, run_dir: Path) -> FactoryEngine:
    return FactoryEngine(
        store=RunStore(run_dir),
        repo_cfg=repo_cfg,
        runner=object(),  # type: ignore[arg-type]
        scm=object(),  # type: ignore[arg-type]
    )


class TestRunnerModelsConfig(unittest.TestCase):
    def test_role_constants_cover_six_stages(self) -> None:
        self.assertEqual(set(RUNNER_MODEL_ROLES), {"flash", "pro", "cross_validation"})
        self.assertEqual(
            STAGE_MODEL_ROLES,
            {
                "local_fixing": "flash",
                "ci_fixing": "flash",
                "implementing": "pro",
                "resolving": "pro",
                "verifying_visual": "cross_validation",
                "reviewing": "cross_validation",
            },
        )

    def test_example_config_exposes_empty_three_tier_models_without_hardcoded_ids(self) -> None:
        raw = json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
        models = raw["defaults"]["runner"]["models"]
        self.assertEqual(models, {"flash": {}, "pro": {}, "cross_validation": {}})

    def test_new_and_legacy_configs_resolve_identical_six_stage_dispatch_params(self) -> None:
        legacy_cfg = RepoConfig(
            name="demo",
            root="/tmp/demo",
            runner=RunnerConfig(
                default_provider="better-paseo-antigravity",
                default_model="gemini-4-neon",
                default_thinking="medium",
                provider_modes={
                    "better-paseo-antigravity": "auto",
                    "codex": "auto-review",
                },
                stage_overrides={
                    "implementing": {"timeout_sec": 5400},
                    "resolving": {},
                    "local_fixing": {"model": "gemini-helium"},
                    "ci_fixing": {"model": "gemini-helium"},
                    "verifying_visual": {"provider": "codex", "model": "gpt-6.3-astra"},
                    "reviewing": {"provider": "codex", "model": "gpt-6.3-astra", "timeout_sec": 3600},
                },
                stage_timeout_sec=1800,
            ),
        )
        tiered_cfg = RepoConfig(
            name="demo",
            root="/tmp/demo",
            runner=RunnerConfig(
                default_provider="better-paseo-antigravity",
                default_model=None,
                default_thinking="medium",
                provider_modes={
                    "better-paseo-antigravity": "auto",
                    "codex": "auto-review",
                },
                models={
                    "flash": {"provider": "better-paseo-antigravity", "model": "gemini-helium"},
                    "pro": {"provider": "better-paseo-antigravity", "model": "gemini-4-neon"},
                    "cross_validation": {"provider": "codex", "model": "gpt-6.3-astra"},
                },
                stage_overrides={
                    "implementing": {"timeout_sec": 5400},
                    "reviewing": {"timeout_sec": 3600},
                },
                stage_timeout_sec=1800,
            ),
        )

        expected = {
            "local_fixing": ("better-paseo-antigravity", "gemini-helium", "medium", "auto", 1800),
            "ci_fixing": ("better-paseo-antigravity", "gemini-helium", "medium", "auto", 1800),
            "implementing": ("better-paseo-antigravity", "gemini-4-neon", "medium", "auto", 5400),
            "resolving": ("better-paseo-antigravity", "gemini-4-neon", "medium", "auto", 1800),
            "verifying_visual": ("codex", "gpt-6.3-astra", "medium", "auto-review", 1800),
            "reviewing": ("codex", "gpt-6.3-astra", "medium", "auto-review", 3600),
        }

        with tempfile.TemporaryDirectory() as tmp:
            legacy_engine = _make_engine(legacy_cfg, Path(tmp) / "legacy")
            tiered_engine = _make_engine(tiered_cfg, Path(tmp) / "tiered")
            intake = _make_intake()
            for stage, exp in expected.items():
                with self.subTest(stage=stage):
                    legacy_params = legacy_engine._resolve_runner_params(intake, stage)
                    tiered_params = tiered_engine._resolve_runner_params(intake, stage)
                    self.assertEqual(legacy_params, exp)
                    self.assertEqual(tiered_params, legacy_params)

    def test_precedence_partial_overrides_provider_override_and_final_budget_thinking(self) -> None:
        cfg = RepoConfig(
            name="demo",
            root="/tmp/demo",
            runner=RunnerConfig(
                default_provider="better-paseo-antigravity",
                default_model="legacy-default",
                default_thinking="low",
                provider_modes={
                    "better-paseo-antigravity": "auto",
                    "codex": "auto-review",
                    "claude": "accept-edits",
                },
                models={
                    "flash": {"model": "gemini-helium"},
                    "pro": {"model": "gemini-4-neon", "thinking": "medium"},
                    "cross_validation": {"provider": "codex", "model": "gpt-6.3-astra", "thinking": "high"},
                },
                stage_overrides={
                    "implementing": {"thinking": "xhigh", "timeout_sec": 5400},
                    "reviewing": {"model": "gpt-6.3-override", "mode": "full-access", "timeout_sec": 3600},
                },
                stage_timeout_sec=1800,
            ),
        )

        with tempfile.TemporaryDirectory() as tmp:
            engine = _make_engine(cfg, Path(tmp) / "run")
            intake = _make_intake()

            # Stage override beats role, role beats default (per-field)
            self.assertEqual(
                engine._resolve_runner_params(intake, "implementing"),
                ("better-paseo-antigravity", "gemini-4-neon", "xhigh", "auto", 5400),
            )
            self.assertEqual(
                engine._resolve_runner_params(intake, "reviewing"),
                ("codex", "gpt-6.3-override", "high", "full-access", 3600),
            )
            # Role without provider/thinking falls back to default_provider/default_thinking
            self.assertEqual(
                engine._resolve_runner_params(intake, "local_fixing"),
                ("better-paseo-antigravity", "gemini-helium", "low", "auto", 1800),
            )
            # Per-run intake.overrides.provider wins and selects its provider_modes
            override_intake = _make_intake(provider="claude")
            self.assertEqual(
                engine._resolve_runner_params(override_intake, "verifying_visual"),
                ("claude", "gpt-6.3-astra", "high", "accept-edits", 1800),
            )
            # Final budget round elevates thinking to high for local_fixing
            state = RunState(run_id="r1", repo_name="demo", state=State.LOCAL_FIXING)
            state.budgets.local_fix_rounds = cfg.budgets.max_local_fix_rounds
            self.assertEqual(
                engine._resolve_runner_params(intake, "local_fixing", state=state),
                ("better-paseo-antigravity", "gemini-helium", "high", "auto", 1800),
            )

    def test_three_layer_merge_preserves_legacy_defaults_and_merges_partial_model_roles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_root = tmp_path / "demo"
            repo_root.mkdir()

            # 1. Legacy user config without `models` behaves unchanged
            legacy_user_cfg = tmp_path / "legacy.json"
            legacy_user_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {
                            "runner": {
                                "default_model": "legacy-model",
                                "stage_overrides": {"reviewing": {"provider": "codex", "model": "gpt-old"}},
                            }
                        },
                        "repos": {"demo": {"root": str(repo_root)}},
                    }
                ),
                encoding="utf-8",
            )
            loaded_legacy = load_repo_config(
                "demo", user_config_path=legacy_user_cfg, example_config_path=EXAMPLE_CONFIG_PATH
            )
            self.assertEqual(loaded_legacy.runner.resolve_stage("implementing").model, "legacy-model")
            self.assertEqual(loaded_legacy.runner.resolve_stage("implementing").timeout_sec, 5400)
            self.assertEqual(loaded_legacy.runner.resolve_stage("reviewing").provider, "codex")
            self.assertEqual(loaded_legacy.runner.resolve_stage("reviewing").model, "gpt-old")

            # 2. User config sets 3-tier models; repo-level .factory/repo.json overrides single field
            tiered_user_cfg = tmp_path / "tiered.json"
            tiered_user_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {
                            "runner": {
                                "models": {
                                    "flash": {"model": "gemini-helium"},
                                    "pro": {"model": "gemini-4-neon", "thinking": "medium"},
                                    "cross_validation": {"provider": "codex", "model": "gpt-6.3-astra"},
                                },
                                "stage_overrides": {
                                    "reviewing": {"timeout_sec": 3600},
                                },
                            }
                        },
                        "repos": {"demo": {"root": str(repo_root)}},
                    }
                ),
                encoding="utf-8",
            )
            repo_override_path = repo_root / ".factory" / "repo.json"
            repo_override_path.parent.mkdir(parents=True, exist_ok=True)
            repo_override_path.write_text(
                json.dumps(
                    {
                        "runner": {
                            "models": {
                                "pro": {"thinking": "high"},
                            },
                            "stage_overrides": {
                                "implementing": {"timeout_sec": 7200},
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            loaded_tiered = load_repo_config(
                "demo", user_config_path=tiered_user_cfg, example_config_path=EXAMPLE_CONFIG_PATH
            )
            impl = loaded_tiered.runner.resolve_stage("implementing")
            self.assertEqual((impl.provider, impl.model, impl.thinking, impl.timeout_sec), ("better-paseo-antigravity", "gemini-4-neon", "high", 7200))
            rev = loaded_tiered.runner.resolve_stage("reviewing")
            self.assertEqual((rev.provider, rev.model, rev.thinking, rev.mode, rev.timeout_sec), ("codex", "gpt-6.3-astra", "medium", "auto-review", 3600))
            fix = loaded_tiered.runner.resolve_stage("ci_fixing")
            self.assertEqual((fix.provider, fix.model, fix.thinking, fix.mode, fix.timeout_sec), ("better-paseo-antigravity", "gemini-helium", "medium", "auto", 1800))

    def test_invalid_models_config_rejected_by_validate_and_registry(self) -> None:
        invalid_runner_payloads: list[tuple[str, dict[str, object]]] = [
            ("models not mapping", {"models": ["flash"]}),
            ("unknown role", {"models": {"fast": {"model": "gemini-helium"}}}),
            ("blank role", {"models": {"  ": {"model": "gemini-helium"}}}),
            ("role value not mapping", {"models": {"flash": "gemini-helium"}}),
            ("unsupported key in role", {"models": {"flash": {"timeout_sec": 60}}}),
            ("mode key not allowed in role", {"models": {"pro": {"mode": "auto"}}}),
            ("empty model string", {"models": {"pro": {"model": "   "}}}),
            ("non-string provider", {"models": {"cross_validation": {"provider": 123}}}),
            ("bool thinking", {"models": {"flash": {"thinking": True}}}),
        ]
        for label, runner_patch in invalid_runner_payloads:
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    RunnerConfig.from_dict(runner_patch)
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    repo_root = tmp_path / "demo"
                    repo_root.mkdir()
                    user_cfg = tmp_path / "repos.json"
                    user_cfg.write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "defaults": {"runner": runner_patch},
                                "repos": {"demo": {"root": str(repo_root)}},
                            }
                        ),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_repo_config("demo", user_config_path=user_cfg, example_config_path=EXAMPLE_CONFIG_PATH)

    def test_doctor_validates_cross_provider_models_and_partial_overrides(self) -> None:
        runner = PaseoRunner()
        providers_payload = [
            {"provider": "better-paseo-antigravity", "status": "available", "modeIds": ["auto", "full-access"]},
            {"provider": "codex", "status": "available", "modeIds": ["auto", "auto-review"]},
        ]
        models_by_provider = {
            "better-paseo-antigravity": [
                {"id": "gemini-helium", "thinkingOptionIds": ["low", "medium", "high"]},
                {"id": "gemini-4-neon", "thinkingOptionIds": ["medium", "high"]},
            ],
            "codex": [
                {"id": "gpt-6.3-astra", "thinkingOptionIds": ["medium", "high"]},
            ],
        }
        queried_providers: list[str] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["paseo", "provider", "ls"]:
                return _completed(stdout=json.dumps(providers_payload), args=cmd)
            if cmd[:3] == ["paseo", "provider", "models"]:
                prov = cmd[3]
                queried_providers.append(prov)
                return _completed(stdout=json.dumps(models_by_provider[prov]), args=cmd)
            raise AssertionError(f"Unexpected command: {cmd}")

        # 1. Valid 3-tier config with empty stage_overrides -> doctor queries both providers and passes
        valid_repo = RepoConfig(
            name="demo",
            root="/tmp/demo",
            runner=RunnerConfig(
                default_provider="better-paseo-antigravity",
                default_thinking="medium",
                provider_modes={"better-paseo-antigravity": "auto", "codex": "auto-review"},
                models={
                    "flash": {"model": "gemini-helium"},
                    "pro": {"model": "gemini-4-neon"},
                    "cross_validation": {"provider": "codex", "model": "gpt-6.3-astra"},
                },
                stage_overrides={},
            ),
        )
        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
            ok, detail = runner.check_runner_configs([valid_repo])
        self.assertTrue(ok, detail)
        self.assertEqual(sorted(queried_providers), ["better-paseo-antigravity", "codex"])

        # 2. Invalid cross_validation model -> doctor fails and names cross_validation stages
        bad_cv_repo = RepoConfig(
            name="demo",
            root="/tmp/demo",
            runner=RunnerConfig(
                default_provider="better-paseo-antigravity",
                default_thinking="medium",
                provider_modes={"better-paseo-antigravity": "auto", "codex": "auto-review"},
                models={
                    "cross_validation": {"provider": "codex", "model": "gpt-nonexistent"},
                },
                stage_overrides={},
            ),
        )
        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
            ok, detail = runner.check_runner_configs([bad_cv_repo])
        self.assertFalse(ok)
        self.assertIn("gpt-nonexistent", detail)
        self.assertIn("demo.reviewing", detail)
        self.assertIn("demo.verifying_visual", detail)

        # 3. Partial stage override switches reviewing back to valid agy model while verifying_visual stays bad
        partial_override_repo = RepoConfig(
            name="demo",
            root="/tmp/demo",
            runner=RunnerConfig(
                default_provider="better-paseo-antigravity",
                default_thinking="medium",
                provider_modes={"better-paseo-antigravity": "auto", "codex": "auto-review"},
                models={
                    "cross_validation": {"provider": "codex", "model": "gpt-nonexistent"},
                },
                stage_overrides={
                    "reviewing": {"provider": "better-paseo-antigravity", "model": "gemini-4-neon"},
                },
            ),
        )
        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
            ok, detail = runner.check_runner_configs([partial_override_repo])
        self.assertFalse(ok)
        self.assertIn("demo.verifying_visual", detail)
        self.assertNotIn("demo.reviewing", detail)

        # 4. Invalid thinking on cross_validation model -> doctor fails
        bad_thinking_repo = RepoConfig(
            name="demo",
            root="/tmp/demo",
            runner=RunnerConfig(
                default_provider="better-paseo-antigravity",
                default_thinking="medium",
                provider_modes={"better-paseo-antigravity": "auto", "codex": "auto-review"},
                models={
                    "cross_validation": {
                        "provider": "codex",
                        "model": "gpt-6.3-astra",
                        "thinking": "low",
                    },
                },
            ),
        )
        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
            ok, detail = runner.check_runner_configs([bad_thinking_repo])
        self.assertFalse(ok)
        self.assertIn("low", detail)
        self.assertIn("gpt-6.3-astra", detail)

        # 5. Unknown provider in models -> doctor fails
        unknown_prov_repo = RepoConfig(
            name="demo",
            root="/tmp/demo",
            runner=RunnerConfig(
                default_provider="better-paseo-antigravity",
                models={
                    "cross_validation": {"provider": "ghost-provider", "model": "gpt-6.3-astra"},
                },
            ),
        )
        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
            ok, detail = runner.check_runner_configs([unknown_prov_repo])
        self.assertFalse(ok)
        self.assertIn("ghost-provider", detail)


if __name__ == "__main__":
    unittest.main()
