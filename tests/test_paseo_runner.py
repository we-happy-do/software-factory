"""Unit tests for L3 PaseoRunner and runner factory registry (100% mocked subprocess)."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import patch

from factory.models import AgentLaunchSpec, AgentStatus, RepoConfig, RunnerConfig
from factory.runner import (
    create_runner,
    register_runner,
    unregister_runner,
)
from factory.runner.base import AgentRunner, RunnerError
from factory.runner.paseo import PaseoRunner
from factory.runner.paseo_helpers import (
    build_paseo_launch_env,
    extract_paseo_error_info,
    is_retryable_launch_failure,
    normalize_launch_retry_params,
    provider_launch_lock_filename,
)


def _completed(
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
    args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=args or ["paseo"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


class TestPaseoRunner(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env_patcher = patch.dict(os.environ, {"FACTORY_PASEO_LOCK_DIR": tmp.name})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def test_inspect_rejects_ambiguous_or_warned_evidence(self) -> None:
        runner = PaseoRunner()
        for raw in (
            '{"id":"agt-1","status":"running","status":"idle"}',
            '{"id":"agt-1","status":"idle","labels":{"run":"other","run":"mine"}}',
            '{"id":"agt-1","status":"idle","warnings":["incomplete"]}',
        ):
            with (
                self.subTest(raw=raw),
                patch("factory.runner.paseo.subprocess.run", return_value=_completed(stdout=raw)),
                self.assertRaises(RunnerError),
            ):
                runner.inspect("agt-1")

    def test_bound_launch_uses_workspace_and_origin(self) -> None:
        runner = PaseoRunner(host="remote", home="/home/test")
        spec = AgentLaunchSpec("/wt", "-prompt", "stage", "codex", workspace_id="W", origin_agent_id="origin")
        with (
            patch.dict(os.environ, {"PASEO_WORKSPACE_ID": "other"}),
            patch("factory.runner.paseo.subprocess.run", return_value=_completed('{"id":"new"}')) as run,
        ):
            self.assertEqual(runner.launch(spec), "new")
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--workspace")+1], "W")
        self.assertNotIn("--cwd", args)
        self.assertNotIn("--new-workspace", args)
        self.assertEqual(args[-6:], ["--host", "remote", "--home", "/home/test", "--", "-prompt"])
        self.assertNotIn("PASEO_WORKSPACE_ID", run.call_args.kwargs["env"])
        self.assertEqual(run.call_args.kwargs["env"]["PASEO_AGENT_ID"], "origin")

    def test_paseo_launch_constructs_flags_and_parses_agent_id(self) -> None:
        runner = PaseoRunner()
        spec = AgentLaunchSpec(
            cwd="/tmp/worktree-1",
            prompt="- follow the plan carefully",
            title="[factory:traceboard] planning r1",
            provider="better-paseo-antigravity",
            model="claude-sonnet-4",
            thinking="medium",
            mode="auto",
            labels={"factory_stage": "planning", "factory_run": "run-001"},
            timeout_sec=1800,
        )

        shapes = [
            {"id": "agt-direct-1"},
            {"agentId": "agt-camel-2"},
            {"agent": {"id": "agt-nested-3"}},
            {"data": {"agentId": "agt-data-4"}},
        ]
        for expected_id, payload in zip(
            ["agt-direct-1", "agt-camel-2", "agt-nested-3", "agt-data-4"],
            shapes,
            strict=True,
        ):
            with (
                self.subTest(expected_id=expected_id),
                patch(
                    "factory.runner.paseo.subprocess.run",
                    return_value=_completed(stdout=json.dumps(payload)),
                ) as mock_run,
            ):
                agent_id = runner.launch(spec)
                self.assertEqual(agent_id, expected_id)
                cmd = mock_run.call_args.args[0]
                self.assertEqual(
                    cmd,
                    [
                        "paseo",
                        "run",
                        "--no-wait",
                        "--provider",
                        "better-paseo-antigravity",
                        "--model",
                        "claude-sonnet-4",
                        "--thinking",
                        "medium",
                        "--mode",
                        "auto",
                        "--cwd",
                        "/tmp/worktree-1",
                        "--title",
                        "[factory:traceboard] planning r1",
                        "--label",
                        "factory_run=run-001",
                        "--label",
                        "factory_stage=planning",
                        "--json",
                        "--",
                        "- follow the plan carefully",
                    ],
                )

    def test_paseo_launch_omits_optional_model_and_mode(self) -> None:
        runner = PaseoRunner()
        spec = AgentLaunchSpec(
            cwd="/tmp/worktree-2",
            prompt="implement task",
            title="impl",
            provider="codex",
        )
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(stdout=json.dumps({"id": "agt-9"})),
        ) as mock_run:
            self.assertEqual(runner.launch(spec), "agt-9")
            cmd = mock_run.call_args.args[0]
            self.assertNotIn("--model", cmd)
            self.assertNotIn("--thinking", cmd)
            self.assertNotIn("--mode", cmd)
            self.assertNotIn("--label", cmd)

    def test_paseo_daemon_unreachable_or_malformed_json_raises_runner_error(self) -> None:
        runner = PaseoRunner()
        spec = AgentLaunchSpec(
            cwd="/tmp/wt",
            prompt="hello",
            title="t",
            provider="codex",
        )

        # 1. Non-zero exit (daemon down)
        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                return_value=_completed(stderr="ECONNREFUSED 127.0.0.1:6767", returncode=1),
            ),
            self.assertRaises(RunnerError) as ctx_rc,
        ):
            runner.launch(spec)
        self.assertEqual(ctx_rc.exception.code, "RUNNER_UNAVAILABLE")

        # 2. Binary missing
        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                side_effect=FileNotFoundError("paseo"),
            ),
            self.assertRaises(RunnerError) as ctx_missing,
        ):
            runner.launch(spec)
        self.assertEqual(ctx_missing.exception.code, "RUNNER_UNAVAILABLE")

        # 3. Garbage non-JSON stdout
        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                return_value=_completed(stdout="not-valid-json{{{"),
            ),
            self.assertRaises(RunnerError) as ctx_json,
        ):
            runner.launch(spec)
        self.assertEqual(ctx_json.exception.code, "RUNNER_UNAVAILABLE")

        # 4. Valid JSON but missing agent id
        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                return_value=_completed(stdout=json.dumps({"ok": True})),
            ),
            self.assertRaises(RunnerError) as ctx_no_id,
        ):
            runner.launch(spec)
        self.assertEqual(ctx_no_id.exception.code, "RUNNER_UNAVAILABLE")

    def test_paseo_wait_timeout_and_stop_logs(self) -> None:
        runner = PaseoRunner()

        # Normal idle completion
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(
                stdout=json.dumps({"id": "agt-1", "status": "idle", "exitCode": 0})
            ),
        ) as mock_wait:
            status = runner.wait("agt-1", 600)
            self.assertEqual(status.agent_id, "agt-1")
            self.assertEqual(status.status, "idle")
            self.assertEqual(status.exit_code, 0)
            self.assertEqual(
                mock_wait.call_args.args[0],
                ["paseo", "wait", "agt-1", "--timeout", "600", "--json"],
            )

        # Subprocess TimeoutExpired -> AgentStatus(status="timeout")
        with patch(
            "factory.runner.paseo.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["paseo", "wait"], timeout=30),
        ):
            status = runner.wait("agt-1", 30)
            self.assertEqual(status.agent_id, "agt-1")
            self.assertEqual(status.status, "timeout")
            self.assertIsNone(status.exit_code)

        # Paseo CLI timeout JSON exit -> AgentStatus(status="timeout")
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(
                stdout=json.dumps({"id": "agt-1", "timedOut": True}),
                returncode=1,
            ),
        ):
            status = runner.wait("agt-1", 30)
            self.assertEqual(status.status, "timeout")

        # Paseo CLI non-zero connection error -> RunnerError
        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                return_value=_completed(stderr="connect ECONNREFUSED", returncode=1),
            ),
            self.assertRaises(RunnerError) as ctx_err,
        ):
            runner.wait("agt-1", 30)
        self.assertEqual(ctx_err.exception.code, "RUNNER_UNAVAILABLE")

        # inspect
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(stdout=json.dumps({"agent": {"id": "agt-1", "state": "running"}})),
        ) as mock_inspect:
            inspected = runner.inspect("agt-1")
            self.assertEqual(inspected.status, "running")
            self.assertEqual(mock_inspect.call_args.args[0], ["paseo", "inspect", "agt-1", "--json"])

        # logs
        log_payload = [{"type": "text", "text": "line 1"}, {"type": "error", "message": "boom"}]
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(stdout=json.dumps(log_payload)),
        ) as mock_logs:
            log_text = runner.logs("agt-1", tail=40)
            self.assertIn("line 1", log_text)
            self.assertIn("boom", log_text)
            self.assertEqual(
                mock_logs.call_args.args[0],
                ["paseo", "logs", "agt-1", "--tail", "40", "--json"],
            )

        # stop & archive
        with patch("factory.runner.paseo.subprocess.run", return_value=_completed()) as mock_stop:
            runner.stop("agt-1")
            self.assertEqual(mock_stop.call_args.args[0], ["paseo", "stop", "agt-1"])

        with patch("factory.runner.paseo.subprocess.run", return_value=_completed()) as mock_archive:
            runner.archive("agt-1")
            self.assertEqual(mock_archive.call_args.args[0], ["paseo", "archive", "agt-1"])

    def test_paseo_check_daemon_health(self) -> None:
        runner = PaseoRunner()
        healthy_json = json.dumps(
            {
                "localDaemon": "running",
                "connectedDaemon": "reachable",
                "listen": "127.0.0.1:6767",
                "providers": [{"provider": "codex", "available": True}],
            }
        )
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(stdout=healthy_json),
        ):
            ok, msg = runner.check_daemon_health()
            self.assertTrue(ok)
            self.assertIn("running", msg)

        # Remote daemon (--host) with localDaemon=stopped but connectedDaemon=reachable is healthy
        remote_json = json.dumps(
            {
                "localDaemon": "stopped",
                "connectedDaemon": "reachable",
                "listen": "10.0.0.5:6767",
                "providers": [{"provider": "codex", "available": True}],
            }
        )
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(stdout=remote_json),
        ):
            ok, msg = PaseoRunner(host="10.0.0.5:6767").check_daemon_health()
            self.assertTrue(ok)
            self.assertIn("reachable", msg)

        stopped_json = json.dumps({"localDaemon": "stopped", "connectedDaemon": "unreachable"})
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(stdout=stopped_json),
        ):
            ok, msg = runner.check_daemon_health()
            self.assertFalse(ok)
            self.assertIn("stopped", msg)

        with patch(
            "factory.runner.paseo.subprocess.run",
            side_effect=FileNotFoundError("paseo"),
        ):
            ok, msg = runner.check_daemon_health()
            self.assertFalse(ok)
            self.assertIn("not found", msg)

    def test_runner_factory_and_protocol_conformance(self) -> None:
        runner = create_runner("paseo")
        self.assertIsInstance(runner, PaseoRunner)
        self.assertIsInstance(runner, AgentRunner)

        class _StubRunner:
            def launch(self, spec: AgentLaunchSpec) -> str:
                return "stub-1"

            def wait(self, agent_id: str, timeout_sec: int) -> AgentStatus:
                return AgentStatus(agent_id=agent_id, status="idle", exit_code=0)

            def inspect(self, agent_id: str) -> AgentStatus:
                return AgentStatus(agent_id=agent_id, status="idle", exit_code=0)

            def logs(self, agent_id: str, tail: int = 40) -> str:
                return ""

            def stop(self, agent_id: str) -> None:
                return None

            def archive(self, agent_id: str) -> None:
                return None

        register_runner("stub_test", lambda **_: _StubRunner())
        try:
            stub = create_runner("stub_test")
            self.assertIsInstance(stub, AgentRunner)
            self.assertEqual(stub.logs("x"), "")
        finally:
            unregister_runner("stub_test")

        with self.assertRaises(RunnerError) as ctx:
            create_runner("nonexistent_runner")
        self.assertEqual(ctx.exception.code, "UNSUPPORTED_RUNNER")

    def test_runner_config_default_and_stage_override_thinking(self) -> None:
        from factory.engine import FactoryEngine
        from factory.models import (
            DesignRef,
            IntakeSource,
            IntakeSpec,
            RepoConfig,
            RunnerConfig,
            TargetRepoRef,
        )

        repo_cfg = RepoConfig(
            name="demo",
            root="/tmp/demo",
            runner=RunnerConfig(
                default_provider="better-paseo-antigravity",
                default_thinking="medium",
                provider_modes={"better-paseo-antigravity": "auto"},
                stage_overrides={"planning": {"thinking": "high"}},
            ),
        )
        intake = IntakeSpec(
            run_id="run-thinking-1",
            created_at="2026-12-28T00:00:00Z",
            source=IntakeSource(type="conversation"),
            target_repo=TargetRepoRef(name="demo", root="/tmp/demo"),
            title="t",
            summary="s",
            design=DesignRef(spec_path="/tmp/design.md", frozen=True),
        )
        engine = FactoryEngine.__new__(FactoryEngine)
        engine.repo_cfg = repo_cfg

        _, _, impl_thinking, impl_mode, _ = engine._resolve_runner_params(intake, "implementing")
        self.assertEqual(impl_thinking, "medium")
        self.assertEqual(impl_mode, "auto")

        _, _, plan_thinking, _, _ = engine._resolve_runner_params(intake, "planning")
        self.assertEqual(plan_thinking, "high")

    def test_check_runner_configs_valid_and_caches_models_call(self) -> None:
        runner = PaseoRunner()
        providers_payload = [
            {
                "provider": "codex",
                "status": "available",
                "defaultMode": "auto-review",
                "modes": "Default Permissions, Auto-review, Full Access",
            },
            {
                "provider": "better-paseo-antigravity",
                "status": "available",
                "defaultMode": "default",
                "modes": "Default, Accept edits, Auto, Plan, Full access",
            },
            {"provider": "claude", "status": "available", "modes": ["auto", "plan"]},
        ]
        models_payload = [
            {"id": "gpt-5.4", "model": "GPT 5.4", "thinkingOptionIds": ["low", "medium", "high"]},
        ]
        repo_a = RepoConfig(
            name="repo-a",
            root="/tmp/repo-a",
            runner=RunnerConfig(
                default_provider="codex",
                default_model="gpt-5.4",
                default_thinking="medium",
                provider_modes={
                    "codex": "auto-review",
                    "better-paseo-antigravity": "accept-edits",
                    "claude": "auto",
                },
                stage_overrides={
                    "planning": {"thinking": "high", "mode": "auto"},
                    "implementing": {"mode": "full-access"},
                },
            ),
        )
        repo_b = RepoConfig(
            name="repo-b",
            root="/tmp/repo-b",
            runner=RunnerConfig(
                default_provider="codex",
                default_thinking="low",
                provider_modes={"codex": "full-access"},
            ),
        )

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd[:3] == ["paseo", "provider", "ls"]:
                return _completed(stdout=json.dumps(providers_payload), args=cmd)
            if cmd[:4] == ["paseo", "provider", "models", "codex"]:
                return _completed(stdout=json.dumps(models_payload), args=cmd)
            raise AssertionError(f"Unexpected command: {cmd}")

        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
            ok, detail = runner.check_runner_configs([repo_a, repo_b])

        self.assertTrue(ok, detail)
        models_calls = [c for c in calls if c[:3] == ["paseo", "provider", "models"]]
        self.assertEqual(len(models_calls), 1)
        self.assertEqual(models_calls[0], ["paseo", "provider", "models", "codex", "--json"])

    def test_check_runner_configs_rejects_unavailable_or_unknown_provider(self) -> None:
        runner = PaseoRunner()
        providers_payload = [
            {"provider": "codex", "status": "unavailable", "modes": "Full Access"},
        ]
        repo_unknown = RepoConfig(
            name="repo-unknown",
            root="/tmp/repo-unknown",
            runner=RunnerConfig(default_provider="ghost-provider"),
        )
        repo_unavail = RepoConfig(
            name="repo-unavail",
            root="/tmp/repo-unavail",
            runner=RunnerConfig(
                default_provider="codex",
                stage_overrides={"planning": {"provider": "codex"}},
            ),
        )

        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(stdout=json.dumps(providers_payload)),
        ):
            ok, detail = runner.check_runner_configs([repo_unknown, repo_unavail])

        self.assertFalse(ok)
        self.assertIn("ghost-provider", detail)
        self.assertIn("codex", detail)

    def test_check_runner_configs_rejects_invalid_effective_and_provider_modes(self) -> None:
        runner = PaseoRunner()
        providers_payload = [
            {
                "provider": "codex",
                "status": "available",
                "defaultMode": "auto-review",
                "modes": "Default Permissions, Auto-review, Full Access",
            },
            {"provider": "claude", "status": "available", "modes": ["auto", "plan"]},
        ]
        models_payload = [{"id": "gpt-5.4", "model": "GPT 5.4", "thinkingOptionIds": ["medium"]}]
        repo = RepoConfig(
            name="demo",
            root="/tmp/demo",
            runner=RunnerConfig(
                default_provider="codex",
                provider_modes={"codex": "auto-review", "claude": "stale-mode"},
                stage_overrides={"planning": {"mode": "bad-stage-mode"}},
            ),
        )

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["paseo", "provider", "ls"]:
                return _completed(stdout=json.dumps(providers_payload), args=cmd)
            if cmd[:4] == ["paseo", "provider", "models", "codex"]:
                return _completed(stdout=json.dumps(models_payload), args=cmd)
            raise AssertionError(f"Unexpected command: {cmd}")

        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
            ok, detail = runner.check_runner_configs([repo])

        self.assertFalse(ok)
        self.assertIn("bad-stage-mode", detail)
        self.assertIn("stale-mode", detail)
        self.assertIn("available mode IDs: auto, auto-review, full-access", detail)

    def test_check_runner_configs_rejects_display_labels_wrong_case_and_empty_mode_providers(self) -> None:
        runner = PaseoRunner()
        providers_payload = [
            {
                "provider": "codex",
                "status": "available",
                "defaultMode": "auto-review",
                "modes": "Default Permissions, Auto-review, Full Access",
            },
            {
                "provider": "better-paseo-antigravity",
                "status": "available",
                "defaultMode": "default",
                "modes": "Default, Accept edits, Auto, Plan, Full access",
            },
            {
                "provider": "pi",
                "status": "available",
                "defaultMode": "default",
                "modes": "",
            },
            {
                "provider": "structured-prov",
                "status": "available",
                "modeIds": ["strict-id", "plan"],
                "modes": "Strict Label, Plan",
            },
            {
                "provider": "obj-modes-prov",
                "status": "available",
                "modes": [{"id": "auto-review", "label": "Auto-review"}],
            },
            {
                "provider": "list-labels-prov",
                "status": "available",
                "modes": ["Default", "Accept edits", "Full access"],
            },
            {
                "provider": "uri-modes-prov",
                "status": "available",
                "modes": "https://agentclientprotocol.com/protocol/session-modes#agent",
            },
            {
                "provider": "unknown-modes-prov",
                "status": "available",
            },
        ]
        models_payload = [{"id": "m1", "thinkingOptionIds": ["medium"]}]

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["paseo", "provider", "ls"]:
                return _completed(stdout=json.dumps(providers_payload), args=cmd)
            if cmd[:3] == ["paseo", "provider", "models"]:
                return _completed(stdout=json.dumps(models_payload), args=cmd)
            raise AssertionError(f"Unexpected command: {cmd}")

        invalid_cases = [
            ("codex display Full Access", "codex", "Full Access"),
            ("codex lowercase display", "codex", "full access"),
            ("codex wrong case Auto-review", "codex", "Auto-review"),
            ("codex display Default Permissions", "codex", "Default Permissions"),
            ("codex wrong slug default-permissions", "codex", "default-permissions"),
            ("agy display Full access", "better-paseo-antigravity", "Full access"),
            ("agy display Accept edits", "better-paseo-antigravity", "Accept edits"),
            ("agy wrong case Auto", "better-paseo-antigravity", "Auto"),
            ("pi empty modes rejects default", "pi", "default"),
            ("structured modeIds rejects display label", "structured-prov", "strict-label"),
            ("structured modeIds rejects wrong case", "structured-prov", "PLAN"),
            ("object modes rejects wrong case", "obj-modes-prov", "Auto-review"),
            ("list labels rejects display label Default", "list-labels-prov", "Default"),
            ("list labels rejects display label Accept edits", "list-labels-prov", "Accept edits"),
        ]
        for label, prov, bad_mode in invalid_cases:
            with self.subTest(case=label):
                repo = RepoConfig(
                    name="demo",
                    root="/tmp/demo",
                    runner=RunnerConfig(
                        default_provider=prov,
                        provider_modes={prov: bad_mode},
                    ),
                )
                with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
                    ok, detail = runner.check_runner_configs([repo])
                self.assertFalse(ok, f"Expected failure for {label}, got ok=True ({detail})")
                self.assertIn(bad_mode, detail)

        valid_cases = [
            ("codex auto", "codex", "auto"),
            ("codex auto-review", "codex", "auto-review"),
            ("codex full-access", "codex", "full-access"),
            ("agy accept-edits", "better-paseo-antigravity", "accept-edits"),
            ("agy full-access", "better-paseo-antigravity", "full-access"),
            ("pi no mode configured", "pi", None),
            ("structured modeIds exact", "structured-prov", "strict-id"),
            ("object modes exact", "obj-modes-prov", "auto-review"),
            ("list labels normalized default", "list-labels-prov", "default"),
            ("list labels normalized accept-edits", "list-labels-prov", "accept-edits"),
            ("uri mode preserved verbatim", "uri-modes-prov", "https://agentclientprotocol.com/protocol/session-modes#agent"),
            ("unknown modes skips check", "unknown-modes-prov", "anything"),
        ]
        for label, prov, good_mode in valid_cases:
            with self.subTest(case=label):
                repo = RepoConfig(
                    name="demo",
                    root="/tmp/demo",
                    runner=RunnerConfig(
                        default_provider=prov,
                        provider_modes={prov: good_mode} if good_mode is not None else {},
                    ),
                )
                with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
                    ok, detail = runner.check_runner_configs([repo])
                self.assertTrue(ok, f"Expected pass for {label}, got: {detail}")

    def test_check_runner_configs_validates_model_and_thinking(self) -> None:
        runner = PaseoRunner()
        providers_payload = [
            {"provider": "codex", "status": "available", "modes": "Full Access"},
        ]
        models_payload = [
            {"id": "gpt-5.4", "model": "GPT 5.4", "thinkingOptionIds": ["low", "medium"]},
            {"id": "o3", "model": "O3 Pro", "thinkingOptionIds": ["high"]},
        ]

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["paseo", "provider", "ls"]:
                return _completed(stdout=json.dumps(providers_payload), args=cmd)
            if cmd[:4] == ["paseo", "provider", "models", "codex"]:
                return _completed(stdout=json.dumps(models_payload), args=cmd)
            raise AssertionError(f"Unexpected command: {cmd}")

        # 1. Match model by display name ("GPT 5.4") + valid thinking -> PASS
        repo_display = RepoConfig(
            name="r-disp",
            root="/tmp/r-disp",
            runner=RunnerConfig(default_provider="codex", default_model="GPT 5.4", default_thinking="medium"),
        )
        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
            ok, detail = runner.check_runner_configs([repo_display])
        self.assertTrue(ok, detail)

        # 2. Unknown model -> FAIL
        repo_bad_model = RepoConfig(
            name="r-bad-model",
            root="/tmp/r-bad-model",
            runner=RunnerConfig(default_provider="codex", default_model="nonexistent-model"),
        )
        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
            ok, detail = runner.check_runner_configs([repo_bad_model])
        self.assertFalse(ok)
        self.assertIn("nonexistent-model", detail)

        # 3. Valid model + thinking not in that model's thinkingOptionIds -> FAIL
        repo_bad_thinking = RepoConfig(
            name="r-bad-think",
            root="/tmp/r-bad-think",
            runner=RunnerConfig(default_provider="codex", default_model="gpt-5.4", default_thinking="high"),
        )
        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
            ok, detail = runner.check_runner_configs([repo_bad_thinking])
        self.assertFalse(ok)
        self.assertIn("high", detail)

        # 4. effective_model=None + thinking in union across models -> PASS
        repo_union_ok = RepoConfig(
            name="r-union-ok",
            root="/tmp/r-union-ok",
            runner=RunnerConfig(default_provider="codex", default_model=None, default_thinking="high"),
        )
        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
            ok, detail = runner.check_runner_configs([repo_union_ok])
        self.assertTrue(ok, detail)

        # 5. effective_model=None + thinking outside union -> FAIL
        repo_union_bad = RepoConfig(
            name="r-union-bad",
            root="/tmp/r-union-bad",
            runner=RunnerConfig(default_provider="codex", default_model=None, default_thinking="xhigh"),
        )
        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_run):
            ok, detail = runner.check_runner_configs([repo_union_bad])
        self.assertFalse(ok)
        self.assertIn("xhigh", detail)

    def test_check_runner_configs_handles_wrapped_json_and_cli_failures(self) -> None:
        runner = PaseoRunner()
        repo = RepoConfig(
            name="demo",
            root="/tmp/demo",
            runner=RunnerConfig(
                default_provider="codex",
                default_model="gpt-5.4",
                default_thinking="medium",
                provider_modes={"codex": "full-access"},
            ),
        )

        # Wrapped JSON objects: {"providers": [...]} and {"models": [...]}
        def fake_wrapped(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["paseo", "provider", "ls"]:
                return _completed(
                    stdout=json.dumps(
                        {"providers": [{"provider": "codex", "status": "available", "modes": "Full Access"}]}
                    ),
                    args=cmd,
                )
            if cmd[:4] == ["paseo", "provider", "models", "codex"]:
                return _completed(
                    stdout=json.dumps(
                        {"models": [{"id": "gpt-5.4", "thinkingOptionIds": ["medium"]}]}
                    ),
                    args=cmd,
                )
            raise AssertionError(f"Unexpected command: {cmd}")

        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_wrapped):
            ok, detail = runner.check_runner_configs([repo])
        self.assertTrue(ok, detail)

        # Non-zero exit code
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(stderr="daemon refused", returncode=1),
        ):
            ok, detail = runner.check_runner_configs([repo])
        self.assertFalse(ok)
        self.assertIn("daemon refused", detail)

        # Malformed JSON
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(stdout="{not-json"),
        ):
            ok, detail = runner.check_runner_configs([repo])
        self.assertFalse(ok)
        self.assertTrue(bool(detail))

        # TimeoutExpired
        with patch(
            "factory.runner.paseo.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["paseo", "provider", "ls"], timeout=15),
        ):
            ok, detail = runner.check_runner_configs([repo])
        self.assertFalse(ok)
        self.assertIn("timed out", detail.lower())

    def test_paseo_send_message_builds_cli_args_and_validates_inputs(self) -> None:
        from factory.cli_stubs import StubRunner

        # 1. Happy path with default behavior="queue"
        runner = PaseoRunner()
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(),
        ) as mock_run:
            runner.send_message("agt-42", "[factory-notify] done")
            self.assertEqual(
                mock_run.call_args.args[0],
                [
                    "paseo",
                    "send",
                    "agt-42",
                    "--behavior",
                    "queue",
                    "--no-wait",
                    "--prompt",
                    "[factory-notify] done",
                ],
            )
            self.assertEqual(mock_run.call_args.kwargs.get("timeout"), 15)

        # 2. Configured host/home with behavior="steer"
        remote_runner = PaseoRunner(host="10.0.0.5:6767", home="/tmp/paseo-home")
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(),
        ) as mock_remote:
            remote_runner.send_message("agt-42", "[factory-notify] update", behavior="steer")
            cmd = mock_remote.call_args.args[0]
            self.assertEqual(
                cmd,
                [
                    "paseo",
                    "send",
                    "agt-42",
                    "--behavior",
                    "steer",
                    "--no-wait",
                    "--prompt",
                    "[factory-notify] update",
                    "--host",
                    "10.0.0.5:6767",
                    "--home",
                    "/tmp/paseo-home",
                ],
            )
            self.assertEqual(mock_remote.call_args.kwargs.get("timeout"), 15)

        # 3. Validation errors -> INVALID_SEND_ARGS without invoking subprocess
        invalid_cases = [
            ("", "hello", "queue"),
            ("   ", "hello", "queue"),
            ("agt-42", "", "queue"),
            ("agt-42", "   ", "queue"),
            ("agt-42", "hello", "bogus"),
        ]
        for bad_agent, bad_msg, bad_behavior in invalid_cases:
            with (
                self.subTest(agent_id=bad_agent, message=bad_msg, behavior=bad_behavior),
                patch("factory.runner.paseo.subprocess.run") as mock_never,
                self.assertRaises(RunnerError) as ctx_invalid,
            ):
                runner.send_message(bad_agent, bad_msg, behavior=bad_behavior)
            self.assertEqual(ctx_invalid.exception.code, "INVALID_SEND_ARGS")
            mock_never.assert_not_called()

        # 4. Failure modes -> RUNNER_UNAVAILABLE
        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                return_value=_completed(returncode=1, stderr="agent not found"),
            ),
            self.assertRaises(RunnerError) as ctx_rc,
        ):
            runner.send_message("agt-42", "hi")
        self.assertEqual(ctx_rc.exception.code, "RUNNER_UNAVAILABLE")

        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["paseo", "send"], timeout=15),
            ),
            self.assertRaises(RunnerError) as ctx_to,
        ):
            runner.send_message("agt-42", "hi")
        self.assertEqual(ctx_to.exception.code, "RUNNER_UNAVAILABLE")

        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                side_effect=FileNotFoundError("paseo"),
            ),
            self.assertRaises(RunnerError) as ctx_nf,
        ):
            runner.send_message("agt-42", "hi")
        self.assertEqual(ctx_nf.exception.code, "RUNNER_UNAVAILABLE")

        # 5. StubRunner records send_message calls with zero side effects
        stub = StubRunner()
        self.assertEqual(stub.sent_messages, [])
        stub.send_message("agt-1", "hi", behavior="queue")
        self.assertEqual(stub.sent_messages, [("agt-1", "hi", "queue")])


class TestPaseoLaunchHelpers(unittest.TestCase):
    def test_extract_paseo_error_info_handles_nested_top_level_embedded_and_fallback(self) -> None:
        # 1. Nested {"error": {"code", "message"}} in stderr
        code, msg = extract_paseo_error_info(
            "",
            '{"error": {"code": "AGENT_CREATE_FAILED", "message": "Failed to create agent: ACP session does not expose model configuration"}}',
        )
        self.assertEqual(code, "AGENT_CREATE_FAILED")
        self.assertIn("ACP session does not expose model configuration", msg)

        # 2. Top-level {"code", "message"} in stdout when stderr is empty
        code, msg = extract_paseo_error_info(
            '{"code": "agent_create_failed", "message": "transient handshake glitch"}',
            "",
        )
        self.assertEqual(code, "agent_create_failed")
        self.assertEqual(msg, "transient handshake glitch")

        # 3. Embedded JSON after warning prefix on stderr
        code, msg = extract_paseo_error_info(
            "",
            'WARN: slow startup\nError: {"error": {"code": "AGENT_CREATE_FAILED", "message": "ACP timeout"}}',
        )
        self.assertEqual(code, "AGENT_CREATE_FAILED")
        self.assertEqual(msg, "ACP timeout")

        # 4. Non-error JSON on stderr falls back to stdout error JSON
        code, msg = extract_paseo_error_info(
            '{"error": {"code": "AGENT_CREATE_FAILED", "message": "stdout err"}}',
            '{"ok": false}',
        )
        self.assertEqual(code, "AGENT_CREATE_FAILED")
        self.assertEqual(msg, "stdout err")

        # 5. Unparseable text, non-string code, blank code -> (None, "")
        for out, err in [
            ("", "ECONNREFUSED 127.0.0.1:6767"),
            ('{"error": {"code": 500, "message": "num"}}', ""),
            ("", '{"error": {"code": "   ", "message": "blank"}}'),
            ("not json {{{", ""),
        ]:
            self.assertEqual(extract_paseo_error_info(out, err), (None, ""))

    def test_is_retryable_launch_failure_classifies_transient_vs_permanent(self) -> None:
        transient_stderr = json.dumps(
            {
                "error": {
                    "code": "AGENT_CREATE_FAILED",
                    "message": "Failed to create agent: ACP session does not expose model configuration",
                }
            }
        )
        self.assertTrue(is_retryable_launch_failure(1, "", transient_stderr))
        self.assertTrue(is_retryable_launch_failure(1, transient_stderr, ""))
        self.assertTrue(
            is_retryable_launch_failure(
                1,
                "",
                json.dumps({"error": {"code": "agent_create_failed", "message": ""}}),
            )
        )
        # rc == 0 or bool rc is never retryable
        self.assertFalse(is_retryable_launch_failure(0, "", transient_stderr))
        bool_rc: Any = True
        self.assertFalse(is_retryable_launch_failure(bool_rc, "", transient_stderr))

        # Non-AGENT_CREATE_FAILED codes and plain text errors are never retryable
        self.assertFalse(is_retryable_launch_failure(1, "", "ECONNREFUSED 127.0.0.1:6767"))
        self.assertFalse(
            is_retryable_launch_failure(
                1,
                "",
                json.dumps({"error": {"code": "DAEMON_UNREACHABLE", "message": "connect failed"}}),
            )
        )

        # Permanent AGENT_CREATE_FAILED messages must fail fast
        permanent_messages = [
            "Unknown provider foo",
            "Invalid provider bar",
            "Provider not found",
            "Unknown model gpt-99",
            "Invalid model x",
            "Model not found",
            "Invalid mode bogus",
            "Invalid thinking turbo",
            "Unauthorized access",
            "Forbidden by policy",
            "Permission denied opening socket",
            "Authentication failed",
            "Invalid API key",
            "cwd does not exist: /nope",
            "directory does not exist",
            "No such file or directory",
            "connect ECONNREFUSED 127.0.0.1:6767",
            "spawn ENOENT",
            "daemon is not running",
            "cannot connect to daemon",
            "failed to connect to daemon",
        ]
        for msg in permanent_messages:
            with self.subTest(msg=msg):
                payload = json.dumps({"error": {"code": "AGENT_CREATE_FAILED", "message": msg}})
                self.assertFalse(is_retryable_launch_failure(1, "", payload))

    def test_provider_launch_lock_filename_normalizes_and_isolates_targets(self) -> None:
        base = provider_launch_lock_filename("better-paseo-antigravity", host="127.0.0.1:6767", home="/tmp/paseo")
        same_norm = provider_launch_lock_filename(
            "  BETTER-PASEO-ANTIGRAVITY ",
            host=" 127.0.0.1:6767 ",
            home="/tmp/paseo/",
        )
        self.assertEqual(base, same_norm)
        self.assertTrue(base.startswith("paseo-launch-better-paseo-antigravity-"))
        self.assertTrue(base.endswith(".lock"))
        self.assertNotIn("/", base)
        self.assertNotIn("\\", base)
        self.assertNotIn("..", base)

        # Different provider / host / home produce distinct filenames
        self.assertNotEqual(
            base,
            provider_launch_lock_filename("codex", host="127.0.0.1:6767", home="/tmp/paseo"),
        )
        self.assertNotEqual(
            base,
            provider_launch_lock_filename("better-paseo-antigravity", host="10.0.0.5:6767", home="/tmp/paseo"),
        )
        self.assertNotEqual(
            base,
            provider_launch_lock_filename("better-paseo-antigravity", host="127.0.0.1:6767", home="/tmp/other"),
        )

        # Traversal / special characters are sanitized and never collide across different raw names
        evil_a = provider_launch_lock_filename("../../etc/passwd")
        evil_b = provider_launch_lock_filename("..:..:etc:passwd")
        self.assertNotIn("/", evil_a)
        self.assertNotIn("..", evil_a)
        self.assertNotEqual(evil_a, evil_b)

        # Blank provider raises ValueError
        with self.assertRaises(ValueError):
            provider_launch_lock_filename("   ")

    def test_build_paseo_launch_env_isolates_origin_and_never_mutates_base_env(self) -> None:
        base_env: dict[str, str] = {
            "PATH": "/usr/bin:/bin",
            "PASEO_HOST": "127.0.0.1:6767",
            "PASEO_HOME": "/tmp/paseo-home",
            "PASEO_AGENT_ID": "agt-dispatcher",
            "PASEO_WORKSPACE_ID": "ws-dispatcher",
            "UNRELATED_VAR": "keep-value",
        }
        snapshot = dict(base_env)

        # 1. Bound origin (with surrounding whitespace) overrides PASEO_AGENT_ID & strips PASEO_WORKSPACE_ID
        bound_env = build_paseo_launch_env(base_env, "  agt-origin-1  ")
        self.assertIsNot(bound_env, base_env)
        self.assertEqual(bound_env["PASEO_AGENT_ID"], "agt-origin-1")
        self.assertNotIn("PASEO_WORKSPACE_ID", bound_env)
        self.assertEqual(bound_env["PATH"], "/usr/bin:/bin")
        self.assertEqual(bound_env["PASEO_HOST"], "127.0.0.1:6767")
        self.assertEqual(bound_env["PASEO_HOME"], "/tmp/paseo-home")
        self.assertEqual(bound_env["UNRELATED_VAR"], "keep-value")
        self.assertEqual(base_env, snapshot)

        # 2. Unbound origin (None and whitespace-only) strips both PASEO_AGENT_ID and PASEO_WORKSPACE_ID
        for unbound in (None, "", "   \t\n  "):
            with self.subTest(unbound=unbound):
                unbound_env = build_paseo_launch_env(base_env, unbound)
                self.assertNotIn("PASEO_AGENT_ID", unbound_env)
                self.assertNotIn("PASEO_WORKSPACE_ID", unbound_env)
                self.assertEqual(unbound_env["PATH"], "/usr/bin:/bin")
                self.assertEqual(unbound_env["PASEO_HOST"], "127.0.0.1:6767")
                self.assertEqual(unbound_env["PASEO_HOME"], "/tmp/paseo-home")
                self.assertEqual(unbound_env["UNRELATED_VAR"], "keep-value")
                self.assertEqual(base_env, snapshot)

        # 3. Read-only MappingProxyType without PASEO_* keys works cleanly
        ro_env = MappingProxyType({"PATH": "/usr/local/bin", "PASEO_HOST": "10.0.0.5:6767"})
        ro_bound = build_paseo_launch_env(ro_env, "agt-ro")
        self.assertEqual(ro_bound, {"PATH": "/usr/local/bin", "PASEO_HOST": "10.0.0.5:6767", "PASEO_AGENT_ID": "agt-ro"})
        ro_unbound = build_paseo_launch_env(ro_env, None)
        self.assertEqual(ro_unbound, {"PATH": "/usr/local/bin", "PASEO_HOST": "10.0.0.5:6767"})

    def test_normalize_launch_retry_params_validates_inputs(self) -> None:
        self.assertEqual(normalize_launch_retry_params(2, (2.0, 5.0)), (2, (2.0, 5.0)))
        self.assertEqual(normalize_launch_retry_params(0, []), (0, ()))
        self.assertEqual(normalize_launch_retry_params(1, [0, 3]), (1, (0.0, 3.0)))

        bad_retry_cases: list[Any] = [-1, True, False, 1.5, "2"]
        for bad_retries in bad_retry_cases:
            with self.subTest(bad_retries=bad_retries), self.assertRaises(ValueError):
                normalize_launch_retry_params(bad_retries, (2.0,))
        bad_delay_cases: list[Any] = [
            "2.0",
            b"2",
            2.0,
            (-0.1,),
            (float("nan"),),
            (float("inf"),),
            (True,),
            ("1",),
        ]
        for bad_delays in bad_delay_cases:
            with self.subTest(bad_delays=bad_delays), self.assertRaises(ValueError):
                normalize_launch_retry_params(1, bad_delays)


class TestPaseoLaunchHardening(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.lock_dir = self.tmp_path / "locks"

    @staticmethod
    def _make_spec(provider: str = "better-paseo-antigravity") -> AgentLaunchSpec:
        return AgentLaunchSpec(
            cwd="/tmp/worktree-harden",
            prompt="implement task",
            title="harden-test",
            provider=provider,
        )

    @staticmethod
    def _transient_err(message: str = "Failed to create agent: ACP session does not expose model configuration") -> str:
        return json.dumps({"error": {"code": "AGENT_CREATE_FAILED", "message": message}})

    def _assert_lock_free(self, lock_path: Path) -> None:
        self.assertTrue(lock_path.exists(), f"Expected lock file to exist at {lock_path}")
        fd = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def test_constructor_validation_rejects_invalid_lock_retry_and_sleep_args(self) -> None:
        from factory.runner import paseo as paseo_mod

        self.assertEqual(paseo_mod.DEFAULT_LAUNCH_MAX_RETRIES, 2)
        self.assertEqual(paseo_mod.DEFAULT_LAUNCH_RETRY_DELAYS, (2.0, 5.0))
        self.assertEqual(paseo_mod.LAUNCH_LOCK_DIR_ENV, "FACTORY_PASEO_LOCK_DIR")

        # Valid str and Path launch_lock_dir accepted
        r_str = PaseoRunner(launch_lock_dir=str(self.lock_dir))
        self.assertEqual(r_str.launch_lock_dir, self.lock_dir)
        r_path = PaseoRunner(launch_lock_dir=self.lock_dir)
        self.assertEqual(r_path.launch_lock_dir, self.lock_dir)

        bad_kwargs: list[dict[str, Any]] = [
            {"launch_max_retries": -1},
            {"launch_max_retries": True},
            {"launch_max_retries": False},
            {"launch_retry_delays": (-1.0,)},
            {"launch_retry_delays": (float("nan"),)},
            {"launch_retry_delays": "2"},
            {"launch_lock_enabled": 1},
            {"launch_lock_enabled": "true"},
            {"launch_lock_enabled": None},
            {"launch_lock_dir": ""},
            {"launch_lock_dir": "   "},
            {"launch_lock_dir": 123},
            {"sleep_fn": None},
            {"sleep_fn": "sleep"},
            {"sleep_fn": 42},
        ]
        for kwargs in bad_kwargs:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                PaseoRunner(**kwargs)

    def test_launch_retries_transient_agent_create_failed_on_stderr_and_stdout(self) -> None:
        spec = self._make_spec()

        # 1. Fails once on stderr, succeeds on attempt 2
        sleeps_1: list[float] = []
        runner_1 = PaseoRunner(launch_lock_dir=self.lock_dir, sleep_fn=sleeps_1.append)
        with patch(
            "factory.runner.paseo.subprocess.run",
            side_effect=[
                _completed(returncode=1, stderr=self._transient_err()),
                _completed(stdout=json.dumps({"id": "agt-retry-1"})),
            ],
        ) as mock_run:
            agent_id = runner_1.launch(spec)
        self.assertEqual(agent_id, "agt-retry-1")
        self.assertEqual(mock_run.call_count, 2)
        self.assertEqual(sleeps_1, [2.0])

        # 2. Fails twice (attempt 1 stderr, attempt 2 stdout), succeeds on attempt 3
        sleeps_2: list[float] = []
        runner_2 = PaseoRunner(launch_lock_dir=self.lock_dir, sleep_fn=sleeps_2.append)
        with patch(
            "factory.runner.paseo.subprocess.run",
            side_effect=[
                _completed(returncode=1, stderr=self._transient_err("transient stderr 1")),
                _completed(returncode=1, stdout=self._transient_err("transient stdout 2")),
                _completed(stdout=json.dumps({"id": "agt-retry-2"})),
            ],
        ) as mock_run:
            agent_id = runner_2.launch(spec)
        self.assertEqual(agent_id, "agt-retry-2")
        self.assertEqual(mock_run.call_count, 3)
        self.assertEqual(sleeps_2, [2.0, 5.0])

    def test_launch_exhausts_retries_and_reports_attempt_count_and_last_error(self) -> None:
        spec = self._make_spec()
        sleeps: list[float] = []
        runner = PaseoRunner(launch_lock_dir=self.lock_dir, sleep_fn=sleeps.append)
        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                side_effect=[
                    _completed(returncode=1, stderr=self._transient_err("first transient")),
                    _completed(returncode=1, stderr=self._transient_err("second transient")),
                    _completed(returncode=1, stderr=self._transient_err("third and final transient")),
                ],
            ) as mock_run,
            self.assertRaises(RunnerError) as ctx,
        ):
            runner.launch(spec)
        self.assertEqual(ctx.exception.code, "RUNNER_UNAVAILABLE")
        self.assertIn("after 3 attempts", str(ctx.exception))
        self.assertIn("third and final transient", str(ctx.exception))
        self.assertEqual(mock_run.call_count, 3)
        self.assertEqual(sleeps, [2.0, 5.0])

    def test_launch_max_retries_zero_disables_retry_and_preserves_legacy_message(self) -> None:
        spec = self._make_spec()
        sleeps: list[float] = []
        runner = PaseoRunner(
            launch_lock_dir=self.lock_dir,
            launch_max_retries=0,
            sleep_fn=sleeps.append,
        )
        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                return_value=_completed(returncode=1, stderr=self._transient_err()),
            ) as mock_run,
            self.assertRaises(RunnerError) as ctx,
        ):
            runner.launch(spec)
        self.assertEqual(ctx.exception.code, "RUNNER_UNAVAILABLE")
        self.assertEqual(mock_run.call_count, 1)
        self.assertEqual(sleeps, [])
        self.assertTrue(str(ctx.exception).startswith("paseo run failed (rc=1):"))
        self.assertNotIn("after 1 attempts", str(ctx.exception))

    def test_launch_non_retryable_failures_fail_fast_with_zero_retries(self) -> None:
        spec = self._make_spec()
        cases: list[tuple[str, Any]] = [
            ("timeout", subprocess.TimeoutExpired(cmd=["paseo", "run"], timeout=60)),
            ("file_not_found", FileNotFoundError("paseo")),
            ("os_error", OSError("boom")),
            ("econnrefused", _completed(returncode=1, stderr="ECONNREFUSED 127.0.0.1:6767")),
            (
                "non_agent_create_code",
                _completed(
                    returncode=1,
                    stderr=json.dumps({"error": {"code": "DAEMON_UNREACHABLE", "message": "down"}}),
                ),
            ),
            (
                "perm_unknown_model",
                _completed(
                    returncode=1,
                    stderr=json.dumps({"error": {"code": "AGENT_CREATE_FAILED", "message": "unknown model foo"}}),
                ),
            ),
            (
                "perm_invalid_provider",
                _completed(
                    returncode=1,
                    stderr=json.dumps({"error": {"code": "AGENT_CREATE_FAILED", "message": "invalid provider bar"}}),
                ),
            ),
            (
                "perm_permission_denied",
                _completed(
                    returncode=1,
                    stderr=json.dumps({"error": {"code": "AGENT_CREATE_FAILED", "message": "permission denied"}}),
                ),
            ),
            (
                "perm_cwd_missing",
                _completed(
                    returncode=1,
                    stderr=json.dumps({"error": {"code": "AGENT_CREATE_FAILED", "message": "cwd does not exist"}}),
                ),
            ),
            ("malformed_json", _completed(returncode=0, stdout="{broken-json")),
            ("missing_agent_id", _completed(returncode=0, stdout=json.dumps({"ok": True}))),
        ]
        for label, outcome in cases:
            with self.subTest(case=label):
                sleeps: list[float] = []
                runner = PaseoRunner(launch_lock_dir=self.lock_dir, sleep_fn=sleeps.append)
                patch_kwargs = (
                    {"side_effect": outcome}
                    if isinstance(outcome, BaseException)
                    else {"return_value": outcome}
                )
                with (
                    patch("factory.runner.paseo.subprocess.run", **patch_kwargs) as mock_run,
                    self.assertRaises(RunnerError) as ctx,
                ):
                    runner.launch(spec)
                self.assertEqual(ctx.exception.code, "RUNNER_UNAVAILABLE")
                self.assertEqual(mock_run.call_count, 1)
                self.assertEqual(sleeps, [])

    def test_launch_mixed_transient_then_non_retryable_stops_immediately_and_empty_delays(self) -> None:
        spec = self._make_spec()

        # 1. Transient on attempt 1, ECONNREFUSED on attempt 2 -> fail fast after 2 attempts
        sleeps_1: list[float] = []
        runner_1 = PaseoRunner(launch_lock_dir=self.lock_dir, sleep_fn=sleeps_1.append)
        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                side_effect=[
                    _completed(returncode=1, stderr=self._transient_err()),
                    _completed(returncode=1, stderr="ECONNREFUSED 127.0.0.1:6767"),
                    _completed(stdout=json.dumps({"id": "should-not-run"})),
                ],
            ) as mock_run,
            self.assertRaises(RunnerError) as ctx_1,
        ):
            runner_1.launch(spec)
        self.assertEqual(ctx_1.exception.code, "RUNNER_UNAVAILABLE")
        self.assertIn("after 2 attempts", str(ctx_1.exception))
        self.assertEqual(mock_run.call_count, 2)
        self.assertEqual(sleeps_1, [2.0])

        # 2. Transient on attempt 1, TimeoutExpired on attempt 2 -> fail fast after 2 calls
        sleeps_2: list[float] = []
        runner_2 = PaseoRunner(launch_lock_dir=self.lock_dir, sleep_fn=sleeps_2.append)
        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                side_effect=[
                    _completed(returncode=1, stderr=self._transient_err()),
                    subprocess.TimeoutExpired(cmd=["paseo", "run"], timeout=60),
                    _completed(stdout=json.dumps({"id": "should-not-run"})),
                ],
            ) as mock_run,
            self.assertRaises(RunnerError) as ctx_2,
        ):
            runner_2.launch(spec)
        self.assertEqual(ctx_2.exception.code, "RUNNER_UNAVAILABLE")
        self.assertEqual(mock_run.call_count, 2)
        self.assertEqual(sleeps_2, [2.0])

        # 3. Empty launch_retry_delays=() with launch_max_retries=2 sleeps 0.0 without IndexError
        sleeps_3: list[float] = []
        runner_3 = PaseoRunner(
            launch_lock_dir=self.lock_dir,
            launch_max_retries=2,
            launch_retry_delays=(),
            sleep_fn=sleeps_3.append,
        )
        with patch(
            "factory.runner.paseo.subprocess.run",
            side_effect=[
                _completed(returncode=1, stderr=self._transient_err()),
                _completed(stdout=json.dumps({"id": "agt-zero-delay"})),
            ],
        ) as mock_run:
            agent_id = runner_3.launch(spec)
        self.assertEqual(agent_id, "agt-zero-delay")
        self.assertEqual(mock_run.call_count, 2)
        self.assertEqual(sleeps_3, [0.0])

    def test_launch_serializes_same_provider_and_allows_different_providers_concurrently(self) -> None:
        # 1. Same provider serializes (max_active == 1)
        state_lock = threading.Lock()
        active = 0
        max_active = 0
        counter = 0

        def fake_serial_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal active, max_active, counter
            with state_lock:
                active += 1
                max_active = max(max_active, active)
                counter += 1
                cid = counter
            time.sleep(0.08)
            with state_lock:
                active -= 1
            return _completed(stdout=json.dumps({"id": f"agt-serial-{cid}"}), args=cmd)

        results: list[str] = []
        errors: list[BaseException] = []

        def worker_same() -> None:
            try:
                r = PaseoRunner(launch_lock_dir=self.lock_dir)
                results.append(r.launch(self._make_spec("better-paseo-antigravity")))
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_serial_run):
            t1 = threading.Thread(target=worker_same)
            t2 = threading.Thread(target=worker_same)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        self.assertEqual(errors, [])
        self.assertEqual(max_active, 1)
        self.assertEqual(len(set(results)), 2)

        # 2. Different providers run concurrently (pass Barrier(2))
        barrier_diff = threading.Barrier(2, timeout=2.0)
        diff_active = 0
        diff_max_active = 0

        def fake_concurrent_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal diff_active, diff_max_active
            with state_lock:
                diff_active += 1
                diff_max_active = max(diff_max_active, diff_active)
            barrier_diff.wait()
            with state_lock:
                diff_active -= 1
            prov = cmd[cmd.index("--provider") + 1]
            return _completed(stdout=json.dumps({"id": f"agt-{prov}"}), args=cmd)

        diff_results: list[str] = []
        diff_errors: list[BaseException] = []

        def worker_prov(provider: str) -> None:
            try:
                r = PaseoRunner(launch_lock_dir=self.lock_dir)
                diff_results.append(r.launch(self._make_spec(provider)))
            except BaseException as exc:  # pragma: no cover
                diff_errors.append(exc)

        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_concurrent_run):
            t1 = threading.Thread(target=worker_prov, args=("better-paseo-antigravity",))
            t2 = threading.Thread(target=worker_prov, args=("codex",))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        self.assertEqual(diff_errors, [])
        self.assertEqual(diff_max_active, 2)
        self.assertEqual(set(diff_results), {"agt-better-paseo-antigravity", "agt-codex"})

        # 3. launch_lock_enabled=False allows same provider concurrently
        barrier_nolock = threading.Barrier(2, timeout=2.0)
        nolock_errors: list[BaseException] = []

        def fake_nolock_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            barrier_nolock.wait()
            return _completed(stdout=json.dumps({"id": "agt-nolock"}), args=cmd)

        def worker_nolock() -> None:
            try:
                r = PaseoRunner(launch_lock_dir=self.lock_dir, launch_lock_enabled=False)
                r.launch(self._make_spec("better-paseo-antigravity"))
            except BaseException as exc:  # pragma: no cover
                nolock_errors.append(exc)

        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_nolock_run):
            t1 = threading.Thread(target=worker_nolock)
            t2 = threading.Thread(target=worker_nolock)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        self.assertEqual(nolock_errors, [])

    def test_launch_releases_lock_before_backoff_sleep_and_on_exception(self) -> None:
        spec = self._make_spec("better-paseo-antigravity")
        expected_lock = self.lock_dir / provider_launch_lock_filename("better-paseo-antigravity")

        # 1. Lock is NOT held during sleep_fn backoff
        probed_during_sleep: list[bool] = []

        def probe_sleep(_delay: float) -> None:
            self._assert_lock_free(expected_lock)
            probed_during_sleep.append(True)

        runner = PaseoRunner(launch_lock_dir=self.lock_dir, sleep_fn=probe_sleep)
        with (
            patch.dict(os.environ, {}, clear=False),
            patch(
                "factory.runner.paseo.subprocess.run",
                side_effect=[
                    _completed(returncode=1, stderr=self._transient_err()),
                    _completed(stdout=json.dumps({"id": "agt-after-sleep"})),
                ],
            ),
        ):
            # Clear PASEO_HOST/PASEO_HOME so expected_lock matches exact target
            os.environ.pop("PASEO_HOST", None)
            os.environ.pop("PASEO_HOME", None)
            self.assertEqual(runner.launch(spec), "agt-after-sleep")
        self.assertEqual(probed_during_sleep, [True])
        self._assert_lock_free(expected_lock)

        # 2. Lock is released after TimeoutExpired
        with (
            patch.dict(os.environ, {}, clear=False),
            patch(
                "factory.runner.paseo.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["paseo", "run"], timeout=60),
            ),
            self.assertRaises(RunnerError),
        ):
            os.environ.pop("PASEO_HOST", None)
            os.environ.pop("PASEO_HOME", None)
            runner.launch(spec)
        self._assert_lock_free(expected_lock)

        # 3. Lock is released after non-retryable rc=1 error
        with (
            patch.dict(os.environ, {}, clear=False),
            patch(
                "factory.runner.paseo.subprocess.run",
                return_value=_completed(returncode=1, stderr="ECONNREFUSED"),
            ),
            self.assertRaises(RunnerError),
        ):
            os.environ.pop("PASEO_HOST", None)
            os.environ.pop("PASEO_HOME", None)
            runner.launch(spec)
        self._assert_lock_free(expected_lock)

    def test_launch_lock_dir_precedence_and_env_host_home_isolation(self) -> None:
        explicit_dir = self.tmp_path / "explicit"
        env_dir = self.tmp_path / "from-env"
        fake_home = self.tmp_path / "fake-home"

        # 1. Precedence: explicit > FACTORY_PASEO_LOCK_DIR > ~/.config/software-factory/locks
        with (
            patch.dict(os.environ, {"FACTORY_PASEO_LOCK_DIR": str(env_dir)}),
            patch("factory.runner.paseo.Path.home", return_value=fake_home),
        ):
            self.assertEqual(PaseoRunner(launch_lock_dir=explicit_dir)._resolve_launch_lock_dir(), explicit_dir)
            self.assertEqual(PaseoRunner()._resolve_launch_lock_dir(), env_dir)

        with (
            patch.dict(os.environ, {}, clear=False),
            patch("factory.runner.paseo.Path.home", return_value=fake_home),
        ):
            os.environ.pop("FACTORY_PASEO_LOCK_DIR", None)
            self.assertEqual(
                PaseoRunner()._resolve_launch_lock_dir(),
                fake_home / ".config" / "software-factory" / "locks",
            )

        # 2. PASEO_HOST env var distinguishes target from explicit different host (concurrent barrier)
        barrier_host = threading.Barrier(2, timeout=2.0)
        host_errors: list[BaseException] = []

        def fake_host_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            barrier_host.wait()
            return _completed(stdout=json.dumps({"id": "agt-host"}), args=cmd)

        with (
            patch.dict(os.environ, {"PASEO_HOST": "10.0.0.1:6767"}),
            patch("factory.runner.paseo.subprocess.run", side_effect=fake_host_run),
        ):
            os.environ.pop("PASEO_HOME", None)

            def run_with(host: str | None) -> None:
                try:
                    PaseoRunner(host=host, launch_lock_dir=self.lock_dir).launch(self._make_spec("codex"))
                except BaseException as exc:  # pragma: no cover
                    host_errors.append(exc)

            t1 = threading.Thread(target=run_with, args=(None,))
            t2 = threading.Thread(target=run_with, args=("10.0.0.2:6767",))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        self.assertEqual(host_errors, [])

        # 3. PASEO_HOME env var distinguishes target from explicit different home (concurrent barrier)
        barrier_home = threading.Barrier(2, timeout=2.0)
        home_errors: list[BaseException] = []

        def fake_home_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            barrier_home.wait()
            return _completed(stdout=json.dumps({"id": "agt-home"}), args=cmd)

        with (
            patch.dict(os.environ, {"PASEO_HOME": "/tmp/paseo-home-a"}),
            patch("factory.runner.paseo.subprocess.run", side_effect=fake_home_run),
        ):
            os.environ.pop("PASEO_HOST", None)

            def run_home(home: str | None) -> None:
                try:
                    PaseoRunner(home=home, launch_lock_dir=self.lock_dir).launch(self._make_spec("codex"))
                except BaseException as exc:  # pragma: no cover
                    home_errors.append(exc)

            t1 = threading.Thread(target=run_home, args=(None,))
            t2 = threading.Thread(target=run_home, args=("/tmp/paseo-home-b",))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        self.assertEqual(home_errors, [])

        # 4. home="/tmp/paseo" vs home="/tmp/paseo/" serialize (max_active == 1)
        state_lock = threading.Lock()
        active = 0
        max_active = 0
        norm_errors: list[BaseException] = []

        def fake_norm_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal active, max_active
            with state_lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.08)
            with state_lock:
                active -= 1
            return _completed(stdout=json.dumps({"id": "agt-norm"}), args=cmd)

        with patch("factory.runner.paseo.subprocess.run", side_effect=fake_norm_run):
            def run_norm(home: str) -> None:
                try:
                    PaseoRunner(home=home, launch_lock_dir=self.lock_dir).launch(self._make_spec("codex"))
                except BaseException as exc:  # pragma: no cover
                    norm_errors.append(exc)

            t1 = threading.Thread(target=run_norm, args=("/tmp/paseo",))
            t2 = threading.Thread(target=run_norm, args=("/tmp/paseo/",))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        self.assertEqual(norm_errors, [])
        self.assertEqual(max_active, 1)

    def test_launch_invalid_spec_skips_lock_and_lock_oserror_fails_fast(self) -> None:
        # 1. Invalid spec raises INVALID_LAUNCH_SPEC before creating lock_dir
        missing_lock_dir = self.tmp_path / "never-created-locks"
        runner = PaseoRunner(launch_lock_dir=missing_lock_dir)
        bad_spec = AgentLaunchSpec(cwd="/tmp/wt", prompt="hi", title="t", provider="   ")
        with self.assertRaises(RunnerError) as ctx_invalid:
            runner.launch(bad_spec)
        self.assertEqual(ctx_invalid.exception.code, "INVALID_LAUNCH_SPEC")
        self.assertFalse(missing_lock_dir.exists())

        # 2. launch_lock_dir pointing to an existing regular file fails fast with RUNNER_UNAVAILABLE
        blocker_file = self.tmp_path / "not-a-dir"
        blocker_file.write_text("file", encoding="utf-8")
        sleeps: list[float] = []
        runner_err = PaseoRunner(launch_lock_dir=blocker_file, sleep_fn=sleeps.append)
        with (
            patch("factory.runner.paseo.subprocess.run") as mock_run,
            self.assertRaises(RunnerError) as ctx_os,
        ):
            runner_err.launch(self._make_spec())
        self.assertEqual(ctx_os.exception.code, "RUNNER_UNAVAILABLE")
        self.assertEqual(mock_run.call_count, 0)
        self.assertEqual(sleeps, [])

    def _write_fake_paseo_script(self, script_name: str = "paseo") -> tuple[Path, Path, Path]:
        """Write a fake executable `paseo` Python CLI that records child os.environ per attempt."""
        bin_path = self.tmp_path / script_name
        env_log_path = self.tmp_path / f"{script_name}_envs.jsonl"
        plan_path = self.tmp_path / f"{script_name}_plan.json"
        bin_path.write_text(
            f"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

env_log = Path({str(env_log_path)!r})
plan_file = Path({str(plan_path)!r})
with env_log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(dict(os.environ)) + "\\n")

plan = json.loads(plan_file.read_text(encoding="utf-8"))
attempts = plan.get("attempts", [{{"returncode": 0, "stdout": json.dumps({{"id": "agt-fake-1"}})}}])
idx_file = Path({str(self.tmp_path / f"{script_name}_idx")!r})
idx = int(idx_file.read_text(encoding="utf-8")) if idx_file.exists() else 0
idx_file.write_text(str(idx + 1), encoding="utf-8")
step = attempts[min(idx, len(attempts) - 1)]
if step.get("stdout"):
    sys.stdout.write(step["stdout"])
if step.get("stderr"):
    sys.stderr.write(step["stderr"])
sys.exit(int(step.get("returncode", 0)))
""",
            encoding="utf-8",
        )
        bin_path.chmod(0o755)
        return bin_path, env_log_path, plan_path

    def test_launch_real_subprocess_isolates_bound_and_unbound_origin_env(self) -> None:
        # a) Bound spec.origin_agent_id overrides dispatcher PASEO_AGENT_ID and strips PASEO_WORKSPACE_ID
        bin_bound, env_log_bound, plan_bound = self._write_fake_paseo_script("paseo_bound")
        plan_bound.write_text(
            json.dumps({"attempts": [{"returncode": 0, "stdout": json.dumps({"id": "agt-child-bound"})}]}),
            encoding="utf-8",
        )
        runner_bound = PaseoRunner(binary=str(bin_bound), launch_lock_dir=self.lock_dir)
        spec_bound = AgentLaunchSpec(
            cwd=str(self.tmp_path),
            prompt="implement task",
            title="bound-env-test",
            provider="codex",
            origin_agent_id="  agt-origin-bound  ",
        )
        dispatcher_env = {
            "PASEO_AGENT_ID": "agt-dispatcher-parent",
            "PASEO_WORKSPACE_ID": "ws-dispatcher-parent",
            "PASEO_HOST": "127.0.0.1:6767",
            "PASEO_HOME": "/tmp/paseo-home-custom",
            "FACTORY_TEST_KEEP": "yes-keep",
        }
        with patch.dict(os.environ, dispatcher_env, clear=False):
            agent_id = runner_bound.launch(spec_bound)
            self.assertEqual(os.environ.get("PASEO_AGENT_ID"), "agt-dispatcher-parent")
            self.assertEqual(os.environ.get("PASEO_WORKSPACE_ID"), "ws-dispatcher-parent")
        self.assertEqual(agent_id, "agt-child-bound")

        recorded_bound = [json.loads(line) for line in env_log_bound.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(recorded_bound), 1)
        child_env = recorded_bound[0]
        self.assertEqual(child_env.get("PASEO_AGENT_ID"), "agt-origin-bound")
        self.assertNotIn("PASEO_WORKSPACE_ID", child_env)
        self.assertEqual(child_env.get("PASEO_HOST"), "127.0.0.1:6767")
        self.assertEqual(child_env.get("PASEO_HOME"), "/tmp/paseo-home-custom")
        self.assertEqual(child_env.get("FACTORY_TEST_KEEP"), "yes-keep")

        # b) Unbound spec.origin_agent_id (None and whitespace) strips both PASEO_AGENT_ID and PASEO_WORKSPACE_ID
        for idx, origin_val in enumerate((None, "   \t  ")):
            with self.subTest(origin_agent_id=origin_val):
                bin_unb, env_log_unb, plan_unb = self._write_fake_paseo_script(f"paseo_unbound_{idx}")
                plan_unb.write_text(
                    json.dumps({"attempts": [{"returncode": 0, "stdout": json.dumps({"id": f"agt-unbound-{idx}"})}]}),
                    encoding="utf-8",
                )
                runner_unb = PaseoRunner(binary=str(bin_unb), launch_lock_dir=self.lock_dir)
                spec_unb = AgentLaunchSpec(
                    cwd=str(self.tmp_path),
                    prompt="implement task",
                    title="unbound-env-test",
                    provider="codex",
                    origin_agent_id=origin_val,
                )
                with patch.dict(os.environ, dispatcher_env, clear=False):
                    uid = runner_unb.launch(spec_unb)
                    self.assertEqual(os.environ.get("PASEO_AGENT_ID"), "agt-dispatcher-parent")
                    self.assertEqual(os.environ.get("PASEO_WORKSPACE_ID"), "ws-dispatcher-parent")
                self.assertEqual(uid, f"agt-unbound-{idx}")
                recorded_unb = [json.loads(line) for line in env_log_unb.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(recorded_unb), 1)
                self.assertNotIn("PASEO_AGENT_ID", recorded_unb[0])
                self.assertNotIn("PASEO_WORKSPACE_ID", recorded_unb[0])
                self.assertEqual(recorded_unb[0].get("PASEO_HOST"), "127.0.0.1:6767")
                self.assertEqual(recorded_unb[0].get("PASEO_HOME"), "/tmp/paseo-home-custom")

    def test_launch_real_subprocess_retry_and_unresolvable_origin_never_leak_dispatcher_env(self) -> None:
        dispatcher_env = {
            "PASEO_AGENT_ID": "agt-dispatcher-parent",
            "PASEO_WORKSPACE_ID": "ws-dispatcher-parent",
            "PASEO_HOST": "127.0.0.1:6767",
            "PASEO_HOME": "/tmp/paseo-home-retry",
        }

        # c) Transient AGENT_CREATE_FAILED retry sends identical isolated env on every attempt
        bin_retry, env_log_retry, plan_retry = self._write_fake_paseo_script("paseo_retry")
        plan_retry.write_text(
            json.dumps(
                {
                    "attempts": [
                        {"returncode": 1, "stderr": self._transient_err("transient ACP failure")},
                        {"returncode": 0, "stdout": json.dumps({"id": "agt-retry-ok"})},
                    ]
                }
            ),
            encoding="utf-8",
        )
        sleeps: list[float] = []
        runner_retry = PaseoRunner(
            binary=str(bin_retry),
            launch_lock_dir=self.lock_dir,
            sleep_fn=sleeps.append,
        )
        spec_retry = AgentLaunchSpec(
            cwd=str(self.tmp_path),
            prompt="implement task",
            title="retry-env-test",
            provider="better-paseo-antigravity",
            origin_agent_id="agt-origin-retry",
        )
        with patch.dict(os.environ, dispatcher_env, clear=False):
            retried_id = runner_retry.launch(spec_retry)
            self.assertEqual(os.environ.get("PASEO_AGENT_ID"), "agt-dispatcher-parent")
            self.assertEqual(os.environ.get("PASEO_WORKSPACE_ID"), "ws-dispatcher-parent")
        self.assertEqual(retried_id, "agt-retry-ok")
        self.assertEqual(sleeps, [2.0])

        recorded_retry = [json.loads(line) for line in env_log_retry.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(recorded_retry), 2)
        for attempt_env in recorded_retry:
            self.assertEqual(attempt_env.get("PASEO_AGENT_ID"), "agt-origin-retry")
            self.assertNotIn("PASEO_WORKSPACE_ID", attempt_env)
            self.assertEqual(attempt_env.get("PASEO_HOST"), "127.0.0.1:6767")
            self.assertEqual(attempt_env.get("PASEO_HOME"), "/tmp/paseo-home-retry")
        self.assertEqual(recorded_retry[0], recorded_retry[1])

        # d) Unresolvable origin error fails cleanly with RunnerError and never falls back to dispatcher env
        bin_fail, env_log_fail, plan_fail = self._write_fake_paseo_script("paseo_unresolvable")
        plan_fail.write_text(
            json.dumps(
                {
                    "attempts": [
                        {
                            "returncode": 1,
                            "stderr": json.dumps(
                                {
                                    "error": {
                                        "code": "ORIGIN_AGENT_NOT_FOUND",
                                        "message": "Origin agent agt-missing could not be resolved",
                                    }
                                }
                            ),
                        },
                        {"returncode": 0, "stdout": json.dumps({"id": "agt-should-never-fallback"})},
                    ]
                }
            ),
            encoding="utf-8",
        )
        sleeps_fail: list[float] = []
        runner_fail = PaseoRunner(
            binary=str(bin_fail),
            launch_lock_dir=self.lock_dir,
            sleep_fn=sleeps_fail.append,
        )
        spec_fail = AgentLaunchSpec(
            cwd=str(self.tmp_path),
            prompt="implement task",
            title="unresolvable-origin-test",
            provider="codex",
            origin_agent_id="agt-missing",
        )
        with (
            patch.dict(os.environ, dispatcher_env, clear=False),
            self.assertRaises(RunnerError) as ctx_fail,
        ):
            runner_fail.launch(spec_fail)
        self.assertEqual(ctx_fail.exception.code, "RUNNER_UNAVAILABLE")
        self.assertIn("ORIGIN_AGENT_NOT_FOUND", str(ctx_fail.exception))
        self.assertEqual(sleeps_fail, [])
        recorded_fail = [json.loads(line) for line in env_log_fail.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(recorded_fail), 1)
        self.assertEqual(recorded_fail[0].get("PASEO_AGENT_ID"), "agt-missing")
        self.assertNotIn("PASEO_WORKSPACE_ID", recorded_fail[0])


class TestPaseoRenameWorkspace(unittest.TestCase):
    def test_rename_workspace_invokes_paseo_workspace_rename_with_json(self) -> None:
        runner = PaseoRunner(host="remote", home="/home/test")
        with patch(
            "factory.runner.paseo.subprocess.run",
            return_value=_completed(stdout='{"workspaceId":"ws-1","name":"🔄 My Workspace"}'),
        ) as mock_run:
            runner.rename_workspace(" ws-1 ", "🔄 My Workspace")
        cmd = mock_run.call_args.args[0]
        self.assertEqual(
            cmd,
            ["paseo", "workspace", "rename", "ws-1", "🔄 My Workspace", "--json", "--host", "remote", "--home", "/home/test"],
        )
        self.assertEqual(mock_run.call_args.kwargs.get("timeout"), 15)

    def test_rename_workspace_rejects_empty_or_invalid_args(self) -> None:
        runner = PaseoRunner()
        for workspace_id, title in (("", "valid"), ("   ", "valid"), ("ws-1", ""), ("ws-1", "   ")):
            with self.subTest(workspace_id=workspace_id, title=title), self.assertRaises(RunnerError) as ctx:
                runner.rename_workspace(workspace_id, title)
            self.assertEqual(ctx.exception.code, "INVALID_RENAME_ARGS")
        with self.assertRaises(RunnerError) as ctx_bad_id:
            runner.rename_workspace("--bad-flag", "valid")
        self.assertEqual(ctx_bad_id.exception.code, "PASEO_UNSUPPORTED")

    def test_rename_workspace_propagates_cli_error_and_timeout(self) -> None:
        runner = PaseoRunner()
        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                return_value=_completed(returncode=1, stderr="workspace not found"),
            ),
            self.assertRaises(RunnerError) as ctx,
        ):
            runner.rename_workspace("ws-missing", "🔄 Workspace")
        self.assertEqual(ctx.exception.code, "RUNNER_UNAVAILABLE")

        with (
            patch(
                "factory.runner.paseo.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["paseo"], timeout=15),
            ),
            self.assertRaises(RunnerError) as ctx_timeout,
        ):
            runner.rename_workspace("ws-slow", "🔄 Workspace")
        self.assertEqual(ctx_timeout.exception.code, "RUNNER_UNAVAILABLE")


class TestPaseoWaitRetryAndQuotaDetection(unittest.TestCase):
    def test_is_retryable_wait_failure_classification(self) -> None:
        from factory.runner.paseo_helpers import is_retryable_wait_failure

        for message in (
            "Transport closed (code 1006)",
            "Connection reset by peer",
            "unexpected EOF while reading frame",
        ):
            stderr = json.dumps({"error": {"code": "WAIT_FAILED", "message": message}})
            with self.subTest(message=message):
                self.assertTrue(is_retryable_wait_failure(1, "", stderr))

        # Non-transport WAIT_FAILED, wrong error code, or zero/bool returncode must not retry
        non_retryable = [
            (0, "", json.dumps({"error": {"code": "WAIT_FAILED", "message": "Transport closed (code 1006)"}})),
            (True, "", json.dumps({"error": {"code": "WAIT_FAILED", "message": "Transport closed (code 1006)"}})),
            (1, "", json.dumps({"error": {"code": "WAIT_FAILED", "message": "agent not found"}})),
            (1, "", json.dumps({"error": {"code": "AGENT_NOT_FOUND", "message": "Transport closed (code 1006)"}})),
            (1, "", "connect ECONNREFUSED"),
        ]
        for rc, out, err in non_retryable:
            with self.subTest(rc=rc, err=err):
                self.assertFalse(is_retryable_wait_failure(rc, out, err))

    def test_detect_provider_quota_error_classification(self) -> None:
        from factory.runner.paseo_helpers import detect_provider_quota_error

        log_with_allowance = (
            "[info] starting turn\n"
            "[error] HTTP 429: model allowance exhausted for current window\n"
        )
        matched = detect_provider_quota_error(log_with_allowance)
        self.assertIsNotNone(matched)
        assert matched is not None
        self.assertIn("429", matched)
        self.assertIn("allowance", matched.lower())

        log_with_rate_limit = (
            "[error] API returned 429 quota exceeded earlier\n"
            "[error] status=429 rate_limit_exceeded: retry later\n"
        )
        matched_tail = detect_provider_quota_error(log_with_rate_limit)
        self.assertIsNotNone(matched_tail)
        assert matched_tail is not None
        self.assertIn("rate_limit_exceeded", matched_tail)

        for variant_line in (
            "[error] HTTP 429 rate_limit_error: too many requests",
            "[error] 429 RateLimitError: request throttled",
            "[error] status 429 quota_exceeded for model",
        ):
            with self.subTest(variant_line=variant_line):
                matched_variant = detect_provider_quota_error(variant_line)
                self.assertIsNotNone(matched_variant)
                assert matched_variant is not None
                self.assertIn("429", matched_variant)

        for non_quota in (
            "",
            "   \n",
            "[info] finished line 429 without writing result",
            "[error] quota configuration loaded successfully",
            "[info] commit 429abcdef",
        ):
            with self.subTest(log=non_quota):
                self.assertIsNone(detect_provider_quota_error(non_quota))

    def test_wait_retries_once_on_transient_disconnect_and_recovers(self) -> None:
        sleeps: list[float] = []
        runner = PaseoRunner(sleep_fn=sleeps.append)
        disconnect = _completed(
            returncode=1,
            stderr=json.dumps({"error": {"code": "WAIT_FAILED", "message": "Transport closed (code 1006)"}}),
        )
        settled = _completed(stdout=json.dumps({"id": "agt-1", "status": "idle", "exitCode": 0}))
        with patch("factory.runner.paseo.subprocess.run", side_effect=[disconnect, settled]) as mock_wait:
            status = runner.wait("agt-1", 600)
        self.assertEqual(status.agent_id, "agt-1")
        self.assertEqual(status.status, "idle")
        self.assertEqual(status.exit_code, 0)
        self.assertEqual(mock_wait.call_count, 2)
        self.assertEqual(sleeps, [2.0])

    def test_wait_retries_once_on_transient_disconnect_and_raises_when_exhausted(self) -> None:
        sleeps: list[float] = []
        runner = PaseoRunner(sleep_fn=sleeps.append)
        disconnect = _completed(
            returncode=1,
            stderr=json.dumps({"error": {"code": "WAIT_FAILED", "message": "Transport closed (code 1006)"}}),
        )
        with (
            patch("factory.runner.paseo.subprocess.run", side_effect=[disconnect, disconnect]) as mock_wait,
            self.assertRaises(RunnerError) as ctx,
        ):
            runner.wait("agt-1", 600)
        self.assertEqual(ctx.exception.code, "RUNNER_UNAVAILABLE")
        self.assertEqual(mock_wait.call_count, 2)
        self.assertEqual(sleeps, [2.0])

    def test_wait_does_not_retry_non_transport_wait_failure(self) -> None:
        sleeps: list[float] = []
        runner = PaseoRunner(sleep_fn=sleeps.append)
        non_transport = _completed(
            returncode=1,
            stderr=json.dumps({"error": {"code": "WAIT_FAILED", "message": "agent not found"}}),
        )
        with (
            patch("factory.runner.paseo.subprocess.run", return_value=non_transport) as mock_wait,
            self.assertRaises(RunnerError) as ctx,
        ):
            runner.wait("agt-1", 600)
        self.assertEqual(ctx.exception.code, "RUNNER_UNAVAILABLE")
        self.assertEqual(mock_wait.call_count, 1)
        self.assertEqual(sleeps, [])


if __name__ == "__main__":
    unittest.main()
