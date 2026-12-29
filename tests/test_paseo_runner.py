"""Unit tests for L3 PaseoRunner and runner factory registry (100% mocked subprocess)."""

from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from factory.models import AgentLaunchSpec, AgentStatus, RepoConfig, RunnerConfig
from factory.runner import (
    create_runner,
    register_runner,
    unregister_runner,
)
from factory.runner.base import AgentRunner, RunnerError
from factory.runner.paseo import PaseoRunner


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
            {"provider": "codex", "status": "available", "modes": "Read Only, Full Access"},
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
                provider_modes={"codex": "full access", "claude": "AUTO"},
                stage_overrides={"planning": {"thinking": "high", "mode": "read only"}},
            ),
        )
        repo_b = RepoConfig(
            name="repo-b",
            root="/tmp/repo-b",
            runner=RunnerConfig(
                default_provider="codex",
                default_thinking="low",
                provider_modes={"codex": "Full Access"},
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
            {"provider": "codex", "status": "available", "modes": "Read Only, Full Access"},
            {"provider": "claude", "status": "available", "modes": ["auto", "plan"]},
        ]
        models_payload = [{"id": "gpt-5.4", "model": "GPT 5.4", "thinkingOptionIds": ["medium"]}]
        repo = RepoConfig(
            name="demo",
            root="/tmp/demo",
            runner=RunnerConfig(
                default_provider="codex",
                provider_modes={"codex": "Full Access", "claude": "stale-mode"},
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
                provider_modes={"codex": "full access"},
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


if __name__ == "__main__":
    unittest.main()
