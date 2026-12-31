import json
import multiprocessing
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from factory.cmd_runner import run_logged_command
from factory.engine_helpers import run_cmd
from factory.engine_stages import handle_ci_waiting
from factory.models import ActiveAgentRef, AgentStatus, CIStatus, RepoConfig, RunState
from factory.queue_relay_helpers import load_run_status
from factory.states import ReverifyOrigin, State, VerifySubstep
from factory.store import RunStore


def worker(root, channel):
    from factory.execution_probe import ExecutionProbe

    store = RunStore(root)
    st = store.load_state()
    with store.acquire_lock():
        probe = ExecutionProbe(store)
        cmd = [sys.executable, "-c", """
import os, time
from pathlib import Path
Path("pid").write_text(str(os.getpid()))
deadline = time.monotonic() + 10
while not Path("gate").exists():
    if time.monotonic() >= deadline:
        raise SystemExit(1)
    time.sleep(.01)
"""]
        cfg = RepoConfig(name="test", root=str(root), commands={"verify": cmd})
        ctx = SimpleNamespace(store=store, repo_cfg=cfg, probe=probe,
                              save_state=store.save_state, clock_fn=time.monotonic)
        ok, _, _ = run_cmd(ctx, root, "verify", "test.log", state=st)
        channel.send(ok)
        channel.recv()


class ExecutionProbeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.store = RunStore(self.root)
        self.st = RunState("run", "test", State.VERIFYING, management_mode="conversation",
                           verify_substep=VerifySubstep.COMMIT_AND_VERIFY)
        self.store.save_state(self.st)

    def status(self):
        return load_run_status(self.root, config_path=self.root / "repos.json")["execution"]

    def test_observation_cannot_extend_timeout(self):
        result = run_logged_command(
            [sys.executable, "-c", "import time; time.sleep(.35); open('late','w').close()"],
            self.root, self.root / "log", timeout_sec=.15, on_started=lambda _: time.sleep(.55),
        )
        self.assertTrue(result.timed_out)
        self.assertFalse((self.root / "late").exists())

    def test_setup_records_probe_action(self):
        from unittest.mock import patch

        from factory.engine_stages import handle_workspace_ready
        from factory.execution_probe import ExecutionProbe, read_observation
        from tests.test_engine_e2e import _create_temp_git_env, _seed_frozen_run

        _, repo, _ = _create_temp_git_env(self.root)
        store, _, st = _seed_frozen_run(repo, ui_touched=False)
        st.state = State.QUEUED
        cfg = RepoConfig(name="test", root=str(repo), workspace_setup=[["true"]])
        ctx = SimpleNamespace(store=store, intake=store.load_intake(), repo_cfg=cfg, probe=ExecutionProbe(store),
                              save_state=store.save_state, sync_skills_script=None)
        seen = []

        def install(*args, **kwargs):
            seen.append(read_observation(store, st).action)

        with store.acquire_lock(), patch("factory.git_ops._run_setup_command", install):
            handle_workspace_ready(ctx, st)
        self.assertEqual(seen, ["setup"])

    def test_detail(self):
        status = load_run_status(self.root, config_path=self.root / "repos.json")
        self.assertIn("execution", status)
        self.assertEqual(status["management_mode"], "conversation")

    def test_verify_is_live_only_with_child(self):
        gate = self.root / "gate"
        gate.unlink(missing_ok=True)
        parent, child = multiprocessing.Pipe()
        proc = multiprocessing.get_context("spawn").Process(target=worker, args=(self.root, child))
        try:
            proc.start()
            child.close()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if (self.root / "pid").is_file() and (self.root / "pid").read_text() and self.status()["actor"] == "factory":
                    break
                time.sleep(.01)
            live = self.status()
            self.assertEqual(live["actor"], "factory")
            self.assertIn("全量验证", live["action"])
            path = self.root / "execution.json"
            data = json.loads(path.read_text())
            self.assertEqual(data["child"]["pid"], int((self.root / "pid").read_text()))
            data["child"]["starttime"] += 1
            self.store.write_json_atomic(path, data)
            self.assertNotEqual(self.status()["confidence"], "confirmed")
            data["child"]["starttime"] -= 1
            self.store.write_json_atomic(path, data)
            gate.touch()
            self.assertTrue(parent.poll(5))
            self.assertTrue(parent.recv())
            self.assertNotEqual(self.status()["confidence"], "confirmed")
            parent.send(True)
        finally:
            gate.touch()
            parent.close()
            proc.join(2)
            if proc.is_alive():
                proc.kill()
                proc.join()
        with self.store.acquire_lock():
            self.assertNotEqual(self.status()["confidence"], "confirmed")

    def test_missing_command_never_reports_running(self):
        started = []
        result = run_logged_command(["/nonexistent/command"], self.root, self.root / "log",
                                    on_started=started.append)
        self.assertEqual(result.returncode, 127)
        self.assertFalse(started)
        self.assertNotIn("正在执行全量验证", self.status()["action"])
        ctx = SimpleNamespace(repo_cfg=RepoConfig(name="test", root=str(self.root), commands={}))
        self.assertTrue(run_cmd(ctx, self.root, "verify", "test.log")[0])
        self.assertNotIn("正在执行全量验证", self.status()["action"])

    def test_pid_reuse_and_visual_switch(self):
        from factory.execution_probe import ExecutionProbe

        st = RunState("run", "test", State.REVERIFYING, reverify_origin=ReverifyOrigin.RESOLVING)
        with self.store.acquire_lock():
            probe = ExecutionProbe(self.store)
            self.store.save_state(st)
            probe.record(st, "commit")
            self.assertEqual(self.status()["actor"], "factory")
            path = self.root / "execution.json"
            data = json.loads(path.read_text())
            data["worker"]["starttime"] += 1
            self.store.write_json_atomic(path, data)
            self.assertNotEqual(self.status()["confidence"], "confirmed")
            probe.record(st, "commit")
            st.ui_checkpoint = dict(stage="REVERIFYING", phase="reviewing", sequence=1,
                                    run_id="run", origin="RESOLVING")
            st.active_agent = ActiveAgentRef("a", st.state, VerifySubstep.CAPTURE_AND_CHECK_UI, dispatch_token=self.root.name)
            self.store.save_state(st)
            self.assertNotEqual(self.status()["confidence"], "confirmed")
            probe.record(st, "agent", inspected=AgentStatus("a", "running"))
            self.assertEqual(self.status()["actor"], "agent")
            self.assertNotIn(self.root.name, path.read_text())
            st.active_agent.dispatch_token = str(self.root)
            self.store.save_state(st)
            self.assertNotEqual(self.status()["confidence"], "confirmed")

    def test_ci_requires_matching_pending_and_recent_observation(self):
        from factory.execution_probe import ExecutionProbe

        st = RunState("run", "test", State.CI_WAITING, head_sha="head", pr_number=1, worktree_path=str(self.root))
        self.store.save_state(st)
        probe = ExecutionProbe(self.store)
        path = self.root / "execution.json"
        with self.store.acquire_lock():
            for sha in ("other", "head"):
                def observe(_, sha=sha):
                    self.assertEqual(self.status()["actor"], "ci" if sha == "head" else "unknown")
                    if sha == "head":
                        data = json.loads(path.read_text())
                        for offset in (-16, 1):
                            data["observed_at"] = (datetime.now(timezone.utc) + timedelta(seconds=offset)).isoformat()
                            self.store.write_json_atomic(path, data)
                            self.assertEqual(self.status()["confidence"], "last_seen")
                    raise InterruptedError
                ctx = SimpleNamespace(store=self.store, repo_cfg=RepoConfig(name="test", root=str(self.root)),
                                      probe=probe, sleep_fn=observe, clock_fn=time.monotonic,
                                      scm=SimpleNamespace(get_ci_status=lambda *_, sha=sha: CIStatus(sha, "PENDING", observed_head_sha=sha)))
                with self.assertRaises(InterruptedError):
                    handle_ci_waiting(ctx, st)
                self.assertFalse(path.exists())

    def test_legacy_status_and_untrusted_sidecar(self):
        from factory.execution_probe import ExecutionProbe

        self.st.management_mode = None
        self.store.save_state(self.st)
        with self.store.acquire_lock():
            probe = ExecutionProbe(self.store)
            probe.record(self.st, "commit")
            path = self.root / "execution.json"
            path.rename(self.root / "other")
            path.symlink_to("other")
            status = load_run_status(self.root, config_path=self.root / "repos.json")
            self.assertEqual(status["management_mode"], "project")
            self.assertNotEqual(status["execution"]["confidence"], "confirmed")
            self.assertIsNone(self.store.load_state().management_mode)

    def test_github_pending_requires_actual_pr_head(self):
        from unittest.mock import patch

        from factory.execution_probe import ExecutionProbe
        from factory.scm.github import GitHubAdapter

        st = RunState("run", "test", State.CI_WAITING, head_sha="head", pr_number=1, worktree_path=str(self.root))
        self.store.save_state(st)
        adapter = GitHubAdapter()
        with self.store.acquire_lock():
            for actual in ("head", "other", None):
                payload = {"mergeStateStatus": "UNKNOWN"}
                if actual is not None:
                    payload["headRefOid"] = actual
                result = subprocess.CompletedProcess([], 0, json.dumps(payload))

                def observe(_, actual=actual):
                    self.assertEqual(self.status()["actor"], "ci" if actual == "head" else "unknown")
                    raise InterruptedError

                ctx = SimpleNamespace(store=self.store, repo_cfg=RepoConfig(name="test", root=str(self.root)),
                                      probe=ExecutionProbe(self.store), sleep_fn=observe, clock_fn=time.monotonic,
                                      scm=adapter)
                with self.subTest(actual=actual), patch.object(adapter, "_run_gh", return_value=result):
                    ci = adapter.get_ci_status(self.root, 1, "head")
                    self.assertEqual((ci.state, ci.head_sha), ("PENDING", "head"))
                    with self.assertRaises(InterruptedError):
                        handle_ci_waiting(ctx, st)

    def test_merge_survives_document_commands(self):
        from unittest.mock import patch

        from factory.execution_probe import ExecutionProbe, operation

        st = RunState("run", "test", State.MERGING)
        self.store.save_state(st)
        cfg = RepoConfig(name="test", root=str(self.root),
                         commands={"pr_docs_check": [sys.executable, "-c", "import time;time.sleep(.15)"]})
        probe = ExecutionProbe(self.store)
        ctx = SimpleNamespace(probe=probe, store=self.store, repo_cfg=cfg)
        during = []
        original = probe.record

        def sample(*args, **kwargs):
            original(*args, **kwargs)
            if kwargs.get("pid"):
                during.append(self.status()["actor"])

        with self.store.acquire_lock(), operation(probe, st, "merge"):
            with patch.object(probe, "record", sample):
                self.assertTrue(run_cmd(ctx, self.root, "pr_docs_check", "docs", state=st)[0])
            self.assertEqual((during, self.status()["actor"]), (["factory"], "factory"))
        self.assertNotEqual(self.status()["actor"], "factory")

    def test_slow_state_save_does_not_refresh_inspection(self):
        from unittest.mock import patch

        from factory.engine import FactoryEngine
        from factory.models import IntakeOverrides

        class Clock(datetime):
            offset = 0

            @classmethod
            def now(cls, tz=None):
                return super().now(tz) + timedelta(seconds=cls.offset)

        st = RunState("run", "test", State.PLANNING, active_agent=ActiveAgentRef("a", State.PLANNING))
        runner = SimpleNamespace(inspect=lambda aid: AgentStatus(aid, "running"))
        engine = FactoryEngine(self.store, RepoConfig("test", str(self.root)), runner, None)

        def slow_save(state):
            Clock.offset = 17
            self.store.save_state(state)

        def wait(*_):
            self.assertEqual(self.status()["confidence"], "last_seen")
            raise InterruptedError

        runner.wait = wait
        with self.store.acquire_lock(), patch("factory.engine_dispatch.datetime", Clock), \
                patch("factory.execution_probe.datetime", Clock), patch.object(engine, "_save_state", slow_save), \
                self.assertRaises(InterruptedError):
            engine._dispatch_stage_agent(SimpleNamespace(overrides=IntakeOverrides()), st, State.PLANNING, None, 1)

    def test_slow_required_checks_do_not_refresh_pr_receipt(self):
        from unittest.mock import patch

        from factory.execution_probe import ExecutionProbe
        from factory.scm.github import GitHubAdapter

        class Clock(datetime):
            offset = 0

            @classmethod
            def now(cls, tz=None):
                return super().now(tz) + timedelta(seconds=cls.offset)

        def required(*_):
            Clock.offset = 17
            return {"build"}

        def observe(_):
            self.assertEqual(self.status()["confidence"], "last_seen")
            raise InterruptedError

        st = RunState("run", "test", State.CI_WAITING, head_sha="head", pr_number=1, worktree_path=str(self.root))
        self.store.save_state(st)
        adapter = GitHubAdapter()
        payload = {"mergeStateStatus": "BLOCKED", "headRefOid": "head", "baseRefName": "main"}
        result = subprocess.CompletedProcess([], 0, json.dumps(payload))
        ctx = SimpleNamespace(store=self.store, repo_cfg=RepoConfig(name="test", root=str(self.root)),
                              probe=ExecutionProbe(self.store), sleep_fn=observe, clock_fn=time.monotonic, scm=adapter)
        with self.store.acquire_lock(), patch("factory.scm.github.datetime", Clock), \
                patch("factory.execution_probe.datetime", Clock), patch.object(adapter, "_run_gh", return_value=result), \
                patch.object(adapter, "_required_names", required), self.assertRaises(InterruptedError):
            handle_ci_waiting(ctx, st)
