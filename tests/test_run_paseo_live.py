"""Unit tests for the lightweight isolated Paseo live runner script."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


class TestRunPaseoLiveScript(unittest.TestCase):
    def test_script_exists_and_within_300_lines(self) -> None:
        script = SCRIPTS_DIR / "run_paseo_live.py"
        self.assertTrue(script.is_file(), f"Missing {script}")
        lines = script.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 300, f"run_paseo_live.py has {len(lines)} lines (> 300)")

    def test_cli_parser_defaults_and_overrides(self) -> None:
        import run_paseo_live

        args = run_paseo_live.build_parser().parse_args([])
        self.assertEqual(args.provider, "acp-fixture")
        self.assertEqual(args.test, "tests.test_paseo_workspace_integration.LiveTests")
        self.assertFalse(args.keep_temp)
        self.assertFalse(args.dry_run)

        custom = run_paseo_live.build_parser().parse_args(
            ["--provider", "custom-p", "--test", "tests.test_paseo_workspace_integration.LiveTests.test_two_runs_real_daemon", "--dry-run"]
        )
        self.assertEqual(custom.provider, "custom-p")
        self.assertTrue(custom.dry_run)

    def test_prepare_sandbox_dir_creates_isolated_dirs_and_acp_fixture(self) -> None:
        import run_paseo_live

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            layout = run_paseo_live.prepare_sandbox_dir(root, provider="acp-fixture")
            for key in ("home", "paseo_home", "tmp", "bin"):
                self.assertTrue(layout[key].is_dir(), key)
            fixture = layout["bin"] / "acp-fixture"
            self.assertTrue(fixture.is_file())
            self.assertTrue(os.access(fixture, os.X_OK))

    def test_build_bwrap_command_enforces_single_layer_isolation_without_host_home(self) -> None:
        import run_paseo_live

        host_home = Path("/home/example-user")
        repo_root = host_home / "code" / "software-factory"
        with tempfile.TemporaryDirectory() as td:
            sandbox_root = Path(td).resolve()
            cmd = run_paseo_live.build_bwrap_command(
                repo_root=repo_root,
                sandbox_root=sandbox_root,
                provider="acp-fixture",
                test_target="tests.test_paseo_workspace_integration.LiveTests",
                bwrap_bin="/usr/bin/bwrap",
                python_bin="/usr/bin/python3",
                host_home=host_home,
            )

        self.assertEqual(cmd[0], "/usr/bin/bwrap")
        for flag in ("--unshare-net", "--unshare-pid", "--clearenv", "--die-with-parent"):
            self.assertIn(flag, cmd)

        # Repo root must be mounted read-only at /workspace, never writable --bind
        ro_binds = [(cmd[i + 1], cmd[i + 2]) for i, tok in enumerate(cmd) if tok == "--ro-bind"]
        rw_binds = [(cmd[i + 1], cmd[i + 2]) for i, tok in enumerate(cmd) if tok == "--bind"]
        self.assertIn((str(repo_root), "/workspace"), ro_binds)
        self.assertEqual(rw_binds, [(str(sandbox_root), "/sandbox")])

        # Host home & production configs must never be mounted
        for src, dst in ro_binds + rw_binds:
            self.assertNotEqual(src, str(host_home))
            self.assertNotEqual(dst, str(host_home))
            self.assertNotIn(".paseo", src)
            self.assertNotIn(".config", src)

        # Environment variables inside bwrap point strictly to /sandbox
        env_pairs = {cmd[i + 1]: cmd[i + 2] for i, tok in enumerate(cmd) if tok == "--setenv"}
        self.assertEqual(env_pairs["HOME"], "/sandbox/home")
        self.assertEqual(env_pairs["PASEO_HOME"], "/sandbox/paseo_home")
        self.assertEqual(env_pairs["TMPDIR"], "/sandbox/tmp")
        self.assertEqual(env_pairs["PYTHONPATH"], "/workspace")
        self.assertEqual(env_pairs["FACTORY_PASEO_INTEGRATION"], "1")
        self.assertEqual(env_pairs["FACTORY_PASEO_SANDBOX"], "disposable")
        self.assertEqual(env_pairs["FACTORY_PASEO_TEST_PROVIDER"], "acp-fixture")
        self.assertNotIn(str(host_home), env_pairs["HOME"])
        self.assertNotIn(str(host_home), env_pairs["PASEO_HOME"])

        # Command executes LiveTests via unittest
        sep = cmd.index("--")
        self.assertEqual(
            cmd[sep + 1 :],
            ["/usr/bin/python3", "-W", "error", "-m", "unittest", "tests.test_paseo_workspace_integration.LiveTests", "-v"],
        )
        self.assertEqual(env_pairs.get("FACTORY_PASEO_ACP_FIXTURE_CMD"), "/sandbox/bin/acp-fixture")

    def test_build_bwrap_command_mounts_opt_paseo_root_and_omits_fixture_for_custom_provider(self) -> None:
        import run_paseo_live

        host_home = Path("/home/example-user")
        repo_root = host_home / "code" / "software-factory"
        with tempfile.TemporaryDirectory() as td:
            sandbox_root = Path(td).resolve()
            fake_opt = sandbox_root / "opt" / "Paseo" / "resources" / "bin"
            fake_opt.mkdir(parents=True)
            fake_paseo = fake_opt / "paseo"
            fake_paseo.write_text("#!/bin/sh\n", encoding="utf-8")
            with (
                patch.object(run_paseo_live, "_resolve_paseo_ro_root", return_value=Path("/opt/Paseo")),
                patch.object(Path, "exists", return_value=True),
            ):
                cmd = run_paseo_live.build_bwrap_command(
                    repo_root=repo_root,
                    sandbox_root=sandbox_root,
                    provider="codex",
                    bwrap_bin="/usr/bin/bwrap",
                    python_bin="/usr/bin/python3",
                    paseo_bin="/usr/bin/paseo",
                    host_home=host_home,
                )
        ro_binds = [(cmd[i + 1], cmd[i + 2]) for i, tok in enumerate(cmd) if tok == "--ro-bind"]
        env_pairs = {cmd[i + 1]: cmd[i + 2] for i, tok in enumerate(cmd) if tok == "--setenv"}
        self.assertIn(("/opt/Paseo", "/opt/Paseo"), ro_binds)
        self.assertNotIn("FACTORY_PASEO_ACP_FIXTURE_CMD", env_pairs)

    def test_acp_fixture_accepts_factory_notify_without_executing_commands(self) -> None:
        import run_paseo_live

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            layout = run_paseo_live.prepare_sandbox_dir(root)
            fixture = layout["bin"] / "acp-fixture"
            marker = root / "should-not-exist"
            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(root)}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": "s-1",
                        "prompt": [
                            {
                                "type": "text",
                                "text": f"[factory-notify] PROGRESS\nRun exactly once in the initial directory: sh /tmp/x && touch {marker}",
                            }
                        ],
                    },
                },
            ]
            proc = subprocess.run(
                [sys.executable, str(fixture)],
                input="\n".join(json.dumps(r) for r in reqs) + "\n",
                text=True,
                capture_output=True,
                check=True,
            )
            replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(len(replies), 3)
            self.assertNotIn("error", replies[2])
            self.assertEqual(replies[2]["result"]["stopReason"], "end_turn")
            self.assertFalse(marker.exists())

    def test_select_sandbox_python_skips_venv_in_home_and_verifies_version(self) -> None:
        import run_paseo_live

        host_home = Path("/home/example-user")
        venv_py = str(host_home / ".venv" / "bin" / "python3")
        with (
            patch.object(Path, "is_file", side_effect=lambda self=None: True),
            patch.object(
                run_paseo_live.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["/usr/bin/python3"], 0, "", ""),
            ) as mock_run,
        ):
            chosen = run_paseo_live.select_sandbox_python(
                candidates=(venv_py, "/usr/bin/python3"),
                host_home=host_home,
            )
        self.assertEqual(chosen, "/usr/bin/python3")
        mock_run.assert_called_once()

    def test_validate_isolation_args_rejects_host_home_mount_or_missing_guards(self) -> None:
        import run_paseo_live

        host_home = Path("/home/example-user")
        repo_root = host_home / "code" / "software-factory"
        bad_home_cmd = [
            "/usr/bin/bwrap", "--unshare-net", "--clearenv",
            "--ro-bind", str(repo_root), "/workspace",
            "--bind", str(host_home), str(host_home),
            "--", "/usr/bin/python3",
        ]
        with self.assertRaises(ValueError):
            run_paseo_live.validate_isolation_args(bad_home_cmd, host_home=host_home, repo_root=repo_root)

        bad_net_cmd = [
            "/usr/bin/bwrap", "--clearenv",
            "--ro-bind", str(repo_root), "/workspace",
            "--bind", "/tmp/sb", "/sandbox",
            "--", "/usr/bin/python3",
        ]
        with self.assertRaises(ValueError):
            run_paseo_live.validate_isolation_args(bad_net_cmd, host_home=host_home, repo_root=repo_root)

    def test_main_propagates_returncode_and_cleans_up_temp_dir(self) -> None:
        import run_paseo_live

        observed_sandbox: list[Path] = []

        def fake_run(cmd: list[str], **_kw):
            idx = cmd.index("--bind")
            sb = Path(cmd[idx + 1])
            observed_sandbox.append(sb)
            self.assertTrue(sb.is_dir())
            return subprocess.CompletedProcess(cmd, 42)

        with (
            patch.object(run_paseo_live.Path, "home", return_value=Path("/nonexistent-example-home")),
            patch.object(run_paseo_live, "select_sandbox_python", return_value="/usr/bin/python3"),
            patch.object(run_paseo_live.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
            patch.object(run_paseo_live.subprocess, "run", side_effect=fake_run),
        ):
            rc = run_paseo_live.main([])

        self.assertEqual(rc, 42)
        self.assertEqual(len(observed_sandbox), 1)
        self.assertFalse(observed_sandbox[0].exists())


if __name__ == "__main__":
    unittest.main()
