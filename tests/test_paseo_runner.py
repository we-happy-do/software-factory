"""Unit tests for L3 PaseoRunner and runner factory registry (100% mocked subprocess)."""

from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from factory.models import AgentLaunchSpec, AgentStatus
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


if __name__ == "__main__":
    unittest.main()
