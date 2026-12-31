"""Terminal cleanup through real CLI processes and the isolated Paseo fixture."""

import json
import os
import signal
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from factory import engine_cleanup, git_ops, watchdog
from factory.cli_stubs import StubRunner
from factory.engine_cleanup import abort_run, finish_cleanup, load_run_repo_config
from factory.models import ActiveAgentRef
from factory.runner.paseo import PaseoRunner
from factory.states import State
from factory.store import RunStore
from tests.test_origin_agent_binding_e2e import _E2EHarness, _init_git_repo_with_remote, _run_git


class CleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.h = _E2EHarness(self.base)
        self.addCleanup(self.h.cleanup_processes)
        repo, _ = _init_git_repo_with_remote(self.base, "target")
        self.repo = repo
        cfg = self.h.write_config({"target": {"root": str(repo)}})
        self.rid, self.directory, _ = self.h.init_and_freeze(
            "target", "Cleanup", cfg, paseo_agent_id=None
        )
        self.args = ["--run", str(self.directory), "--config", str(cfg)]
        self.store = RunStore(self.directory)

    def cli(self, cmd, *args):
        rc, out = self.h.invoke_cli([cmd, *self.args, *args])
        self.assertEqual(rc, 0, out)
        return out

    def pause(self):
        self.h.set_behavior({"needs_human_once": [self.rid + ":implementing"]})
        self.assertEqual(self.cli("run")["state"], "WAITING_HUMAN")
        state = self.store.load_state()
        self.assertEqual(state.paseo_workspace.archive_status, "pending")
        return state

    def check_done(self):
        state = self.store.load_state()
        self.assertEqual(state.state, State.ABORTED)
        self.assertEqual(state.paseo_workspace.archive_status, "done", state.paseo_workspace)
        self.assertFalse(Path(state.worktree_path).exists())
        self.assertTrue(
            (self.h.state_dir / (state.paseo_workspace.workspace_id + ".archived")).exists()
        )
        self.assertFalse(any(h.get("code") == "WORKER_CRASHED" for h in state.history))

    def start_supervised(self):
        ready = self.base / "ready"
        gate = dict(ready_file=str(ready), release_file=str(self.base / "release"))
        self.h.set_behavior({"wait_gates": {self.rid + ":implementing": gate}})
        self.cli("run", "--detach")
        self.h.wait_for_file(ready)
        return int((self.directory / "supervisor.pid").read_text())

    def test_checkout_during_remote_lookup_protects_local_branch(self):
        sha = _run_git(self.repo, "rev-parse", "HEAD")
        _run_git(self.repo, "branch", "race")
        real = git_ops._run_git_bytes

        def race(cwd, args, **kwargs):
            if args[0] == "ls-remote":
                _run_git(self.repo, "switch", "race")
            return real(cwd, args, **kwargs)

        with patch.object(git_ops, "_run_git_bytes", side_effect=race), self.assertRaises(git_ops.GitError):
            git_ops.delete_merged_branch(self.repo, "race", expected_head=sha)
        self.assertEqual(_run_git(self.repo, "rev-parse", "HEAD"), sha)

    def test_stub_retry_never_contacts_paseo_or_removes_bound_checkout(self):
        state = self.pause()
        self.h.set_behavior({"fail_archive": True})
        self.cli("abort")
        self.assertEqual(self.store.load_state().paseo_workspace.archive_status, "uncertain")
        self.h.set_behavior({})
        binary = self.h.bin_dir / "paseo"
        fixture = binary.rename(binary.with_name("fixture"))
        marker = self.base / "paseo-called"
        binary.write_text(f'#!/bin/sh\ntouch "{marker}"\nexec "{fixture}" "$@"\n')
        binary.chmod(0o700)
        rc, result = self.h.invoke_cli(
            ["retry-cleanup", *self.args], extra_env={"FACTORY_TEST_STUB_MODE": "1"}
        )
        self.assertEqual(rc, 0, result)
        self.assertFalse(marker.exists())
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "ABORTED")
        self.assertTrue(Path(state.worktree_path).is_dir())

    def test_supervisor_signal(self):
        from tests.test_cli_e2e import _wait_for_pid_exit

        pid = self.start_supervised()
        os.kill(pid, signal.SIGTERM)
        self.h.wait_for_run_settled(self.directory, {State.ABORTED}, timeout=8)
        self.assertTrue(_wait_for_pid_exit(pid))
        self.check_done()

    def test_concurrent_cli_abort(self):
        self.start_supervised()
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.cli("abort", "--reason", "cancel"), range(2)))
        self.assertEqual([r["state"] for r in results], ["ABORTED"] * 2)
        self.check_done()
        history = self.store.load_state().history
        self.assertEqual([h["reason"] for h in history if h["to"] == "ABORTED"], ["cancel"])

    def test_git_failure_retries_only_git(self):
        state = self.pause()
        _run_git(self.repo, "worktree", "lock", state.worktree_path)
        self.cli("abort")
        self.assertEqual(self.store.load_state().paseo_workspace.archive_status, "archived")
        self.assertTrue(Path(state.worktree_path).exists())
        _run_git(self.repo, "worktree", "unlock", state.worktree_path)
        self.cli("retry-cleanup")
        self.check_done()

    def test_stop_failure_preserves_reference_for_retry(self):
        self.start_supervised()
        self.h.set_behavior({"fail_stop": True})
        self.cli("abort")
        state = self.store.load_state()
        self.assertEqual(state.state, State.ABORTED)
        self.assertTrue(state.active_agent)
        self.assertTrue(Path(state.worktree_path).exists())
        self.h.set_behavior({})
        self.cli("retry-cleanup")
        self.check_done()

    def test_merged_failed_archive_retry(self):
        self.h.set_behavior({"fail_archive": True, "observe_state": str(self.store.state_path)})
        self.assertEqual(self.cli("run")["state"], "MERGED")
        state = self.store.load_state()
        self.assertTrue(Path(state.worktree_path).exists())
        self.assertTrue(state.paseo_workspace.recovery)
        self.assertEqual(self.cli("abort")["state"], "MERGED")
        self.h.set_behavior({})
        self.assertEqual(self.cli("retry-cleanup")["archive_status"], "done")
        self.assertEqual(self.store.load_state().history, state.history)
        self.assertFalse(Path(state.worktree_path).exists())

    def test_external_worktree_is_preserved_on_abort(self):
        external = self.base / "user"
        _run_git(self.repo, "worktree", "add", "-b", "user", str(external), "main")
        state = self.store.load_state()
        state.worktree_path = str(external)
        self.store.save_state(state)
        self.pause()
        self.cli("abort")
        self.assertTrue(external.is_dir())
        self.assertEqual(self.store.load_state().paseo_workspace.archive_status, "done")

    def test_unbound_factory_worktree_cleans_up_on_abort(self):
        state = self.pause()
        state.paseo_workspace = None
        self.store.save_state(state)
        self.cli("abort")
        self.assertFalse(Path(state.worktree_path).exists())
        self.assertTrue(self.cli("retry-cleanup")["ok"])

    def test_supervisor_signal_unavailable_and_timeout_preserve_request(self):
        for sent in (None, 123):
            with (
                self.subTest(sent=sent),
                patch.object(watchdog, "live_factory_pid_from_file", return_value=123) as live,
                patch.object(watchdog, "_signal_and_wait", return_value=sent) as signal_once,
                patch.object(watchdog.time, "monotonic", side_effect=[0, 999]),
                patch.object(watchdog.time, "sleep", side_effect=AssertionError("unbounded wait")),
            ):
                with self.assertRaises(OSError):
                    abort_run(
                        self.store, Path(self.args[-1]), lambda cfg: (StubRunner(),), None, "cancel"
                    )
                self.assertTrue(live.called)
                self.assertEqual(signal_once.call_count, 1)
                self.assertTrue((self.directory / "abort-request.json").is_file())
                self.assertEqual(self.store.load_state().state, State.DESIGN_FROZEN)

    def test_concurrent_abort_only_writer_relays_after_unlock(self):
        events = []

        def relay(store, state, *_):
            events.append((state.state, store.probe_lock()[0]))
            return {}

        def cancel(_):
            return abort_run(
                self.store, Path(self.args[-1]), lambda cfg: (StubRunner(),), relay, "cancel"
            )

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual([r["state"] for r in pool.map(cancel, range(2))], ["ABORTED"] * 2)
        self.assertEqual(events, [(State.ABORTED, False)])

    def test_branch_rejection_and_moved_branch_never_report_success(self):
        sha = "a" * 40
        for failure in ("remote", "local", "moved"):
            writes = []

            def git(cwd, args, failure=failure, writes=writes, **kw):
                out, rc = b"", 0
                if args[0] == "remote":
                    out = b"origin\n"
                if args[0] == "ls-remote" and failure != "local":
                    out = (
                        (sha if failure != "moved" else "b" * 40) + "\trefs/heads/factory/a\n"
                    ).encode()
                if args[0] in {"rev-parse", "show-ref", "for-each-ref"}:
                    out = sha.encode()
                if args[0] in {"push", "update-ref"} or "-D" in args:
                    writes.append(args)
                    if kw.get("check", True):
                        raise git_ops.GitError("refused")
                    rc = 1
                return subprocess.CompletedProcess(args, rc, out, b"")

            with (
                self.subTest(failure=failure),
                patch("factory.git_ops._run_git_bytes", side_effect=git),
            ):
                with self.assertRaises(git_ops.GitError):
                    git_ops.delete_merged_branch(self.repo, "factory/a", expected_head=sha)
                self.assertEqual(len(writes), int(failure in ("remote", "local")))

    def test_merged_branch_error_survives_as_archived_with_recovery(self):
        state = self.pause()
        state.state = State.MERGED
        state.head_sha = _run_git(self.repo, "rev-parse", state.branch)
        cfg = load_run_repo_config(self.store.load_intake(), Path(self.args[-1]))
        runner = PaseoRunner(binary=str(self.h.bin_dir / "paseo"))
        with (
            self.store.acquire_lock(),
            patch.dict(os.environ, self.h.make_env(), clear=True),
            patch.object(git_ops, "delete_merged_branch", side_effect=git_ops.GitError("rejected")),
        ):
            self.store.save_state(state)
            finish_cleanup(self.store, cfg, state, runner)
            saved = self.store.load_state()
            self.assertEqual(saved.state, State.MERGED)
            self.assertEqual(saved.paseo_workspace.archive_status, "archived")
            self.assertIn("retry-cleanup", saved.paseo_workspace.recovery)
            self.assertFalse(Path(saved.worktree_path).exists())
        self.assertEqual(self.cli("retry-cleanup")["archive_status"], "done")

    def test_retry_cleanup_preserves_worktree_switched_to_other_branch(self):
        state = self.pause()
        wt = Path(state.worktree_path)
        _run_git(self.repo, "worktree", "lock", str(wt))
        self.cli("abort")
        self.assertEqual(self.store.load_state().paseo_workspace.archive_status, "archived")
        _run_git(self.repo, "worktree", "unlock", str(wt))
        _run_git(wt, "switch", "-c", "user-work")
        draft = wt / "draft.txt"
        draft.write_text("keep me\n", encoding="utf-8")
        res = self.cli("retry-cleanup")
        self.assertFalse(res["ok"])
        self.assertEqual(res["archive_status"], "archived")
        self.assertTrue(draft.is_file())
        self.assertEqual(draft.read_text(encoding="utf-8"), "keep me\n")

    def test_unbound_stop_failure_preserves_active_agent_and_retries_safely(self):
        state = self.pause()
        aid, = state.paseo_workspace.agent_ids
        agent_file = self.h.state_dir / "agents" / (aid + ".json")
        agent_file.write_text(json.dumps(dict(json.loads(agent_file.read_text()), status="running")))
        state.paseo_workspace = None
        state.active_agent = ActiveAgentRef(aid, State.IMPLEMENTING)
        self.store.save_state(state)
        self.h.set_behavior({"fail_stop": True})
        self.cli("abort")
        saved = self.store.load_state()
        self.assertEqual(saved.state, State.ABORTED)
        self.assertIsNotNone(saved.active_agent)
        self.assertTrue(Path(saved.worktree_path).exists())
        self.h.set_behavior({})
        res = self.cli("retry-cleanup")
        self.assertTrue(res["ok"], res)
        self.assertEqual(json.loads(agent_file.read_text())["status"], "closed")
        self.assertIsNone(self.store.load_state().active_agent)
        self.assertFalse(Path(saved.worktree_path).exists())

    def test_unbound_retry_skips_stop_for_protected_agent(self):
        state = self.pause()
        aid, = state.paseo_workspace.agent_ids
        agent_file = self.h.state_dir / "agents" / (aid + ".json")
        agent_file.write_text(json.dumps(dict(json.loads(agent_file.read_text()), status="running")))
        state.paseo_workspace = None
        state.origin_agent_id = aid
        state.state = State.ABORTED
        state.active_agent = ActiveAgentRef(aid, State.IMPLEMENTING)
        self.store.save_state(state)
        res = self.cli("retry-cleanup")
        self.assertTrue(res["ok"], res)
        self.assertEqual(json.loads(agent_file.read_text())["status"], "running")
        self.assertIsNone(self.store.load_state().active_agent)
        self.assertFalse(Path(state.worktree_path).exists())

    def test_unbound_merged_branch_failure_retries_and_reports_status(self):
        state = self.pause()
        state.paseo_workspace = None
        state.state = State.MERGED
        state.head_sha = _run_git(self.repo, "rev-parse", state.branch)
        cfg = load_run_repo_config(self.store.load_intake(), Path(self.args[-1]))
        runner = PaseoRunner(binary=str(self.h.bin_dir / "paseo"))
        with (
            self.store.acquire_lock(),
            patch.dict(os.environ, self.h.make_env(), clear=True),
            patch.object(git_ops, "delete_merged_branch", side_effect=git_ops.GitError("rejected")),
        ):
            self.store.save_state(state)
            finish_cleanup(self.store, cfg, state, runner)
        self.assertFalse(Path(state.worktree_path).exists())
        self.assertEqual(_run_git(self.repo, "rev-parse", "--verify", f"refs/heads/{state.branch}"), state.head_sha)
        with (
            patch.dict(os.environ, self.h.make_env(), clear=True),
            patch.object(git_ops, "delete_merged_branch", side_effect=git_ops.GitError("still rejected")),
        ):
            failed = engine_cleanup.retry_cleanup(self.directory, Path(self.args[-1]), lambda _: (runner,))
        self.assertFalse(failed["ok"])
        self.assertTrue(failed["recovery"])
        done = self.cli("retry-cleanup")
        self.assertTrue(done["ok"], done)
        self.assertNotIn(state.branch, _run_git(self.repo, "branch", "--list", state.branch))

    def test_retry_cleanup_stops_legacy_planning_active_agent_and_verifies_stage_label(self):
        state = self.pause()
        aid, = state.paseo_workspace.agent_ids
        agent_file = self.h.state_dir / "agents" / (aid + ".json")
        agent_data = json.loads(agent_file.read_text())
        token = agent_data["labels"]["factory_dispatch"]
        agent_data["status"] = "running"
        agent_data["labels"]["factory_stage"] = "implementing"
        agent_file.write_text(json.dumps(agent_data))

        raw = state.to_dict()
        raw["state"] = "ABORTED"
        raw["active_agent"] = {
            "agent_id": aid,
            "state": "PLANNING",
            "substep": None,
            "round_num": 1,
            "provider": "codex",
            "result_path": str(self.directory / "results" / "planning-r1.json"),
            "launched_at": "2026-12-31T00:00:00Z",
            "dispatch_token": token,
        }
        self.store.write_json_atomic(self.store.state_path, raw)

        # Mismatched factory_stage label must fail ownership check in _reconcile.
        mismatch = self.cli("retry-cleanup")
        self.assertFalse(mismatch["ok"])
        self.assertEqual(json.loads(agent_file.read_text())["status"], "running")

        # Restoring matching legacy label succeeds even after prior failure saved normalized state.
        agent_data["labels"]["factory_stage"] = "planning"
        agent_file.write_text(json.dumps(agent_data))
        status_out = self.cli("status")
        self.assertEqual(status_out["state"], "ABORTED")
        self.assertEqual(status_out["active_agent"]["agent_id"], aid)
        self.assertIsNone(status_out["active_agent"]["state"])

        res = self.cli("retry-cleanup")
        self.assertTrue(res["ok"], res)
        self.assertEqual(json.loads(agent_file.read_text())["status"], "closed")
        self.assertIsNone(self.store.load_state().active_agent)
        self.check_done()

    def test_retry_cleanup_stops_legacy_audit_pending_dispatch(self):
        state = self.pause()
        aid, = state.paseo_workspace.agent_ids
        agent_file = self.h.state_dir / "agents" / (aid + ".json")
        agent_data = json.loads(agent_file.read_text())
        token = agent_data["labels"]["factory_dispatch"]
        agent_data["status"] = "running"
        agent_data["labels"]["factory_stage"] = "verifying_audit"
        agent_file.write_text(json.dumps(agent_data))

        raw = state.to_dict()
        raw["state"] = "ABORTED"
        raw["active_agent"] = None
        raw["paseo_workspace"]["agent_ids"] = []
        raw["pending_dispatch"] = {
            "token": token,
            "stage": "VERIFYING",
            "substep": "AUDIT_AND_WIKI",
            "round_num": 1,
            "provider": "codex",
            "result_path": str(self.directory / "results" / "verifying_audit-r1.json"),
        }
        self.store.write_json_atomic(self.store.state_path, raw)

        status_out = self.cli("status")
        self.assertEqual(status_out["state"], "ABORTED")
        self.assertEqual(status_out["paseo_workspace"]["pending_dispatch"]["stage"], "VERIFYING")
        self.assertIsNone(status_out["paseo_workspace"]["pending_dispatch"]["substep"])

        res = self.cli("retry-cleanup")
        self.assertTrue(res["ok"], res)
        self.assertEqual(json.loads(agent_file.read_text())["status"], "closed")
        loaded = self.store.load_state()
        self.assertIsNone(loaded.pending_dispatch)
        self.assertEqual(loaded.paseo_workspace.dispatch_tokens.get(aid), token)
        self.check_done()
