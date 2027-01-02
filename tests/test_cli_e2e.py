"""End-to-end and contract tests for L4 CLI (`factory/cli.py`)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from factory.git_ops import prepare_worktree
from factory.models import ActiveAgentRef, EscalationInfo, IntakeSpec, RunState
from factory.queue_store import is_pid_alive
from factory.runner import register_runner, unregister_runner
from factory.scm import register_scm_adapter, unregister_scm_adapter
from factory.states import State
from factory.store import RunStore

_VALID_DESIGN_MD = """# Approved Design

## Intent
Implement feature cleanly.

## Goals / Non-Goals
- Goal: deliver requested behavior.
- Non-Goal: unrelated refactors.

## Constraints
- Standard library only.

## Approaches
- Approach A (selected): direct minimal implementation.
- Approach B: alternative abstraction.

## What's Left to the Builder
- Helper naming and test structure.
"""


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def _init_git_repo(repo_dir: Path, *, configure: bool = True) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_git(repo_dir, "init", "-b", "main")
    _run_git(repo_dir, "config", "user.name", "Test User")
    _run_git(repo_dir, "config", "user.email", "test@example.com")
    (repo_dir / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    ratchet = repo_dir / "tests" / "arch" / "ratchet-baseline.json"
    ratchet.parent.mkdir(parents=True, exist_ok=True)
    ratchet.write_text('{"defaultMaxSourceLines": 500}\n', encoding="utf-8")
    _run_git(repo_dir, "add", "-A")
    _run_git(repo_dir, "commit", "-m", "chore: init demo repo")
    if configure:
        (repo_dir / ".factory").mkdir()
        (repo_dir / ".factory/repo.json").write_text('{"commands":{"check":["true"]}}')
    return repo_dir


def _invoke_cli(argv: list[str]) -> tuple[int, dict[str, object], str]:
    from factory import cli

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(argv)
    raw = buf.getvalue()
    lines = raw.splitlines()
    if len(lines) > 30:
        raise AssertionError(f"CLI stdout exceeded 30 lines ({len(lines)} lines):\n{raw}")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise AssertionError(f"CLI stdout must be a JSON object, got {type(parsed).__name__}")
    return rc, parsed, raw


def _wait_for_pid_exit(pid: int, timeout_sec: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        # Reap if direct child (in case test spawned it)
        with contextlib.suppress(ChildProcessError, OSError):
            waited_pid, _ = os.waitpid(pid, os.WNOHANG)
            if waited_pid == pid:
                return True
        if not is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return False


class _RecordingAbortRunner:
    def __init__(self) -> None:
        self.stopped: list[str] = []

    def launch(self, spec: object) -> str:
        raise AssertionError("launch should not be called in abort test")

    def wait(self, agent_id: str, timeout_sec: int) -> object:
        raise AssertionError("wait should not be called in abort test")

    def inspect(self, agent_id: str) -> object:
        raise AssertionError("inspect should not be called in abort test")

    def logs(self, agent_id: str, tail: int = 40) -> str:
        return ""

    def stop(self, agent_id: str) -> None:
        self.stopped.append(agent_id)

    def archive(self, agent_id: str) -> None:
        return None

    def check_daemon_health(self) -> tuple[bool, str]:
        return True, "stub daemon healthy"


class _HealthySCMStub:
    def __init__(self, *, ok: bool = True, detail: str = "gh authenticated") -> None:
        self.ok = ok
        self.detail = detail
        self.auth_calls = 0

    def check_auth_health(self) -> tuple[bool, str]:
        self.auth_calls += 1
        return self.ok, self.detail


class _HealthRunnerStub:
    def __init__(
        self,
        *,
        ok: bool = True,
        detail: str = "paseo daemon running",
        config_ok: bool = True,
        config_detail: str = "paseo runner configs valid",
    ) -> None:
        self.ok = ok
        self.detail = detail
        self.config_ok = config_ok
        self.config_detail = config_detail
        self.called = 0
        self.config_called = 0

    def check_daemon_health(self) -> tuple[bool, str]:
        self.called += 1
        return self.ok, self.detail

    def check_runner_configs(self, repo_configs: list[object]) -> tuple[bool, str]:
        self.config_called += 1
        return self.config_ok, self.config_detail


class TestFactoryCLIE2E(unittest.TestCase):
    def setUp(self):
        queue = tempfile.TemporaryDirectory(prefix="sf-cli-queue-")
        self.addCleanup(queue.cleanup)
        env = mock.patch.dict(os.environ, FACTORY_QUEUE_DIR=queue.name)
        env.start()
        self.addCleanup(env.stop)

    @unittest.skipUnless(sys.platform == "linux", "Linux zombie detection")
    def test_non_child_exit_before_parent_reaps(self):
        script = """
import os, subprocess, sys
child = subprocess.Popen(["true"])
os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
print(child.pid, flush=True)
sys.stdin.readline()
child.wait()
"""
        with subprocess.Popen(
            [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        ) as parent:
            try:
                self.assertTrue(_wait_for_pid_exit(int(parent.stdout.readline()), timeout_sec=0.3))
            finally:
                parent.communicate("\n", timeout=3)

    def test_cli_init_freeze_status_outputs_compact_json(self) -> None:
        with (
            tempfile.TemporaryDirectory(prefix="sf-cli-init-") as tmp,
            mock.patch.dict(os.environ, FACTORY_QUEUE_DIR=str(Path(tmp) / "queue")),
        ):
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "demo-repo")
            design_src = tmp_path / "approved-design.md"
            design_src.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            # 1. init via CLI flags
            rc, out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Add feature X",
                    "--summary",
                    "Summary for feature X",
                    "--ui-touched",
                    "--acceptance",
                    "Criterion 1",
                    "--acceptance",
                    "Criterion 2",
                    "--design-file",
                    str(design_src),
                ]
            )
            self.assertEqual(rc, 0, out)
            self.assertTrue(out["ok"])
            self.assertEqual(out["state"], State.DESIGNING.value)
            run_dir = Path(str(out["run_dir"]))
            self.assertTrue((run_dir / "intake.json").is_file())
            self.assertTrue((run_dir / "state.json").is_file())
            self.assertTrue((run_dir / "design.md").is_file())
            self.assertEqual(_run_git(repo_dir, "status", "--porcelain"), "")

            intake = RunStore(run_dir).load_intake()
            self.assertTrue(intake.ui_touched)
            self.assertEqual(intake.acceptance_criteria, ["Criterion 1", "Criterion 2"])

            # 2. freeze transitions DESIGNING -> DESIGN_FROZEN
            rc, freeze_out, _ = _invoke_cli(
                ["freeze", "--run", str(run_dir), "--frozen-by", "human"]
            )
            self.assertEqual(rc, 0, freeze_out)
            self.assertTrue(freeze_out["ok"])
            self.assertEqual(freeze_out["state"], State.DESIGN_FROZEN.value)
            self.assertEqual(freeze_out["frozen_by"], "human")

            store = RunStore(run_dir)
            frozen_intake = store.load_intake()
            frozen_state = store.load_state()
            self.assertTrue(frozen_intake.design.frozen)
            self.assertEqual(frozen_intake.design.frozen_by, "human")
            self.assertTrue(bool(frozen_intake.design.frozen_at))
            self.assertEqual(frozen_state.state, State.DESIGN_FROZEN)

            # 3. init via external --intake JSON (future github_issue source contract)
            issue_design = tmp_path / "issue-design.md"
            issue_design.write_text(_VALID_DESIGN_MD, encoding="utf-8")
            intake_json_path = tmp_path / "github-issue-intake.json"
            intake_json_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "run_id": "gh-issue-42",
                        "created_at": "2026-12-28T07:00:00Z",
                        "source": {
                            "type": "github_issue",
                            "ref": "#42",
                            "author": "octocat",
                            "external_url": "https://github.com/example/demo-repo/issues/42",
                            "metadata": {"labels": ["factory-auto"]},
                        },
                        "target_repo": {
                            "name": "demo-repo",
                            "root": str(repo_dir),
                            "base_branch": "main",
                        },
                        "title": "Fix issue #42",
                        "summary": "Triggered from GitHub issue",
                        "ui_touched": False,
                        "acceptance_criteria": ["Issue #42 resolved"],
                        "design": {
                            "spec_path": str(issue_design),
                            "frozen": True,
                            "frozen_by": "policy",
                            "frozen_at": "2026-12-28T07:01:00Z",
                        },
                    }
                ),
                encoding="utf-8",
            )
            rc, issue_out, _ = _invoke_cli(["init", "--intake", str(intake_json_path)])
            self.assertEqual(rc, 0, issue_out)
            self.assertTrue(issue_out["ok"])
            self.assertEqual(issue_out["run_id"], "gh-issue-42")
            self.assertEqual(issue_out["state"], State.DESIGN_FROZEN.value)
            self.assertEqual(issue_out["source_type"], "github_issue")

            issue_store = RunStore(Path(str(issue_out["run_dir"])))
            loaded_issue_intake: IntakeSpec = issue_store.load_intake()
            self.assertEqual(loaded_issue_intake.source.type, "github_issue")
            self.assertEqual(loaded_issue_intake.source.ref, "#42")
            self.assertTrue(loaded_issue_intake.design.frozen)

            # 4. status --run and status --repo
            rc, st_run, _ = _invoke_cli(["status", "--run", str(run_dir)])
            self.assertEqual(rc, 0, st_run)
            self.assertTrue(st_run["ok"])
            self.assertEqual(st_run["run_id"], out["run_id"])
            self.assertEqual(st_run["state"], State.DESIGN_FROZEN.value)
            for key in (
                "pr_url",
                "head_sha",
                "budgets",
                "escalation",
                "active_agent",
                "updated_at",
            ):
                self.assertIn(key, st_run)

            rc, st_repo, _ = _invoke_cli(["status", "--repo", str(repo_dir)])
            self.assertEqual(rc, 0, st_repo)
            self.assertTrue(st_repo["ok"])
            self.assertEqual(st_repo["count"], 2)

            # 5. Error case: freeze with missing design fails closed; freeze --design-file succeeds
            rc_err, init_empty, _ = _invoke_cli(
                ["init", "--repo", str(repo_dir), "--title", "Missing design test"]
            )
            self.assertEqual(rc_err, 0)
            rc_f, err_out, _ = _invoke_cli(["freeze", "--run", str(init_empty["run_dir"])])
            self.assertNotEqual(rc_f, 0)
            self.assertFalse(err_out["ok"])
            self.assertTrue(bool(err_out.get("error_code")))
            self.assertTrue(bool(err_out.get("message")))

            rc_f2, freeze_with_file, _ = _invoke_cli(
                [
                    "freeze",
                    "--run",
                    str(init_empty["run_dir"]),
                    "--design-file",
                    str(design_src),
                    "--frozen-by",
                    "policy",
                ]
            )
            self.assertEqual(rc_f2, 0, freeze_with_file)
            self.assertEqual(freeze_with_file["state"], State.DESIGN_FROZEN.value)
            self.assertEqual(freeze_with_file["frozen_by"], "policy")

            # 6. Invalid CLI arguments produce structured JSON error and non-zero exit code
            rc_bad, bad_out, _ = _invoke_cli(["status"])
            self.assertNotEqual(rc_bad, 0)
            self.assertFalse(bad_out["ok"])
            self.assertEqual(bad_out["error_code"], "INVALID_ARGUMENTS")

            # 7. init --use-existing-worktree preserves user-owned worktree metadata
            user_wt = tmp_path / "user-wt"
            _run_git(repo_dir, "worktree", "add", "-b", "feat/user-wt", str(user_wt), "main")
            rc_wt, wt_out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Existing worktree run",
                    "--use-existing-worktree",
                    str(user_wt),
                ]
            )
            self.assertEqual(rc_wt, 0, wt_out)
            wt_state = RunStore(Path(str(wt_out["run_dir"]))).load_state()
            self.assertEqual(wt_state.worktree_path, str(user_wt.resolve()))
            self.assertFalse(wt_state.created_worktree_by_factory)

    def test_cli_run_detach_spawns_background_worker_and_returns_pid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-detach-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "detach-repo")
            design_src = tmp_path / "design.md"
            design_src.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            rc, init_out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Detach smoke test",
                    "--design-file",
                    str(design_src),
                ]
            )
            self.assertEqual(rc, 0, init_out)
            run_dir = Path(str(init_out["run_dir"]))
            rc, freeze_out, _ = _invoke_cli(["freeze", "--run", str(run_dir)])
            self.assertEqual(rc, 0, freeze_out)

            with mock.patch.dict(
                os.environ,
                {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue")},
            ):
                rc, detach_out, _ = _invoke_cli(["run", "--run", str(run_dir), "--detach"])
            self.assertEqual(rc, 0, detach_out)
            self.assertTrue(detach_out["ok"])
            self.assertEqual(detach_out["run_id"], init_out["run_id"])
            pid = detach_out["pid"]
            self.assertIsInstance(pid, int)
            assert isinstance(pid, int)
            self.assertGreater(pid, 0)
            log_path = Path(str(detach_out["log_path"]))
            self.assertEqual(log_path, run_dir / "logs" / "worker.log")

            exited = _wait_for_pid_exit(pid, timeout_sec=10.0)
            self.assertTrue(exited, f"Detached worker pid={pid} did not finish within timeout")
            self.assertTrue(log_path.is_file(), "worker.log was not created")
            log_text = log_path.read_text(encoding="utf-8").strip()
            self.assertTrue(bool(log_text), "worker.log is empty")
            worker_json = json.loads(log_text)
            self.assertIn("run_id", worker_json)

            final_state = RunStore(run_dir).load_state()
            self.assertNotEqual(final_state.state, State.DESIGN_FROZEN)

    def test_cli_resume_and_abort_flags(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-resume-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "resume-repo")
            design_src = tmp_path / "design.md"
            design_src.write_text("# Resume Test Design\n", encoding="utf-8")
            rc, init_out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Resume and abort test",
                    "--design-file",
                    str(design_src),
                ]
            )
            self.assertEqual(rc, 0, init_out)
            run_dir = Path(str(init_out["run_dir"]))
            store = RunStore(run_dir)
            wt_dir = prepare_worktree(repo_dir, run_dir.name, "resume-test", "main").worktree_path
            # Modify ratchet file in worktree so --allow-ratchet-once computes real fingerprint
            ratchet_file = wt_dir / "tests" / "arch" / "ratchet-baseline.json"
            ratchet_file.write_text('{"defaultMaxSourceLines": 520}\n', encoding="utf-8")

            st = store.load_state()
            st.state = State.ESCALATED
            st.worktree_path = str(wt_dir)
            st.branch = "factory/resume-test"
            st.pr_number = 7
            st.pr_url = "https://github.com/example/resume-repo/pull/7"
            st.created_worktree_by_factory = True
            st.escalation = EscalationInfo(
                code="BUDGET_EXHAUSTED",
                reason="review_rounds budget exhausted (3/3)",
                paused_from_state=State.REVIEWING,
            )
            store.save_state(st)

            decision_file = tmp_path / "decision.md"
            decision_file.write_text("Approved ratchet bump + extra round.\n", encoding="utf-8")

            with mock.patch.dict(
                os.environ,
                {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue")},
            ):
                rc, res_out, _ = _invoke_cli(
                    [
                        "resume",
                        "--run",
                        str(run_dir),
                        "--decision-file",
                        str(decision_file),
                        "--note",
                        "Proceed with reverify",
                        "--extra-rounds",
                        "2",
                        "--allow-ratchet-once",
                        "--reverify",
                        "--detach",
                    ]
                )
            self.assertEqual(rc, 0, res_out)
            self.assertTrue(res_out["ok"])
            self.assertEqual(res_out["state"], State.REVERIFYING.value)
            self.assertTrue(bool(res_out["allowed_ratchet_fingerprint"]))
            self.assertIn("Proceed with reverify", str(res_out["pending_human_decision"]))
            self.assertIn(str(decision_file.resolve()), str(res_out["pending_human_decision"]))
            self.assertEqual(res_out["extra_budgets"]["review_rounds"], 2)
            pid = res_out["pid"]
            self.assertIsInstance(pid, int)
            assert isinstance(pid, int)
            self.assertTrue(_wait_for_pid_exit(pid, timeout_sec=10.0))

            # Prepare active_agent + live dummy background process for abort test
            st2: RunState = store.load_state()
            st2.state = State.IMPLEMENTING
            st2.worktree_path = str(wt_dir)
            st2.created_worktree_by_factory = True
            st2.active_agent = ActiveAgentRef(
                agent_id="agent-abort-1",
                state=State.IMPLEMENTING,
                round_num=1,
            )
            store.save_state(st2)

            # Spawn a dummy worker holding worker.lock (flock-verified active worker)
            locker_code = (
                "import fcntl, os, sys, time; "
                "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600); "
                "fcntl.flock(fd, fcntl.LOCK_EX); "
                "os.ftruncate(fd, 0); os.lseek(fd, 0, os.SEEK_SET); "
                "os.write(fd, f'pid={os.getpid()}\\n'.encode('ascii')); "
                "sys.stdout.write('locked\\n'); sys.stdout.flush(); "
                "time.sleep(30)"
            )
            sleeper = subprocess.Popen(
                [sys.executable, "-c", locker_code, str(store.lock_path)],
                stdout=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            assert sleeper.stdout is not None
            self.assertEqual(sleeper.stdout.readline().strip(), "locked")
            sleeper.stdout.close()

            abort_runner = _RecordingAbortRunner()
            register_runner("paseo", lambda **_: abort_runner)
            try:
                with (
                    mock.patch.dict(os.environ, {"FACTORY_QUEUE_DIR": str(tmp_path / "queue")}),
                    mock.patch(
                        "factory.cli.queue_relay.on_worker_exit",
                        return_value={"auto_pull": None, "dispatched": []},
                    ),
                ):
                    rc, ab_out, _ = _invoke_cli(
                        ["abort", "--run", str(run_dir), "--reason", "operator cancelled"]
                    )
            finally:
                unregister_runner("paseo")
                if sleeper.poll() is None:
                    sleeper.kill()
                sleeper.wait(timeout=5)

            self.assertEqual(rc, 0, ab_out)
            self.assertTrue(ab_out["ok"])
            self.assertEqual(ab_out["state"], State.ABORTED.value)
            self.assertEqual(ab_out["terminated_pid"], sleeper.pid)
            self.assertEqual(abort_runner.stopped, ["agent-abort-1"])
            self.assertTrue(_wait_for_pid_exit(sleeper.pid, timeout_sec=5.0))
            self.assertFalse(wt_dir.exists(), "Factory-created worktree should be removed on abort")

    def test_cli_doctor_reports_structured_checks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-doctor-") as tmp:
            tmp_path = Path(tmp)
            csr_dir = tmp_path / "code-swarm-review"
            csr_dir.mkdir()
            cfg_path = tmp_path / "repos.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {
                            "csr": {"home": str(csr_dir)},
                        },
                        "repos": {},
                    }
                ),
                encoding="utf-8",
            )

            scm_ok = _HealthySCMStub(ok=True, detail="gh authenticated as octocat")
            runner_ok = _HealthRunnerStub(ok=True, detail="paseo daemon running")
            register_scm_adapter("github", lambda **_: scm_ok)
            register_runner("paseo", lambda **_: runner_ok)
            fake_git = subprocess.CompletedProcess(
                args=["git", "--version"], returncode=0, stdout="git version 2.43.0\n", stderr=""
            )
            try:
                with mock.patch("factory.cli.subprocess.run", return_value=fake_git):
                    rc, out, _ = _invoke_cli(["doctor", "--config", str(cfg_path)])
                    config = json.loads(cfg_path.read_text(encoding="utf-8"))
                    config["repos"]["traceboard"] = {
                        "root": str(tmp_path),
                        "ui_evidence": {"protocol_version": 1, "embed_in_pr_body": True},
                    }
                    cfg_path.write_text(json.dumps(config), encoding="utf-8")
                    rc_v1, out_v1, _ = _invoke_cli(["doctor", "--config", str(cfg_path)])
                    self.assertEqual(rc_v1, 0, out_v1)
            finally:
                unregister_scm_adapter("github")
                unregister_runner("paseo")

            self.assertEqual(rc, 0, out)
            self.assertTrue(out["ok"])
            self.assertEqual(scm_ok.auth_calls, 2)
            self.assertEqual(runner_ok.called, 2)
            checks = out["checks"]
            self.assertIsInstance(checks, list)
            assert isinstance(checks, list)
            check_names = {c["name"] for c in checks}
            self.assertTrue(
                {
                    "python",
                    "git",
                    "config",
                    "gh_auth",
                    "paseo_daemon",
                    "paseo_config",
                    "csr_home",
                }.issubset(check_names)
            )
            ok_by_name = {c["name"]: c for c in checks}
            self.assertTrue(ok_by_name["paseo_config"]["ok"])
            self.assertEqual(runner_ok.config_called, 2)

            # Failure scenario 0: invalid paseo runner config -> non-zero exit with paseo_config failed
            scm_cfg_fail = _HealthySCMStub(ok=True, detail="gh ok")
            runner_cfg_fail = _HealthRunnerStub(
                ok=True,
                detail="paseo daemon running",
                config_ok=False,
                config_detail="invalid mode 'bogus' for provider 'codex'",
            )
            register_scm_adapter("github", lambda **_: scm_cfg_fail)
            register_runner("paseo", lambda **_: runner_cfg_fail)
            try:
                with mock.patch("factory.cli.subprocess.run", return_value=fake_git):
                    rc_cfg_fail, out_cfg_fail, _ = _invoke_cli(
                        ["doctor", "--config", str(cfg_path)]
                    )
            finally:
                unregister_scm_adapter("github")
                unregister_runner("paseo")

            self.assertNotEqual(rc_cfg_fail, 0)
            self.assertFalse(out_cfg_fail["ok"])
            cfg_fail_checks = out_cfg_fail["checks"]
            self.assertIsInstance(cfg_fail_checks, list)
            assert isinstance(cfg_fail_checks, list)
            cfg_fail_by_name = {c["name"]: c for c in cfg_fail_checks}
            self.assertFalse(cfg_fail_by_name["paseo_config"]["ok"])
            self.assertIn("invalid mode", str(cfg_fail_by_name["paseo_config"]["detail"]))

            # Failure scenario 1: unhealthy paseo daemon + missing csr_home -> non-zero exit
            bad_cfg_path = tmp_path / "repos-bad-csr.json"
            bad_cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"csr": {"home": str(tmp_path / "missing-csr")}},
                        "repos": {},
                    }
                ),
                encoding="utf-8",
            )
            scm_fail = _HealthySCMStub(ok=True, detail="gh ok")
            runner_fail = _HealthRunnerStub(ok=False, detail="paseo daemon not running")
            register_scm_adapter("github", lambda **_: scm_fail)
            register_runner("paseo", lambda **_: runner_fail)
            try:
                with (
                    mock.patch("factory.cli.subprocess.run", return_value=fake_git),
                    mock.patch("factory.doctor.shutil.which", return_value=None),
                ):
                    rc_fail, out_fail, _ = _invoke_cli(["doctor", "--config", str(bad_cfg_path)])
            finally:
                unregister_scm_adapter("github")
                unregister_runner("paseo")

            self.assertNotEqual(rc_fail, 0)
            self.assertFalse(out_fail["ok"])
            fail_checks = out_fail["checks"]
            self.assertIsInstance(fail_checks, list)
            assert isinstance(fail_checks, list)
            by_name = {c["name"]: c for c in fail_checks}
            self.assertFalse(by_name["paseo_daemon"]["ok"])
            self.assertFalse(by_name["paseo_config"]["ok"])
            self.assertEqual(runner_fail.config_called, 0)
            self.assertFalse(by_name["csr_home"]["ok"])

            # Failure scenario 2: malformed config JSON -> non-zero exit with config check failed
            broken_cfg = tmp_path / "broken.json"
            broken_cfg.write_text("{not valid json", encoding="utf-8")
            register_scm_adapter("github", lambda **_: _HealthySCMStub(ok=True, detail="gh ok"))
            register_runner("paseo", lambda **_: _HealthRunnerStub(ok=True, detail="paseo ok"))
            try:
                with mock.patch("factory.cli.subprocess.run", return_value=fake_git):
                    rc_broken, out_broken, _ = _invoke_cli(["doctor", "--config", str(broken_cfg)])
            finally:
                unregister_scm_adapter("github")
                unregister_runner("paseo")

            self.assertNotEqual(rc_broken, 0)
            self.assertFalse(out_broken["ok"])
            broken_checks = out_broken["checks"]
            self.assertIsInstance(broken_checks, list)
            assert isinstance(broken_checks, list)
            broken_by_name = {c["name"]: c for c in broken_checks}
            self.assertFalse(broken_by_name["config"]["ok"])
            self.assertFalse(broken_by_name["paseo_config"]["ok"])

    def test_cli_freeze_rejects_already_frozen_without_mutating_design(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-freeze-guard-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "freeze-repo")
            design_v1 = tmp_path / "v1.md"
            design_v2 = tmp_path / "v2.md"
            design_v1.write_text(_VALID_DESIGN_MD, encoding="utf-8")
            design_v2.write_text("# Overwrite Attempt\n", encoding="utf-8")

            rc, init_out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Freeze immutability",
                    "--design-file",
                    str(design_v1),
                ]
            )
            self.assertEqual(rc, 0, init_out)
            run_dir = Path(str(init_out["run_dir"]))
            rc_f1, out_f1, _ = _invoke_cli(["freeze", "--run", str(run_dir)])
            self.assertEqual(rc_f1, 0, out_f1)

            rc_f2, out_f2, _ = _invoke_cli(
                ["freeze", "--run", str(run_dir), "--design-file", str(design_v2)]
            )
            self.assertNotEqual(rc_f2, 0)
            self.assertFalse(out_f2["ok"])
            self.assertEqual(
                (run_dir / "design.md").read_text(encoding="utf-8"),
                _VALID_DESIGN_MD,
            )

    def test_cli_run_detach_locked_and_abort_ignores_stale_unrelated_pid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-lock-pid-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "lock-repo")
            design_src = tmp_path / "design.md"
            design_src.write_text(_VALID_DESIGN_MD, encoding="utf-8")
            rc, init_out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Lock guard",
                    "--design-file",
                    str(design_src),
                ]
            )
            self.assertEqual(rc, 0, init_out)
            run_dir = Path(str(init_out["run_dir"]))
            self.assertEqual(_invoke_cli(["freeze", "--run", str(run_dir)])[0], 0)
            store = RunStore(run_dir)

            # 1. run --detach while worker.lock is held fails with RUN_ALREADY_LOCKED
            with (
                mock.patch.dict(
                    os.environ,
                    {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue")},
                ),
                store.acquire_lock(),
            ):
                rc_locked, out_locked, _ = _invoke_cli(["run", "--run", str(run_dir), "--detach"])
            self.assertNotEqual(rc_locked, 0)
            self.assertFalse(out_locked["ok"])
            self.assertEqual(out_locked["error_code"], "RUN_ALREADY_LOCKED")

            # 2. Stale worker.pid pointing to an unrelated process is NOT signaled on abort
            unrelated = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
            )
            (run_dir / "worker.pid").write_text(f"{unrelated.pid}\n", encoding="utf-8")
            try:
                with mock.patch.dict(
                    os.environ,
                    {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue")},
                ):
                    rc_ab, out_ab, _ = _invoke_cli(
                        ["abort", "--run", str(run_dir), "--reason", "stale pid check"]
                    )
                self.assertEqual(rc_ab, 0, out_ab)
                self.assertIsNone(out_ab["terminated_pid"])
                self.assertIsNone(
                    unrelated.poll(), "Unrelated process must not be signaled by stale worker.pid"
                )
            finally:
                if unrelated.poll() is None:
                    unrelated.kill()
                unrelated.wait(timeout=5)

    def test_cli_init_intake_rejects_traversal_and_blank_run_id_without_creating_dirs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-init-sec-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "sec-repo", configure=False)
            config = tmp_path / "repos.json"
            config.write_text('{"defaults":{"commands":{"check":["true"]}},"repos":{}}')
            for label, bad_id in (("traversal", "../../outside"), ("blank", "   ")):
                intake_file = tmp_path / f"intake-{label}.json"
                intake_file.write_text(
                    json.dumps(
                        {
                            "run_id": bad_id,
                            "target_repo": {
                                "name": "sec-repo",
                                "root": str(repo_dir),
                                "base_branch": "main",
                            },
                            "title": f"Bad {label}",
                        }
                    ),
                    encoding="utf-8",
                )
                rc, out, _ = _invoke_cli(
                    ["init", "--intake", str(intake_file), "--config", str(config)]
                )
                self.assertNotEqual(rc, 0, out)
                self.assertFalse(out["ok"])
                self.assertEqual(out["error_code"], "INVALID_RUN_ID")
                self.assertFalse((repo_dir / ".factory").exists())
                self.assertFalse((tmp_path / "outside").exists())

            # Invalid source.type or missing --use-existing-worktree fails before creating run dir
            bad_source_intake = tmp_path / "intake-bad-source.json"
            bad_source_intake.write_text(
                json.dumps(
                    {
                        "run_id": "bad-source-run",
                        "source": {"type": "unknown_bot"},
                        "target_repo": {
                            "name": "sec-repo",
                            "root": str(repo_dir),
                            "base_branch": "main",
                        },
                        "title": "Bad source",
                    }
                ),
                encoding="utf-8",
            )
            rc_t, out_t, _ = _invoke_cli(
                ["init", "--intake", str(bad_source_intake), "--config", str(config)]
            )
            self.assertNotEqual(rc_t, 0)
            self.assertFalse(out_t["ok"])
            self.assertFalse((repo_dir / ".factory" / "runs" / "bad-source-run").exists())

            rc_wt, out_wt, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Missing wt",
                    "--use-existing-worktree",
                    str(tmp_path / "no-such-wt"),
                    "--config",
                    str(config),
                ]
            )
            self.assertNotEqual(rc_wt, 0)
            self.assertEqual(out_wt["error_code"], "WORKTREE_NOT_FOUND")
            self.assertFalse((repo_dir / ".factory" / "runs").exists())

    def test_cli_init_ignores_legacy_risk_tier_and_rejects_removed_flag(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-legacy-tier-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "legacy-tier-repo")

            rc_flag, _out_flag, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Removed flag",
                    "--risk-tier",
                    "tier_a",
                ]
            )
            self.assertNotEqual(rc_flag, 0)

            legacy_tier_intake = tmp_path / "intake-legacy-tier.json"
            legacy_tier_intake.write_text(
                json.dumps(
                    {
                        "run_id": "legacy-tier-run",
                        "target_repo": {
                            "name": "legacy-tier-repo",
                            "root": str(repo_dir),
                            "base_branch": "main",
                        },
                        "title": "Legacy tier intake",
                        "risk_tier": "tier_b",
                    }
                ),
                encoding="utf-8",
            )
            rc_t, out_t, _ = _invoke_cli(["init", "--intake", str(legacy_tier_intake)])
            self.assertEqual(rc_t, 0, out_t)
            self.assertTrue(out_t["ok"])
            legacy_run_dir = repo_dir / ".factory" / "runs" / "legacy-tier-run"
            self.assertTrue((legacy_run_dir / "intake.json").is_file())
            stored_intake = json.loads((legacy_run_dir / "intake.json").read_text(encoding="utf-8"))
            self.assertNotIn("risk_tier", stored_intake)

    def test_cli_run_passes_sync_skills_script_in_non_stub_mode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-sync-script-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "sync-repo")
            design_src = tmp_path / "design.md"
            design_src.write_text(_VALID_DESIGN_MD, encoding="utf-8")
            rc, init_out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Sync script test",
                    "--design-file",
                    str(design_src),
                ]
            )
            self.assertEqual(rc, 0, init_out)
            run_dir = Path(str(init_out["run_dir"]))
            self.assertEqual(_invoke_cli(["freeze", "--run", str(run_dir)])[0], 0)
            frozen_state = RunStore(run_dir).load_state()

            fake_home = tmp_path / "home"
            default_script = fake_home / "code" / "home_repo" / "scripts" / "sync-repo-skills.sh"
            default_script.parent.mkdir(parents=True, exist_ok=True)
            default_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

            captured_kwargs: list[dict[str, object]] = []

            class _FakeEngine:
                def __init__(self, *args: object, **kwargs: object) -> None:
                    del args
                    captured_kwargs.append(dict(kwargs))

                def run_until_pause(self) -> RunState:
                    return frozen_state

            env_clean = {
                k: v
                for k, v in os.environ.items()
                if k not in {"FACTORY_TEST_STUB_MODE", "FACTORY_SYNC_SKILLS_SCRIPT"}
            }
            env_clean["HOME"] = str(fake_home)
            env_clean["FACTORY_QUEUE_DIR"] = str(tmp_path / "queue")
            register_runner("paseo", lambda **_: _RecordingAbortRunner())
            register_scm_adapter("github", lambda **_: _HealthySCMStub())
            try:
                with (
                    mock.patch.dict(os.environ, env_clean, clear=True),
                    mock.patch("factory.cli.FactoryEngine", _FakeEngine),
                    mock.patch(
                        "factory.cli.queue_relay.on_worker_exit",
                        return_value={"auto_pull": None, "dispatched": []},
                    ),
                ):
                    rc_run, out_run, _ = _invoke_cli(["run", "--run", str(run_dir)])
            finally:
                unregister_runner("paseo")
                unregister_scm_adapter("github")

            self.assertEqual(rc_run, 0, out_run)
            self.assertEqual(len(captured_kwargs), 1)
            self.assertEqual(captured_kwargs[0].get("sync_skills_script"), default_script.resolve())

    def test_progress_docs_contract(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        documents = (
            "skills/factory-deliver/SKILL.md",
            "README.md",
            "docs/wiki/runner-and-superpowers.md",
            "docs/wiki/state-machine-and-gates.md",
        )
        required = (
            "PROGRESS",
            "| 环节 | 当前进展 |",
            "| 轮次额度 | 已用 / 有效上限 |",
            "开发返工",
            "审查返工",
            "本地修复",
            "CI 修复",
            "变基",
            "heartbeat_interval_sec",
            "设为 `0`",
            "HEARTBEAT",
            "只读",
            "关键步骤",
            "WAITING_HUMAN",
            "ESCALATED",
            "MERGED",
            "PR_OPENED",
        )
        for document in documents:
            text = (repo_root / document).read_text(encoding="utf-8")
            for token in required:
                with self.subTest(document=document, token=token):
                    self.assertTrue(token in text, f"缺少进度通知契约：{token}")
            with self.subTest(document=document):
                self.assertTrue("长阶段只读心跳" not in text, "仍包含旧定时推送操作指引")

    def test_docs_and_skill_cli_contract_matches_build_parser(self) -> None:
        import argparse
        import re

        from factory.cli import build_parser

        parser = build_parser()
        subparsers_action = next(
            action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
        )
        sub_flags: dict[str, set[str]] = {}
        sub_required: dict[str, set[str]] = {}
        sub_mutex_required: dict[str, list[set[str]]] = {}

        def _collect_parser(prefix: str, sp: argparse.ArgumentParser) -> None:
            nested = next(
                (a for a in sp._actions if isinstance(a, argparse._SubParsersAction)),
                None,
            )
            if nested is not None:
                for child_name, child_sp in nested.choices.items():
                    _collect_parser(f"{prefix} {child_name}", child_sp)
                return
            flags: set[str] = set()
            req: set[str] = set()
            for act in sp._actions:
                for opt in act.option_strings:
                    if opt.startswith("--"):
                        flags.add(opt)
                        if act.required:
                            req.add(opt)
            mutex_groups: list[set[str]] = []
            for grp in getattr(sp, "_mutually_exclusive_groups", []):
                if grp.required:
                    grp_flags = {
                        opt
                        for act in grp._group_actions
                        for opt in act.option_strings
                        if opt.startswith("--")
                    }
                    if grp_flags:
                        mutex_groups.append(grp_flags)
            sub_flags[prefix] = flags
            sub_required[prefix] = req
            sub_mutex_required[prefix] = mutex_groups

        for name, subparser in subparsers_action.choices.items():
            _collect_parser(name, subparser)

        root = Path(__file__).resolve().parents[1]
        skill_doc = root / "skills" / "factory-deliver" / "SKILL.md"
        readme_doc = root / "README.md"
        doc_files = [skill_doc, readme_doc]

        texts = {p: p.read_text(encoding="utf-8") for p in doc_files}

        combined_docs = "\n".join(texts.values())
        for subcmd in sub_flags:
            self.assertIn(subcmd, combined_docs, f"Subcommand {subcmd!r} missing from docs/skills")
            self.assertIn(subcmd, texts[skill_doc], f"Subcommand {subcmd!r} missing from SKILL.md")

        cmd_re = re.compile(
            r"python3\s+-m\s+factory\.cli\s+([a-z0-9-]+|<[a-z0-9_-]+>|--help)(?:\s+([a-z0-9-]+))?([^\n`]*)"
        )
        flag_re = re.compile(r"(--[a-z][a-z0-9-]*)")
        all_known_flags = set().union(*sub_flags.values()) | {"--help"}
        matched_any_cmd = False

        def _resolve_cmd(m: re.Match[str]) -> tuple[str, str]:
            first = m.group(1)
            second = m.group(2)
            rest = m.group(3)
            if second and f"{first} {second}" in sub_flags:
                return f"{first} {second}", rest
            return first, (f" {second}{rest}" if second else rest)

        for doc_path, text in texts.items():
            normalized = text.replace("\\\n", " ")
            for match in cmd_re.finditer(normalized):
                subcmd, rest = _resolve_cmd(match)
                if subcmd in {"<subcommand>", "--help"}:
                    continue
                matched_any_cmd = True
                self.assertIn(
                    subcmd,
                    sub_flags,
                    f"Unknown subcommand {subcmd!r} referenced in {doc_path.relative_to(root)}",
                )
                used_flags = set(flag_re.findall(rest))
                allowed = sub_flags[subcmd] | {"--help"}
                for flg in used_flags:
                    self.assertIn(
                        flg,
                        allowed,
                        f"Unknown flag {flg!r} for subcommand {subcmd!r} in {doc_path.relative_to(root)}",
                    )

        self.assertTrue(
            matched_any_cmd, "Expected at least one concrete `python3 -m factory.cli` invocation"
        )

        skill_text = texts[skill_doc]
        self.assertRegex(
            skill_text,
            r"^---\n(?:[^\n]*\n)*?name:\s*factory-deliver\s*\n(?:[^\n]*\n)*?---",
            "skills/factory-deliver/SKILL.md must declare `name: factory-deliver` in YAML frontmatter",
        )
        for inline_flag in re.findall(r"`(--[a-z][a-z0-9-]*)`", skill_text):
            self.assertIn(
                inline_flag,
                all_known_flags,
                f"Unknown inline flag {inline_flag!r} in {skill_doc.relative_to(root)}",
            )

        bash_block_re = re.compile(r"```bash\n(.*?)```", re.DOTALL)
        bash_blocks = list(bash_block_re.finditer(skill_text))
        self.assertTrue(bash_blocks, "SKILL.md must contain at least one bash CLI example block")
        for block_match in bash_blocks:
            block = block_match.group(1)
            self.assertNotRegex(
                block,
                r"(?:^|\s)(?:gh|paseo)\s+",
                f"Unexpected direct gh/paseo CLI call in bash block of {skill_doc.relative_to(root)}",
            )
            normalized_block = block.replace("\\\n", " ")
            for cmd_match in cmd_re.finditer(normalized_block):
                subcmd, rest = _resolve_cmd(cmd_match)
                if subcmd in {"<subcommand>", "--help"}:
                    continue
                used_flags = set(flag_re.findall(rest))
                if "--help" in used_flags:
                    continue
                missing = sub_required[subcmd] - used_flags
                self.assertEqual(
                    missing,
                    set(),
                    f"Missing required flags {missing} for {subcmd!r} in {skill_doc.relative_to(root)}",
                )
                for grp_flags in sub_mutex_required[subcmd]:
                    self.assertTrue(
                        bool(used_flags & grp_flags),
                        f"Subcommand {subcmd!r} requires one of {sorted(grp_flags)} in {skill_doc.relative_to(root)}",
                    )

    def test_cli_handles_unicode_decode_and_os_errors_as_compact_json(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-io-err-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "demo-repo")

            # 1. Invalid UTF-8 design file on freeze emits structured JSON (no traceback)
            bad_design = tmp_path / "bad-design.md"
            bad_design.write_bytes(b"\xff\xfe\x00invalid-utf8")
            rc_init, out_init, _ = _invoke_cli(
                ["init", "--repo", str(repo_dir), "--title", "Bad UTF-8 test"]
            )
            self.assertEqual(rc_init, 0, out_init)
            run_dir = Path(str(out_init["run_dir"]))

            rc_frz, out_frz, _ = _invoke_cli(
                ["freeze", "--run", str(run_dir), "--design-file", str(bad_design)]
            )
            self.assertNotEqual(rc_frz, 0)
            self.assertFalse(out_frz["ok"])
            self.assertEqual(out_frz["error_code"], "UNICODEDECODEERROR")

            # 2. Invalid UTF-8 config file on doctor reports config ok=False cleanly
            bad_cfg = tmp_path / "bad-repos.json"
            bad_cfg.write_bytes(b"\xff\xfe\x00not-utf8")
            with (
                mock.patch("factory.cli.create_scm_adapter", return_value=_HealthySCMStub()),
                mock.patch("factory.cli.create_runner", return_value=_HealthRunnerStub()),
            ):
                rc_doc, out_doc, _ = _invoke_cli(["doctor", "--config", str(bad_cfg)])
            self.assertEqual(rc_doc, 1)
            self.assertFalse(out_doc["ok"])
            checks = out_doc["checks"]
            assert isinstance(checks, list)
            checks_by_name = {c["name"]: c for c in checks}
            self.assertFalse(checks_by_name["config"]["ok"])

            # 3. OSError during CLI handler emits structured JSON (no traceback)
            with mock.patch("factory.cli._cmd_status", side_effect=PermissionError("denied")):
                rc_os, out_os, _ = _invoke_cli(["status", "--run", str(run_dir)])
            self.assertEqual(rc_os, 1)
            self.assertFalse(out_os["ok"])
            self.assertEqual(out_os["error_code"], "PERMISSIONERROR")

    def test_cli_freeze_and_pre_frozen_intake_reject_incomplete_design(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-design-guard-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "guard-repo")

            incomplete_design = tmp_path / "incomplete.md"
            incomplete_design.write_text(
                "# Incomplete\n\n## Intent\nOnly intent.\n\n## Goals / Non-Goals\nGoals.\n",
                encoding="utf-8",
            )
            empty_section_design = tmp_path / "empty-section.md"
            empty_section_design.write_text(
                "# Empty Section\n\n"
                "## Intent\nIntent.\n\n"
                "## Goals / Non-Goals\nGoals.\n\n"
                "## Constraints\n<!-- placeholder only -->\n\n"
                "## Approaches\nA vs B.\n\n"
                "## What's Left to the Builder\nDetails.\n",
                encoding="utf-8",
            )

            # 1. freeze rejects empty / comment-only design
            rc_init, out_init, _ = _invoke_cli(
                ["init", "--repo", str(repo_dir), "--title", "Incomplete design test"]
            )
            self.assertEqual(rc_init, 0, out_init)
            run_dir = Path(str(out_init["run_dir"]))

            comment_only = tmp_path / "comment-only.md"
            comment_only.write_text("<!-- placeholder only -->\n   \n", encoding="utf-8")
            rc_f1, out_f1, _ = _invoke_cli(
                ["freeze", "--run", str(run_dir), "--design-file", str(comment_only)]
            )
            self.assertNotEqual(rc_f1, 0)
            self.assertFalse(out_f1["ok"])

            # 2. pre-frozen intake rejects comment-only design without creating run dir
            intake_file = tmp_path / "prefrozen-empty.json"
            intake_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "run_id": "prefrozen-empty",
                        "target_repo": {
                            "name": "guard-repo",
                            "root": str(repo_dir),
                            "base_branch": "main",
                        },
                        "title": "Pre-frozen empty",
                        "design": {
                            "spec_path": str(comment_only),
                            "frozen": True,
                            "frozen_by": "policy",
                        },
                    }
                ),
                encoding="utf-8",
            )
            rc_pf, out_pf, _ = _invoke_cli(["init", "--intake", str(intake_file)])
            self.assertNotEqual(rc_pf, 0)
            self.assertFalse(out_pf["ok"])
            self.assertFalse((repo_dir / ".factory" / "runs" / "prefrozen-empty").exists())

    def test_cli_freeze_invalid_design_file_preserves_existing_design(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-freeze-preserve-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "preserve-repo")
            valid_design = tmp_path / "valid.md"
            valid_content = _VALID_DESIGN_MD
            valid_design.write_text(valid_content, encoding="utf-8")

            rc_init, out_init, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Preserve design on failed freeze",
                    "--design-file",
                    str(valid_design),
                ]
            )
            self.assertEqual(rc_init, 0, out_init)
            run_dir = Path(str(out_init["run_dir"]))
            dest_design = run_dir / "design.md"
            self.assertEqual(dest_design.read_text(encoding="utf-8"), valid_content)

            bad_design = tmp_path / "bad.md"
            bad_design.write_text("<!-- empty placeholder -->\n   \n", encoding="utf-8")
            rc_f, out_f, _ = _invoke_cli(
                ["freeze", "--run", str(run_dir), "--design-file", str(bad_design)]
            )
            self.assertNotEqual(rc_f, 0)
            self.assertFalse(out_f["ok"])
            self.assertEqual(dest_design.read_text(encoding="utf-8"), valid_content)

    def test_cli_init_status_and_resume_caller_agent_id_binding(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-caller-agent-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "caller-repo")
            clean_env = {k: v for k, v in os.environ.items() if k != "PASEO_AGENT_ID"}

            # 1. init with PASEO_AGENT_ID="  agt-env-1  " -> trimmed origin_agent_id & default caller_agent_id
            with mock.patch.dict(
                os.environ, {**clean_env, "PASEO_AGENT_ID": "  agt-env-1  "}, clear=True
            ):
                rc, out, _ = _invoke_cli(
                    ["init", "--repo", str(repo_dir), "--title", "Env capture"]
                )
            self.assertEqual(rc, 0, out)
            self.assertEqual(out.get("origin_agent_id"), "agt-env-1")
            self.assertEqual(out.get("caller_agent_id"), "agt-env-1")
            run_dir = Path(str(out["run_dir"]))
            store = RunStore(run_dir)
            st_init = store.load_state()
            self.assertEqual(st_init.origin_agent_id, "agt-env-1")
            self.assertEqual(st_init.caller_agent_id, "agt-env-1")

            rc_st, out_st, _ = _invoke_cli(["status", "--run", str(run_dir)])
            self.assertEqual(rc_st, 0, out_st)
            self.assertEqual(out_st.get("origin_agent_id"), "agt-env-1")
            self.assertEqual(out_st.get("caller_agent_id"), "agt-env-1")

            # 2. init with whitespace PASEO_AGENT_ID="   " -> treated as unset (None)
            with mock.patch.dict(os.environ, {**clean_env, "PASEO_AGENT_ID": "   "}, clear=True):
                rc_ws, out_ws, _ = _invoke_cli(
                    ["init", "--repo", str(repo_dir), "--title", "Whitespace env"]
                )
            self.assertEqual(rc_ws, 0, out_ws)
            self.assertIsNone(out_ws.get("origin_agent_id"))
            self.assertIsNone(out_ws.get("caller_agent_id"))
            ws_state = RunStore(Path(str(out_ws["run_dir"]))).load_state()
            self.assertIsNone(ws_state.origin_agent_id)
            self.assertIsNone(ws_state.caller_agent_id)

            # 2b. init with unset/blank PASEO_AGENT_ID + --notify-agent -> origin_agent_id stays None
            for label, env_map in (
                ("unset", clean_env),
                ("blank", {**clean_env, "PASEO_AGENT_ID": "   "}),
            ):
                with mock.patch.dict(os.environ, env_map, clear=True):
                    rc_un, out_un, _ = _invoke_cli(
                        [
                            "init",
                            "--repo",
                            str(repo_dir),
                            "--title",
                            f"Notify without origin {label}",
                            "--notify-agent",
                            "agt-notify-only",
                        ]
                    )
                self.assertEqual(rc_un, 0, out_un)
                self.assertIsNone(out_un.get("origin_agent_id"))
                self.assertEqual(out_un.get("caller_agent_id"), "agt-notify-only")
                un_state = RunStore(Path(str(out_un["run_dir"]))).load_state()
                self.assertIsNone(un_state.origin_agent_id)
                self.assertEqual(un_state.caller_agent_id, "agt-notify-only")

            # 3. init with PASEO_AGENT_ID + --notify-agent agt-explicit -> only caller_agent_id changes
            with mock.patch.dict(
                os.environ, {**clean_env, "PASEO_AGENT_ID": "agt-env-1"}, clear=True
            ):
                rc_exp, out_exp, _ = _invoke_cli(
                    [
                        "init",
                        "--repo",
                        str(repo_dir),
                        "--title",
                        "Explicit agent",
                        "--notify-agent",
                        "agt-explicit",
                    ]
                )
            self.assertEqual(rc_exp, 0, out_exp)
            self.assertEqual(out_exp.get("origin_agent_id"), "agt-env-1")
            self.assertEqual(out_exp.get("caller_agent_id"), "agt-explicit")
            exp_state = RunStore(Path(str(out_exp["run_dir"]))).load_state()
            self.assertEqual(exp_state.origin_agent_id, "agt-env-1")
            self.assertEqual(exp_state.caller_agent_id, "agt-explicit")

            # 4. init with PASEO_AGENT_ID + --no-notify-agent -> caller_agent_id None, origin_agent_id intact
            with mock.patch.dict(
                os.environ, {**clean_env, "PASEO_AGENT_ID": "agt-env-1"}, clear=True
            ):
                rc_no, out_no, _ = _invoke_cli(
                    ["init", "--repo", str(repo_dir), "--title", "No notify", "--no-notify-agent"]
                )
            self.assertEqual(rc_no, 0, out_no)
            self.assertEqual(out_no.get("origin_agent_id"), "agt-env-1")
            self.assertIsNone(out_no.get("caller_agent_id"))
            no_state = RunStore(Path(str(out_no["run_dir"]))).load_state()
            self.assertEqual(no_state.origin_agent_id, "agt-env-1")
            self.assertIsNone(no_state.caller_agent_id)

            # 4b. status --run on legacy state.json lacking origin_agent_id -> origin_agent_id is None
            legacy_dir = Path(str(out_exp["run_dir"]))
            legacy_state_path = legacy_dir / "state.json"
            legacy_raw = json.loads(legacy_state_path.read_text(encoding="utf-8"))
            legacy_raw.pop("origin_agent_id", None)
            legacy_state_path.write_text(json.dumps(legacy_raw, indent=2), encoding="utf-8")
            rc_leg, out_leg, _ = _invoke_cli(["status", "--run", str(legacy_dir)])
            self.assertEqual(rc_leg, 0, out_leg)
            self.assertIn("origin_agent_id", out_leg)
            self.assertIsNone(out_leg["origin_agent_id"])
            self.assertEqual(out_leg.get("caller_agent_id"), "agt-explicit")

            # 5. init with blank --notify-agent "   " -> rc=2 INVALID_ARGUMENTS, no run dir created
            blank_repo = _init_git_repo(tmp_path / "blank-arg-repo", configure=False)
            with mock.patch.dict(os.environ, clean_env, clear=True):
                rc_blk, out_blk, _ = _invoke_cli(
                    [
                        "init",
                        "--repo",
                        str(blank_repo),
                        "--title",
                        "Blank agent",
                        "--notify-agent",
                        "   ",
                    ]
                )
            self.assertEqual(rc_blk, 2, out_blk)
            self.assertFalse(out_blk["ok"])
            self.assertEqual(out_blk.get("error_code"), "INVALID_ARGUMENTS")
            self.assertFalse((blank_repo / ".factory").exists())

            # 6. init with both --notify-agent x --no-notify-agent -> rc=2 INVALID_ARGUMENTS
            with mock.patch.dict(os.environ, clean_env, clear=True):
                rc_mx, out_mx, _ = _invoke_cli(
                    [
                        "init",
                        "--repo",
                        str(blank_repo),
                        "--title",
                        "Mutex conflict",
                        "--notify-agent",
                        "x",
                        "--no-notify-agent",
                    ]
                )
            self.assertEqual(rc_mx, 2, out_mx)
            self.assertFalse(out_mx["ok"])
            self.assertEqual(out_mx.get("error_code"), "INVALID_ARGUMENTS")
            self.assertFalse((blank_repo / ".factory").exists())

            # Helper to pause run_dir in WAITING_HUMAN while preserving caller_agent_id & origin_agent_id
            def _pause_run() -> None:
                st = store.load_state()
                st.state = State.WAITING_HUMAN
                st.escalation = EscalationInfo(
                    code="NEEDS_HUMAN",
                    reason="awaiting human confirmation",
                    paused_from_state=State.IMPLEMENTING,
                )
                store.save_state(st)

            # 7a. resume with another PASEO_AGENT_ID="agt-env-2" -> preserves caller_agent_id & origin_agent_id
            _pause_run()
            with mock.patch.dict(
                os.environ, {**clean_env, "PASEO_AGENT_ID": "agt-env-2"}, clear=True
            ):
                rc_r1, out_r1, _ = _invoke_cli(["resume", "--run", str(run_dir), "--note", "go"])
            self.assertEqual(rc_r1, 0, out_r1)
            self.assertEqual(out_r1.get("origin_agent_id"), "agt-env-1")
            self.assertEqual(out_r1.get("caller_agent_id"), "agt-env-1")
            st_r1 = store.load_state()
            self.assertEqual(st_r1.origin_agent_id, "agt-env-1")
            self.assertEqual(st_r1.caller_agent_id, "agt-env-1")

            # 7b. resume with PASEO_AGENT_ID unset -> preserves "agt-env-1"
            _pause_run()
            with mock.patch.dict(os.environ, clean_env, clear=True):
                rc_r2, out_r2, _ = _invoke_cli(
                    ["resume", "--run", str(run_dir), "--note", "go unset"]
                )
            self.assertEqual(rc_r2, 0, out_r2)
            self.assertEqual(out_r2.get("origin_agent_id"), "agt-env-1")
            self.assertEqual(out_r2.get("caller_agent_id"), "agt-env-1")
            self.assertEqual(store.load_state().caller_agent_id, "agt-env-1")

            # 7c. resume with whitespace PASEO_AGENT_ID="   " -> preserves "agt-env-1"
            _pause_run()
            with mock.patch.dict(os.environ, {**clean_env, "PASEO_AGENT_ID": "   "}, clear=True):
                rc_r2b, out_r2b, _ = _invoke_cli(
                    ["resume", "--run", str(run_dir), "--note", "go ws"]
                )
            self.assertEqual(rc_r2b, 0, out_r2b)
            self.assertEqual(out_r2b.get("origin_agent_id"), "agt-env-1")
            self.assertEqual(out_r2b.get("caller_agent_id"), "agt-env-1")
            self.assertEqual(store.load_state().caller_agent_id, "agt-env-1")

            # 7d. resume with --notify-agent agt-manual -> overwrites caller_agent_id only, origin unchanged
            _pause_run()
            with mock.patch.dict(
                os.environ, {**clean_env, "PASEO_AGENT_ID": "agt-env-3"}, clear=True
            ):
                rc_r3, out_r3, _ = _invoke_cli(
                    [
                        "resume",
                        "--run",
                        str(run_dir),
                        "--note",
                        "manual",
                        "--notify-agent",
                        "agt-manual",
                    ]
                )
            self.assertEqual(rc_r3, 0, out_r3)
            self.assertEqual(out_r3.get("origin_agent_id"), "agt-env-1")
            self.assertEqual(out_r3.get("caller_agent_id"), "agt-manual")
            st_r3 = store.load_state()
            self.assertEqual(st_r3.origin_agent_id, "agt-env-1")
            self.assertEqual(st_r3.caller_agent_id, "agt-manual")

            # 7e. resume with --no-notify-agent (even when PASEO_AGENT_ID="agt-env-3") -> clears caller only
            _pause_run()
            with mock.patch.dict(
                os.environ, {**clean_env, "PASEO_AGENT_ID": "agt-env-3"}, clear=True
            ):
                rc_r4, out_r4, _ = _invoke_cli(
                    ["resume", "--run", str(run_dir), "--note", "clear", "--no-notify-agent"]
                )
            self.assertEqual(rc_r4, 0, out_r4)
            self.assertEqual(out_r4.get("origin_agent_id"), "agt-env-1")
            self.assertIsNone(out_r4.get("caller_agent_id"))
            st_r4 = store.load_state()
            self.assertEqual(st_r4.origin_agent_id, "agt-env-1")
            self.assertIsNone(st_r4.caller_agent_id)

            # 7e-2. resume when caller_agent_id is None (disabled) from another PASEO_AGENT_ID -> stays None
            _pause_run()
            with mock.patch.dict(
                os.environ, {**clean_env, "PASEO_AGENT_ID": "agt-env-4"}, clear=True
            ):
                rc_r4b, out_r4b, _ = _invoke_cli(
                    ["resume", "--run", str(run_dir), "--note", "stay disabled"]
                )
            self.assertEqual(rc_r4b, 0, out_r4b)
            self.assertEqual(out_r4b.get("origin_agent_id"), "agt-env-1")
            self.assertIsNone(out_r4b.get("caller_agent_id"))
            st_r4b = store.load_state()
            self.assertEqual(st_r4b.origin_agent_id, "agt-env-1")
            self.assertIsNone(st_r4b.caller_agent_id)

            # 7f. resume with --notify-agent "   " -> rc=2 INVALID_ARGUMENTS without modifying state.json
            st_before = store.load_state()
            st_before.caller_agent_id = "agt-keep"
            st_before.state = State.WAITING_HUMAN
            st_before.escalation = EscalationInfo(
                code="NEEDS_HUMAN",
                reason="awaiting human confirmation",
                paused_from_state=State.IMPLEMENTING,
            )
            store.save_state(st_before)
            raw_state_before = store.state_path.read_text(encoding="utf-8")

            with mock.patch.dict(os.environ, clean_env, clear=True):
                rc_r5, out_r5, _ = _invoke_cli(
                    ["resume", "--run", str(run_dir), "--note", "bad", "--notify-agent", "   "]
                )
            self.assertEqual(rc_r5, 2, out_r5)
            self.assertFalse(out_r5["ok"])
            self.assertEqual(out_r5.get("error_code"), "INVALID_ARGUMENTS")
            self.assertEqual(store.state_path.read_text(encoding="utf-8"), raw_state_before)

    def test_cli_detach_supervisor_handles_abort_without_false_worker_crashed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-sup-abort-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "sup-abort-repo")
            design_src = tmp_path / "design.md"
            design_src.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            rc_init, init_out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Supervisor abort test",
                    "--design-file",
                    str(design_src),
                ]
            )
            self.assertEqual(rc_init, 0, init_out)
            run_dir = Path(str(init_out["run_dir"]))
            rc_frz, frz_out, _ = _invoke_cli(["freeze", "--run", str(run_dir)])
            self.assertEqual(rc_frz, 0, frz_out)
            store = RunStore(run_dir)

            locker_code = (
                "import fcntl, os, signal, sys, time; "
                "signal.signal(signal.SIGTERM, lambda *_: sys.exit(143)); "
                "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600); "
                "fcntl.flock(fd, fcntl.LOCK_EX); "
                "os.ftruncate(fd, 0); os.lseek(fd, 0, os.SEEK_SET); "
                "os.write(fd, f'pid={os.getpid()}\\n'.encode('ascii')); "
                "time.sleep(30)"
            )
            sup_driver = (
                "# factory.cli\n"
                "import sys\n"
                "from factory import cli, watchdog\n"
                "orig = watchdog.run_supervised_worker\n"
                "worker_cmd = [sys.executable, '-c', sys.argv[2], sys.argv[3]]\n"
                "watchdog.run_supervised_worker = lambda rd, **kw: orig(rd, worker_cmd=worker_cmd, **kw)\n"
                "raise SystemExit(cli.main(['run', '--run', sys.argv[1], '--supervised']))\n"
            )
            env = {**os.environ, "FACTORY_TEST_STUB_MODE": "1"}
            sup_proc = subprocess.Popen(
                [sys.executable, "-c", sup_driver, str(run_dir), locker_code, str(store.lock_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                env=env,
            )
            sup_pid_file = run_dir / "supervisor.pid"
            worker_pid_file = run_dir / "worker.pid"
            worker_pid: int | None = None
            try:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if sup_proc.poll() is not None:
                        out_s, err_s = sup_proc.communicate(timeout=2)
                        self.fail(
                            f"Supervisor exited early rc={sup_proc.returncode}: stdout={out_s!r} stderr={err_s!r}"
                        )
                    if sup_pid_file.is_file() and worker_pid_file.is_file():
                        locked, lock_pid = store.probe_lock()
                        if locked and lock_pid is not None:
                            worker_pid = lock_pid
                            break
                    time.sleep(0.05)
                self.assertIsNotNone(
                    worker_pid, "Timed out waiting for supervisor.pid, worker.pid, and worker.lock"
                )
                assert worker_pid is not None

                with mock.patch.dict(os.environ, {"FACTORY_TEST_STUB_MODE": "1"}):
                    rc_ab, ab_out, _ = _invoke_cli(
                        ["abort", "--run", str(run_dir), "--reason", "user cancel"]
                    )
                self.assertEqual(rc_ab, 0, ab_out)
                self.assertTrue(ab_out["ok"])
                self.assertEqual(ab_out["state"], State.ABORTED.value)
                self.assertIsNotNone(ab_out["terminated_pid"])

                self.assertTrue(
                    _wait_for_pid_exit(sup_proc.pid, timeout_sec=5.0), "Supervisor did not exit"
                )
                self.assertTrue(
                    _wait_for_pid_exit(worker_pid, timeout_sec=5.0), "Worker did not exit"
                )
                final_state = store.load_state()
                self.assertEqual(final_state.state, State.ABORTED)
                self.assertFalse((run_dir / "escalation-report.md").exists())
                self.assertFalse(sup_pid_file.exists())
                self.assertFalse(worker_pid_file.exists())
            finally:
                if sup_proc.poll() is None:
                    sup_proc.kill()
                sup_proc.wait(timeout=5)
                if sup_proc.stdout is not None:
                    sup_proc.stdout.close()
                if sup_proc.stderr is not None:
                    sup_proc.stderr.close()

    def test_cli_abort_ignores_stale_unrelated_supervisor_pid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-stale-sup-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "stale-sup-repo")
            design_src = tmp_path / "design.md"
            design_src.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            rc_init, init_out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Stale supervisor pid",
                    "--design-file",
                    str(design_src),
                ]
            )
            self.assertEqual(rc_init, 0, init_out)
            run_dir = Path(str(init_out["run_dir"]))
            self.assertEqual(_invoke_cli(["freeze", "--run", str(run_dir)])[0], 0)

            unrelated = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
            )
            sup_pid_file = run_dir / "supervisor.pid"
            sup_pid_file.write_text(f"{unrelated.pid}\n", encoding="utf-8")
            try:
                with mock.patch.dict(os.environ, {"FACTORY_TEST_STUB_MODE": "1"}):
                    rc_ab, ab_out, _ = _invoke_cli(
                        ["abort", "--run", str(run_dir), "--reason", "stale supervisor check"]
                    )
                self.assertEqual(rc_ab, 0, ab_out)
                self.assertTrue(ab_out["ok"])
                self.assertIsNone(ab_out["terminated_pid"])
                self.assertIsNone(
                    unrelated.poll(),
                    "Unrelated process must not be signaled by stale supervisor.pid",
                )
                self.assertFalse(
                    sup_pid_file.exists(), "Stale supervisor.pid should be cleaned up on abort"
                )
            finally:
                if unrelated.poll() is None:
                    unrelated.kill()
                unrelated.wait(timeout=5)

    def test_cli_watchdog_subcommand_flags_compact_json_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-watchdog-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "wd-repo")
            design_src = tmp_path / "design.md"
            design_src.write_text(_VALID_DESIGN_MD, encoding="utf-8")
            cfg_path = tmp_path / "repos.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "repos": {
                            "wd-repo": {
                                "root": str(repo_dir),
                                "base_branch": "main",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            # 1. Dead IMPLEMENTING run with caller_agent_id="agt-wd"
            rc_dead, dead_out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Dead implementing run",
                    "--design-file",
                    str(design_src),
                    "--notify-agent",
                    "agt-wd",
                ]
            )
            self.assertEqual(rc_dead, 0, dead_out)
            dead_dir = Path(str(dead_out["run_dir"]))
            self.assertEqual(_invoke_cli(["freeze", "--run", str(dead_dir)])[0], 0)
            dead_store = RunStore(dead_dir)
            dead_state = dead_store.load_state()
            dead_state.state = State.IMPLEMENTING
            dead_store.save_state(dead_state)

            # 2. Fresh DESIGN_FROZEN run (never launched, no PID files)
            rc_fresh, fresh_out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Fresh frozen run",
                    "--design-file",
                    str(design_src),
                ]
            )
            self.assertEqual(rc_fresh, 0, fresh_out)
            fresh_dir = Path(str(fresh_out["run_dir"]))
            self.assertEqual(_invoke_cli(["freeze", "--run", str(fresh_dir)])[0], 0)

            # 3. Corrupt state.json run
            corrupt_dir = repo_dir / ".factory" / "runs" / "corrupt-run"
            corrupt_dir.mkdir(parents=True, exist_ok=True)
            (corrupt_dir / "state.json").write_text("{invalid json", encoding="utf-8")

            # Dry-run with --repo
            rc_dry, dry_out, _ = _invoke_cli(
                ["watchdog", "--repo", str(repo_dir), "--config", str(cfg_path), "--dry-run"]
            )
            self.assertEqual(rc_dry, 0, dry_out)
            self.assertTrue(dry_out["ok"])
            self.assertTrue(dry_out["dry_run"])
            self.assertEqual(len(dry_out["escalated"]), 1)
            self.assertEqual(dry_out["escalated"][0]["code"], "WORKER_DEAD")
            self.assertEqual(dead_store.load_state().state, State.IMPLEMENTING)
            self.assertFalse((dead_dir / "escalation-report.md").exists())

            # Real run with --all --config under FACTORY_TEST_STUB_MODE=1
            with mock.patch.dict(os.environ, {"FACTORY_TEST_STUB_MODE": "1"}):
                rc_all, all_out, _ = _invoke_cli(["watchdog", "--all", "--config", str(cfg_path)])
            self.assertEqual(rc_all, 0, all_out)
            self.assertTrue(all_out["ok"])
            self.assertFalse(all_out["dry_run"])
            self.assertEqual(len(all_out["escalated"]), 1)
            self.assertEqual(all_out["escalated"][0]["code"], "WORKER_DEAD")
            self.assertEqual(len(all_out["errors"]), 1)
            self.assertEqual(dead_store.load_state().state, State.ESCALATED)
            self.assertTrue((dead_dir / "escalation-report.md").is_file())
            self.assertEqual(RunStore(fresh_dir).load_state().state, State.DESIGN_FROZEN)

            # Second run omitting --repo and --all -> idempotent
            with mock.patch.dict(os.environ, {"FACTORY_TEST_STUB_MODE": "1"}):
                rc_idem, idem_out, _ = _invoke_cli(["watchdog", "--config", str(cfg_path)])
            self.assertEqual(rc_idem, 0, idem_out)
            self.assertTrue(idem_out["ok"])
            self.assertEqual(idem_out["escalated"], [])

            # Mutually exclusive --repo and --all -> rc=2 INVALID_ARGUMENTS
            rc_bad, bad_out, _ = _invoke_cli(["watchdog", "--repo", str(repo_dir), "--all"])
            self.assertEqual(rc_bad, 2, bad_out)
            self.assertFalse(bad_out["ok"])
            self.assertEqual(bad_out["error_code"], "INVALID_ARGUMENTS")

    def test_cli_run_foreground_rejects_designing_state_without_escalating(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-fg-designing-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "fg-designing-repo")
            design_src = tmp_path / "design.md"
            design_src.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            rc_init, init_out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Foreground designing guard",
                    "--design-file",
                    str(design_src),
                ]
            )
            self.assertEqual(rc_init, 0, init_out)
            run_dir = Path(str(init_out["run_dir"]))

            with mock.patch.dict(os.environ, {"FACTORY_TEST_STUB_MODE": "1"}):
                rc_run, run_out, _ = _invoke_cli(["run", "--run", str(run_dir)])
            self.assertNotEqual(rc_run, 0)
            self.assertFalse(run_out["ok"])
            self.assertEqual(run_out["error_code"], "DESIGN_NOT_FROZEN")

            persisted = RunStore(run_dir).load_state()
            self.assertEqual(persisted.state, State.DESIGNING)
            self.assertIsNone(persisted.escalation)
            self.assertFalse((run_dir / "logs" / "runtime-error.log").exists())
            self.assertFalse((run_dir / "escalation-report.md").exists())

    def test_cli_run_detach_stub_mode_ignores_host_default_user_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-stub-cfg-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "stub-cfg-repo")
            design_src = tmp_path / "design.md"
            design_src.write_text(_VALID_DESIGN_MD, encoding="utf-8")
            host_cfg = tmp_path / "host-repos.json"
            host_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "repos": {
                            "other-repo": {
                                "root": str(tmp_path / "other-repo"),
                                "notifications": {
                                    "paseo_events": ["WAITING_HUMAN", "FUTURE_UNSUPPORTED_EVENT"],
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch("factory.repo_registry.DEFAULT_USER_CONFIG_PATH", host_cfg):
                rc_init, init_out, _ = _invoke_cli(
                    [
                        "init",
                        "--repo",
                        str(repo_dir),
                        "--title",
                        "Stub mode config isolation",
                        "--design-file",
                        str(design_src),
                    ]
                )
                self.assertEqual(rc_init, 0, init_out)
                run_dir = Path(str(init_out["run_dir"]))
                rc_f, freeze_out, _ = _invoke_cli(["freeze", "--run", str(run_dir)])
                self.assertEqual(rc_f, 0, freeze_out)

                with mock.patch.dict(
                    os.environ,
                    {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue")},
                ):
                    rc_det, detach_out, _ = _invoke_cli(["run", "--run", str(run_dir), "--detach"])
            self.assertEqual(rc_det, 0, detach_out)
            self.assertTrue(detach_out["ok"])
            pid = detach_out["pid"]
            self.assertIsInstance(pid, int)
            assert isinstance(pid, int)
            self.assertTrue(_wait_for_pid_exit(pid, timeout_sec=10.0))

    def test_status_progress_matches_callback(self) -> None:
        from factory.repo_registry import load_repo_config
        from factory.reporting import render_paseo_callback_message

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_git_repo(Path(tmp) / "demo")
            cfg = Path(tmp) / "repos.json"
            cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "repos": {"demo": {"root": str(repo), "budgets": {"max_review_rounds": 7}}},
                    }
                ),
                encoding="utf-8",
            )
            rc, init, _ = _invoke_cli(
                ["init", "--repo", str(repo), "--title", "任务", "--config", str(cfg)]
            )
            self.assertEqual(rc, 0, init)
            root = Path(str(init["run_dir"]))
            store = RunStore(root)
            st = store.load_state()
            st.state = State.VERIFYING
            st.origin_agent_id, st.caller_agent_id = "origin", "caller"
            st.extra_budgets.review_rounds = 1
            store.save_state(st)
            with mock.patch("factory.runner.paseo.PaseoRunner.send_message") as send:
                rc, out, raw = _invoke_cli(["status", "--run", str(root), "--config", str(cfg)])
                send.assert_not_called()
            self.assertEqual(rc, 0, out)
            self.assertLessEqual(len(raw.splitlines()), 30)
            self.assertIn("progress", out)
            self.assertEqual(out["title"], "任务")
            self.assertEqual(out["origin_agent_id"], "origin")
            self.assertEqual(out["caller_agent_id"], "caller")
            self.assertEqual(out["review_budget"]["effective_limit"], 8)
            self.assertEqual(out["budgets"]["review_rounds"], 0)
            self.assertEqual(out["progress"]["limits_source"], "config")
            self.assertIn("| 审查返工 | 0 / 8 |", out["progress"]["tables"])
            msg = render_paseo_callback_message(
                "PROGRESS",
                store.load_intake(),
                st,
                root,
                repo_cfg=load_repo_config(repo, user_config_path=cfg),
            )
            self.assertIn(out["progress"]["tables"], msg)
            legacy = RunStore(Path(tmp) / "old")
            legacy.run_dir.mkdir()
            legacy.save_state(RunState(run_id="old", repo_name="missing-legacy-demo"))
            rc, old, _ = _invoke_cli(["status", "--run", str(legacy.run_dir), "--config", str(cfg)])
            self.assertEqual(rc, 0, old)
            self.assertEqual(old["progress"]["limits_source"], "defaults")

    def test_status_run_reports_review_budget_breakdown_custom_config_and_legacy_compat(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-cli-status-rb-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "rb-repo")
            design_src = tmp_path / "design.md"
            design_src.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            custom_cfg = tmp_path / "repos-custom.json"
            custom_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {
                            "budgets": {
                                "max_review_rounds": 4,
                            }
                        },
                        "repos": {
                            "rb-repo": {"root": str(repo_dir)},
                        },
                    }
                ),
                encoding="utf-8",
            )

            rc_init, init_out, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Review budget status test",
                    "--design-file",
                    str(design_src),
                    "--config",
                    str(custom_cfg),
                ]
            )
            self.assertEqual(rc_init, 0, init_out)
            run_dir = Path(str(init_out["run_dir"]))
            store = RunStore(run_dir)
            st = store.load_state()
            st.state = State.ESCALATED
            st.pr_number = 42
            st.budgets.review_rounds = 2
            st.extra_budgets.review_rounds = 1
            store.save_state(st)

            # 1. Custom config breakdown + existing keys preserved + compact stdout <= 30 lines
            rc_st, st_run, raw_st = _invoke_cli(
                ["status", "--run", str(run_dir), "--config", str(custom_cfg)]
            )
            self.assertEqual(rc_st, 0, st_run)
            self.assertLessEqual(len(raw_st.splitlines()), 30)
            self.assertEqual(st_run["budgets"]["review_rounds"], 2)
            for key in (
                "ok",
                "run_id",
                "repo",
                "state",
                "pr_url",
                "head_sha",
                "budgets",
                "escalation",
                "active_agent",
                "updated_at",
            ):
                self.assertIn(key, st_run)
            self.assertEqual(
                st_run["review_budget"],
                {
                    "base_limit": 4,
                    "used": 2,
                    "manual_extra": 1,
                    "effective_limit": 5,
                    "remaining": 3,
                },
            )

            # 2. Legacy state.json containing removed conflict compensation fields loads cleanly
            legacy_run_dir = repo_dir / ".factory" / "runs" / "legacy-run-01"
            legacy_run_dir.mkdir(parents=True, exist_ok=True)
            raw_legacy = st.to_dict()
            raw_legacy["run_id"] = "legacy-run-01"
            raw_legacy["budgets"]["review_rounds"] = 1
            raw_legacy["extra_budgets"]["review_rounds"] = 0
            raw_legacy["conflict_review_compensations"] = 2
            raw_legacy["pending_conflict_review_compensation"] = {
                "pr_number": 42,
                "invalidated_head_sha": "sha-old-42",
                "source": "merging_pr_conflict",
            }
            raw_legacy["compensated_review_keys"] = ["pr:42:head:sha-old-42"]
            raw_legacy["history"] = [
                {
                    "from": "MERGING",
                    "to": "ESCALATED",
                    "event": "escalated",
                    "code": "MERGE_CONFLICT",
                }
            ]
            (legacy_run_dir / "state.json").write_text(
                json.dumps(raw_legacy, indent=2), encoding="utf-8"
            )
            rc_leg, leg_out, _ = _invoke_cli(
                ["status", "--run", str(legacy_run_dir), "--config", str(custom_cfg)]
            )
            self.assertEqual(rc_leg, 0, leg_out)
            self.assertEqual(
                leg_out["review_budget"],
                {
                    "base_limit": 4,
                    "used": 1,
                    "manual_extra": 0,
                    "effective_limit": 4,
                    "remaining": 3,
                },
            )

            # 3. Legacy config with max_conflict_review_compensations (even invalid value) is ignored smoothly
            legacy_cfg = tmp_path / "repos-legacy.json"
            legacy_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {
                            "budgets": {
                                "max_review_rounds": 4,
                                "max_conflict_review_compensations": -1,
                            }
                        },
                        "repos": {
                            "rb-repo": {"root": str(repo_dir)},
                        },
                    }
                ),
                encoding="utf-8",
            )
            rc_legacy_cfg, legacy_cfg_out, _ = _invoke_cli(
                ["status", "--run", str(run_dir), "--config", str(legacy_cfg)]
            )
            self.assertEqual(rc_legacy_cfg, 0, legacy_cfg_out)
            self.assertEqual(legacy_cfg_out["review_budget"]["effective_limit"], 5)

    def test_init_and_freeze_design_diagrams_stage_replace_and_reject_invalid_png(self) -> None:
        png_1 = b"\x89PNG\r\n\x1a\nboard-one"
        png_2 = b"\x89PNG\r\n\x1a\nboard-two"
        png_3 = b"\x89PNG\r\n\x1a\nboard-three"
        with tempfile.TemporaryDirectory(prefix="sf-cli-diagrams-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "diag-repo")
            cfg = tmp_path / "repos.json"
            cfg.write_text(
                json.dumps({"version": 1, "repos": {"diag-repo": {"root": str(repo_dir)}}}),
                encoding="utf-8",
            )
            design_src = tmp_path / "design.md"
            design_src.write_text(_VALID_DESIGN_MD, encoding="utf-8")
            img_a = tmp_path / "arch board.png"
            img_b = tmp_path / "sub" / "arch board.png"
            img_b.parent.mkdir()
            img_c = tmp_path / "final.png"
            bad_png = tmp_path / "not-a-png.png"
            img_a.write_bytes(png_1)
            img_b.write_bytes(png_2)
            img_c.write_bytes(png_3)
            bad_png.write_bytes(b"NOT_A_PNG_HEADER")

            # 1. Invalid PNG on init fails cleanly without creating dirty run_dir
            rc_bad_init, out_bad_init, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Bad diagram",
                    "--design-file",
                    str(design_src),
                    "--design-diagram",
                    str(bad_png),
                    "--config",
                    str(cfg),
                ]
            )
            self.assertNotEqual(rc_bad_init, 0)
            self.assertFalse(out_bad_init["ok"])
            runs_root = repo_dir / ".factory" / "runs"
            self.assertFalse(runs_root.exists() and any(runs_root.iterdir()))

            # 2. Missing diagram file on init fails cleanly
            rc_miss, out_miss, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Missing diagram",
                    "--design-file",
                    str(design_src),
                    "--design-diagram",
                    str(tmp_path / "nope.png"),
                    "--config",
                    str(cfg),
                ]
            )
            self.assertNotEqual(rc_miss, 0)
            self.assertFalse(out_miss["ok"])

            # 3. Valid repeated --design-diagram on init stages files without basename collision
            rc_init, out_init, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Two diagrams",
                    "--design-file",
                    str(design_src),
                    "--design-diagram",
                    str(img_a),
                    "--design-diagram",
                    str(img_b),
                    "--config",
                    str(cfg),
                ]
            )
            self.assertEqual(rc_init, 0, out_init)
            run_dir = Path(str(out_init["run_dir"]))
            staged = out_init.get("design_diagrams")
            self.assertIsInstance(staged, list)
            assert isinstance(staged, list)
            self.assertEqual(len(staged), 2)
            self.assertEqual(len(set(staged)), 2)
            self.assertTrue(
                all(p.startswith("design-diagrams/") and p.endswith(".png") for p in staged)
            )
            self.assertEqual((run_dir / staged[0]).read_bytes(), png_1)
            self.assertEqual((run_dir / staged[1]).read_bytes(), png_2)
            intake = RunStore(run_dir).load_intake()
            self.assertEqual(intake.design.diagram_paths, staged)

            # 4. Invalid --design-diagram on freeze fails without mutating existing staged files or state
            rc_bad_frz, out_bad_frz, _ = _invoke_cli(
                [
                    "freeze",
                    "--run",
                    str(run_dir),
                    "--design-diagram",
                    str(bad_png),
                    "--config",
                    str(cfg),
                ]
            )
            self.assertNotEqual(rc_bad_frz, 0)
            self.assertFalse(out_bad_frz["ok"])
            self.assertEqual(RunStore(run_dir).load_state().state, State.DESIGNING)
            self.assertEqual(RunStore(run_dir).load_intake().design.diagram_paths, staged)
            self.assertTrue((run_dir / staged[0]).is_file())

            # 5. freeze with explicit --design-diagram replaces list and removes old copies
            rc_frz, out_frz, _ = _invoke_cli(
                [
                    "freeze",
                    "--run",
                    str(run_dir),
                    "--design-diagram",
                    str(img_c),
                    "--config",
                    str(cfg),
                ]
            )
            self.assertEqual(rc_frz, 0, out_frz)
            replaced = out_frz.get("design_diagrams")
            self.assertEqual(len(replaced), 1)
            self.assertEqual((run_dir / replaced[0]).read_bytes(), png_3)
            self.assertEqual(
                sorted(p.name for p in (run_dir / "design-diagrams").iterdir()),
                [Path(replaced[0]).name],
            )
            self.assertEqual(RunStore(run_dir).load_intake().design.diagram_paths, replaced)

            # 6. freeze without --design-diagram preserves init diagrams
            rc_init2, out_init2, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Keep diagrams",
                    "--design-file",
                    str(design_src),
                    "--design-diagram",
                    str(img_a),
                    "--config",
                    str(cfg),
                ]
            )
            self.assertEqual(rc_init2, 0, out_init2)
            run_dir2 = Path(str(out_init2["run_dir"]))
            rc_frz2, out_frz2, _ = _invoke_cli(
                ["freeze", "--run", str(run_dir2), "--config", str(cfg)]
            )
            self.assertEqual(rc_frz2, 0, out_frz2)
            self.assertEqual(out_frz2.get("design_diagrams"), out_init2.get("design_diagrams"))
            self.assertEqual(
                RunStore(run_dir2).load_intake().design.diagram_paths, out_init2["design_diagrams"]
            )

    def test_freeze_save_state_failure_keeps_intake_and_staged_diagrams_consistent(self) -> None:
        png_old = b"\x89PNG\r\n\x1a\nboard-old"
        png_new = b"\x89PNG\r\n\x1a\nboard-new"
        with tempfile.TemporaryDirectory(prefix="sf-cli-freeze-state-fail-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = _init_git_repo(tmp_path / "diag-repo")
            cfg = tmp_path / "repos.json"
            cfg.write_text(
                json.dumps({"version": 1, "repos": {"diag-repo": {"root": str(repo_dir)}}}),
                encoding="utf-8",
            )
            design_src = tmp_path / "design.md"
            design_src.write_text(_VALID_DESIGN_MD, encoding="utf-8")
            img_old = tmp_path / "old.png"
            img_new = tmp_path / "new.png"
            img_old.write_bytes(png_old)
            img_new.write_bytes(png_new)

            rc_init, out_init, _ = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(repo_dir),
                    "--title",
                    "Freeze state fail",
                    "--design-file",
                    str(design_src),
                    "--design-diagram",
                    str(img_old),
                    "--config",
                    str(cfg),
                ]
            )
            self.assertEqual(rc_init, 0, out_init)
            run_dir = Path(str(out_init["run_dir"]))

            with mock.patch.object(RunStore, "save_state", side_effect=OSError("disk full")):
                rc_fail, out_fail, _ = _invoke_cli(
                    [
                        "freeze",
                        "--run",
                        str(run_dir),
                        "--design-diagram",
                        str(img_new),
                        "--config",
                        str(cfg),
                    ]
                )
            self.assertNotEqual(rc_fail, 0)
            self.assertFalse(out_fail["ok"])

            # Every diagram path referenced in intake.json must still exist on disk
            intake_after = RunStore(run_dir).load_intake()
            self.assertTrue(intake_after.design.diagram_paths)
            for rel in intake_after.design.diagram_paths:
                self.assertTrue((run_dir / rel).is_file(), f"Missing staged file for {rel}")

            # Retrying freeze without --design-diagram succeeds with intact staged files
            rc_retry, out_retry, _ = _invoke_cli(
                ["freeze", "--run", str(run_dir), "--config", str(cfg)]
            )
            self.assertEqual(rc_retry, 0, out_retry)
            for rel in out_retry.get("design_diagrams", []):
                self.assertTrue((run_dir / rel).is_file())


if __name__ == "__main__":
    unittest.main()
