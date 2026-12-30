"""Terminal cleanup through real CLI processes and the isolated Paseo fixture."""

import json
import os
import signal
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from factory import engine_cleanup, git_ops, watchdog
from factory.cli import _build_runtime_adapters
from factory.cli_stubs import StubRunner
from factory.engine_cleanup import abort_run, finish_cleanup, load_run_repo_config, retry_cleanup
from factory.models import ActiveAgentRef
from factory.runner.base import RunnerError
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

    def test_ignored_write_after_inventory_survives_cleanup(self):
        state = self.pause()
        wt = Path(state.worktree_path)
        with (self.repo / ".git/info/exclude").open("a") as f:
            print("late.txt", file=f)
        real = git_ops._run_git_bytes

        def race(cwd, args, **kwargs):
            if args[:2] in (["worktree", "remove"], ["worktree", "move"]):
                (wt / "late.txt").write_text("draft")
            return real(cwd, args, **kwargs)

        cfg = load_run_repo_config(self.store.load_intake(), Path(self.args[-1]))
        with self.store.acquire_lock(), patch.dict(os.environ, self.h.make_env(), clear=True), patch.object(
            git_ops, "_run_git_bytes", side_effect=race
        ):
            engine_cleanup.abort_locked(self.store, cfg, PaseoRunner(binary=str(self.h.bin_dir / "paseo")), "test")
        drafts = list(wt.parent.rglob("late.txt"))
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0].read_text(), "draft")
        self.assertEqual(_run_git(drafts[0].parent, "branch", "--show-current"), state.branch)
        self.check_done()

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

    def test_unbound_retained_checkout_requires_manual_review(self):
        state = self.pause()
        state.paseo_workspace = None
        self.store.save_state(state)
        self.cli("abort")
        result = self.cli("retry-cleanup")
        self.assertFalse(result["ok"])
        self.assertIn("人工", result["recovery"])
        self.assertTrue(Path(state.worktree_path).exists())

    def test_stop_owned_pending_permissions(self):
        state = self.pause()
        aid, = state.paseo_workspace.agent_ids
        path = self.h.state_dir / "agents" / (aid + ".json")
        path.write_text(json.dumps(dict(json.loads(path.read_text()), status="running")))
        state.active_agent = ActiveAgentRef(aid, State.IMPLEMENTING)
        self.store.save_state(state)
        cfg = load_run_repo_config(self.store.load_intake(), Path(self.args[-1]))
        runner = PaseoRunner(binary=str(self.h.bin_dir / "paseo"))
        inspect = runner.inspect

        def pending(agent_id):
            result = inspect(agent_id)
            result.raw["PendingPermissions"] = ["request"]
            return result

        with self.store.acquire_lock(), patch.dict(os.environ, self.h.make_env(), clear=True), patch.object(
            runner, "inspect", side_effect=pending
        ):
            engine_cleanup.abort_locked(self.store, cfg, runner, "cancel")
        self.assertEqual(json.loads(path.read_text())["status"], "closed")
        self.assertEqual(self.store.load_state().paseo_workspace.error, "PASEO_STOP_FAILED")
        self.assertTrue(Path(state.worktree_path).exists())

    def test_baseline_error_still_stops_owned_agent(self):
        state = self.pause()
        aid, = state.paseo_workspace.agent_ids
        path = self.h.state_dir / "agents" / (aid + ".json")
        path.write_text(json.dumps(dict(json.loads(path.read_text()), status="running")))
        state.active_agent = ActiveAgentRef(aid, State.IMPLEMENTING)
        self.store.save_state(state)
        cfg = load_run_repo_config(self.store.load_intake(), Path(self.args[-1]))
        with self.store.acquire_lock(), patch.dict(os.environ, self.h.make_env(), clear=True), patch.object(
            engine_cleanup, "cleanup_fingerprint", side_effect=OSError
        ):
            engine_cleanup.abort_locked(self.store, cfg, PaseoRunner(binary=str(self.h.bin_dir / "paseo")), "test")
        self.assertEqual(json.loads((self.h.state_dir / "agents" / (aid + ".json")).read_text())["status"], "closed")
        self.assertFalse(self.cli("retry-cleanup")["ok"])
        self.assertTrue(Path(state.worktree_path).exists())

    def test_foreign_agent_blocks_cleanup_then_retry_without_launch(self):
        state = self.pause()
        directory = self.h.state_dir / "agents"
        meta = json.loads(next(directory.glob("*.json")).read_text())
        foreign = directory / "foreign-agent.json"
        meta.update(agent_id="foreign-agent", labels={}, status="running")
        foreign.write_text(json.dumps(meta))
        self.cli("abort")
        self.assertTrue(Path(state.worktree_path).exists())
        self.assertTrue(self.store.load_state().paseo_workspace.recovery)
        self.assertEqual(json.loads(foreign.read_text())["status"], "running")
        foreign.unlink()
        self.cli("retry-cleanup")
        self.cli("retry-cleanup")
        self.check_done()
        self.assertEqual(len(self.h.read_run_events()), 1)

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

    def test_lost_archive_ack_does_not_infer_success_from_absence(self):
        state = self.pause()
        self.h.set_behavior({"lose_archive_ack": True})
        self.cli("abort")
        self.assertEqual(self.store.load_state().paseo_workspace.archive_status, "uncertain")
        self.cli("retry-cleanup")
        self.assertTrue(Path(state.worktree_path).exists())
        self.assertTrue((self.store.logs_dir / "paseo-cleanup.log").exists())

    def start_supervised(self):
        ready = self.base / "ready"
        gate = dict(ready_file=str(ready), release_file=str(self.base / "release"))
        self.h.set_behavior({"wait_gates": {self.rid + ":implementing": gate}})
        self.cli("run", "--detach")
        self.h.wait_for_file(ready)
        return int((self.directory / "supervisor.pid").read_text())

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

    def test_abort_preserves_untracked_draft_present_before_baseline(self):
        state = self.pause()
        draft = Path(state.worktree_path) / "draft.txt"
        draft.write_text("keep")
        self.cli("abort")
        self.assertTrue(draft.exists())
        self.assertEqual(self.store.load_state().paseo_workspace.error, "PASEO_GIT_FAILED")
        self.assertFalse(self.cli("retry-cleanup")["ok"])
        self.assertEqual(draft.read_text(), "keep")

    def test_abort_and_retry_preserve_ignored_draft_present_before_baseline(self):
        state = self.pause()
        wt = Path(state.worktree_path)
        draft = wt / "cache" / "draft.txt"
        with (self.repo / ".git/info/exclude").open("a") as excluded:
            excluded.write("\ncache/\n")
        draft.parent.mkdir()
        draft.write_text("keep")
        for command in ("abort", "retry-cleanup"):
            self.cli(command)
            saved = self.store.load_state()
            self.assertTrue(draft.exists(), command)
            self.assertEqual(draft.read_text(), "keep")
            self.assertEqual(saved.state, State.ABORTED)
            self.assertEqual(saved.paseo_workspace.archive_status, "archived")
            self.assertEqual(saved.paseo_workspace.error, "PASEO_GIT_FAILED")
            self.assertIn("git ls-files --others", saved.paseo_workspace.recovery)

    def test_abort_preserves_assume_unchanged_draft(self):
        self._check_flagged_draft("--assume-unchanged", "h", retry=False)

    def test_abort_preserves_skip_worktree_draft(self):
        self._check_flagged_draft("--skip-worktree", "S", retry=False)

    def test_retry_preserves_assume_unchanged_draft(self):
        self._check_flagged_draft("--assume-unchanged", "h", retry=True)

    def test_retry_preserves_skip_worktree_draft(self):
        self._check_flagged_draft("--skip-worktree", "S", retry=True)

    def _check_flagged_draft(self, flag, tag, *, retry):
        wt = Path(self.pause().worktree_path)
        draft = wt / "README.md"
        _run_git(wt, "update-index", flag, "--", draft.name)
        draft.write_text("local draft")
        if retry:
            _run_git(self.repo, "worktree", "lock", str(wt))
        self.cli("abort")
        if retry:
            self.assertTrue(draft.exists())
            _run_git(self.repo, "worktree", "unlock", str(wt))
            result = self.cli("retry-cleanup")
            self.assertFalse(result["ok"], result)
        saved = self.store.load_state()
        self.assertTrue(draft.exists(), saved.paseo_workspace.archive_status)
        self.assertEqual(draft.read_text(), "local draft")
        self.assertEqual(_run_git(wt, "ls-files", "-v", "--", draft.name), f"{tag} README.md")
        self.assertEqual(saved.state, State.ABORTED)
        self.assertEqual(saved.paseo_workspace.archive_status, "archived")
        self.assertEqual(saved.paseo_workspace.error, "PASEO_GIT_FAILED")
        self.assertIn("git ls-files -v", saved.paseo_workspace.recovery)

    def test_attention_then_closed_with_sparse_activity_counters(self):
        self._sparse_cleanup(False)

    def test_agent_already_archived_before_workspace(self):
        self._sparse_cleanup(True)

    def _sparse_cleanup(self, archived):
        self.pause()
        cfg = load_run_repo_config(self.store.load_intake(), Path(self.args[-1]))
        runner = PaseoRunner(binary=str(self.h.bin_dir / "paseo"))
        command = runner._workspace_command
        stamp = "2026-12-29T17:36:30.913Z"

        def sparse(*args):
            nonlocal archived
            data = json.loads(command(*args))
            if args[:2] == ("workspace", "archive"):
                archived = True
            elif args[:2] == ("workspace", "ls") and data:
                data[0]["status"] = "done" if archived else "attention"
            elif args[0] == "ls":
                data[0].pop("backgroundWork")
                if archived:
                    data[0].pop("waitingOn")
                    data[0].update(status="closed", archivedAt=stamp)
            elif args[0] == "inspect":
                data.update(
                    Archived=archived,
                    ArchivedAt=stamp if archived else None,
                    PendingPermissions=[],
                    Status="closed" if archived else "idle",
                )
            return json.dumps(data)

        with (
            self.store.acquire_lock(),
            patch.dict(os.environ, self.h.make_env(), clear=True),
            patch.object(runner, "_workspace_command", side_effect=sparse),
        ):
            engine_cleanup.abort_locked(self.store, cfg, runner, "cancel")
        self.check_done()

    def test_sparse_counters_require_consistent_inspection(self):
        state = self.pause()
        runner = PaseoRunner(binary=str(self.h.bin_dir / "paseo"))
        with patch.dict(os.environ, self.h.make_env(), clear=True):
            (agent,) = runner.list_agents()
            inspected = runner.inspect(agent.id)
        idle = replace(agent, background_work=None)
        stamp = "2026-12-29T17:36:30.913Z"
        closed = replace(idle, waiting_on=None, status="closed", archived_at=stamp)
        state.paseo_workspace.archive_status = "archived"
        raw = dict(inspected.raw, Archived=False, ArchivedAt=None, PendingPermissions=[])
        with (
            patch.object(runner, "list_agents", return_value=[idle]),
            patch.object(runner, "inspect", return_value=replace(inspected, raw=raw)),
            self.assertRaises(ValueError),
        ):
            engine_cleanup._members(state, runner)
        for row, changes in (
            (idle, dict(PendingPermissions=None)),
            (idle, dict(PendingPermissions=["request"])),
            (idle, dict(Archived=True)),
            (idle, dict(WaitingOn=1)),
            (idle, dict(BackgroundWork={"count": 1})),
            (idle, dict(pendingPermissions=["request"])),
            (idle, dict(workspaceId="other")),
            (idle, dict(cwd="/other")),
            (replace(idle, waiting_on=None), {}),
            (replace(idle, waiting_on=1), {}),
            (replace(idle, background_work={"count": 1}), {}),
            (replace(idle, status="unknown"), {}),
            (replace(idle, status="error"), {}),
            (replace(closed, archived_at=None), {}),
            (closed, dict(Archived=False)),
            (closed, dict(ArchivedAt="different")),
            (closed, dict(PendingPermissions=["request"])),
            (replace(closed, waiting_on=1), {}),
        ):
            archived = row.status == "closed"
            state.paseo_workspace.archive_status = "archived" if archived else "pending"
            raw = dict(
                inspected.raw,
                Status=row.status,
                Archived=archived,
                ArchivedAt=stamp if archived else None,
                PendingPermissions=[],
            )
            raw.update(changes)
            with (
                self.subTest(row=row, changes=changes),
                patch.object(runner, "list_agents", return_value=[row]),
                patch.object(
                    runner, "inspect", return_value=replace(inspected, raw=raw, status=row.status)
                ),
                self.assertRaises(RunnerError if {"workspaceId", "cwd"} & changes.keys() else ValueError),
            ):
                engine_cleanup._members(state, runner)

    def test_git_failure_retries_only_git(self):
        state = self.pause()
        _run_git(self.repo, "worktree", "lock", state.worktree_path)
        self.cli("abort")
        self.assertEqual(self.store.load_state().paseo_workspace.archive_status, "archived")
        self.assertTrue(Path(state.worktree_path).exists())
        _run_git(self.repo, "worktree", "unlock", state.worktree_path)
        project_path = next(self.h.state_dir.glob("project-*.json"))
        original = project_path.read_text()
        project_path.write_text(json.dumps(dict(json.loads(original), projectId="new-project")))
        self.assertFalse(self.cli("retry-cleanup")["ok"])
        self.assertTrue(Path(state.worktree_path).exists())
        project_path.write_text(original)
        self.cli("retry-cleanup")
        self.check_done()

    def locked_abort(self):
        state = self.pause()
        wt = Path(state.worktree_path)
        _run_git(self.repo, "worktree", "lock", str(wt))
        self.cli("abort")
        self.assertEqual(self.store.load_state().paseo_workspace.archive_status, "archived")
        _run_git(self.repo, "worktree", "unlock", str(wt))
        return wt

    def test_retry_preserves_new_ignored_file(self):
        wt = self.locked_abort()
        draft = wt / "draft.txt"
        with (self.repo / ".git/info/exclude").open("a") as excluded:
            excluded.write("\ndraft.txt\n")
        draft.write_text("keep")
        for _ in range(2):
            self.assertFalse(self.cli("retry-cleanup")["ok"])
            self.assertEqual(draft.read_text(), "keep")

    def test_retry_preserves_modified_tracked_file(self):
        wt = self.locked_abort()
        draft = wt / "README.md"
        draft.write_text("modified")
        self.assertFalse(self.cli("retry-cleanup")["ok"])
        self.assertEqual(draft.read_text(), "modified")

    def test_retry_preserves_advanced_abort_head(self):
        wt = self.locked_abort()
        _run_git(wt, "commit", "--allow-empty", "-m", "user")
        self.assertFalse(self.cli("retry-cleanup")["ok"])
        self.assertTrue(wt.is_dir())

    def test_first_cleanup_preserves_remote_even_at_merged_sha(self):
        self.assertEqual(self.cli("run")["state"], "MERGED")
        state = self.store.load_state()
        ref = f"refs/heads/{state.branch}"
        self.assertEqual(
            _run_git(self.repo, "ls-remote", "origin", ref), f"{state.head_sha}\t{ref}"
        )
        self.assertEqual(state.paseo_workspace.archive_status, "archived")
        self.assertIn("远端", state.paseo_workspace.recovery)
        self.assertFalse(Path(state.worktree_path).exists())

    def assert_draft_protected(self, state):
        draft = Path(state.worktree_path) / "new-user-draft.txt"
        draft.write_text("keep")
        result = self.cli("retry-cleanup")
        self.assertTrue(draft.exists(), result)
        self.assertEqual(draft.read_text(), "keep")
        self.assertFalse(result["ok"])
        self.assertTrue(result["recovery"])
        self.assertEqual(self.store.load_state().state, state.state)

    def test_stop_failure_then_new_draft(self):
        self.start_supervised()
        self.h.set_behavior({"fail_stop": True})
        self.cli("abort")
        state = self.store.load_state()
        self.assertTrue(state.active_agent)
        self.h.set_behavior({})
        self.assert_draft_protected(state)
        self.assertIsNone(self.store.load_state().active_agent)
        self.assertTrue(state.paseo_workspace.cleanup_head)
        self.assertTrue(state.paseo_workspace.cleanup_fingerprint)

    def test_missing_abort_baseline_is_never_backfilled(self):
        state = self.pause()
        state.state = State.ABORTED
        state.paseo_workspace.archive_status = "failed"
        self.store.save_state(state)
        for _ in range(2):
            result = self.cli("retry-cleanup")
            self.assertTrue(Path(state.worktree_path).is_dir())
            self.assertFalse(result["ok"])
            self.assertIn("基线", result["recovery"])
            saved = self.store.load_state().paseo_workspace
            self.assertIsNone(saved.cleanup_head)
            self.assertIsNone(saved.cleanup_fingerprint)

    def test_retry_after_only_merge_terminal_state_was_saved(self):
        state = self.pause()
        state.state = State.MERGED
        state.head_sha = _run_git(self.repo, "rev-parse", state.branch)
        self.store.save_state(state)
        self.assert_draft_protected(state)
        self.assertIsNone(self.store.load_state().paseo_workspace.cleanup_head)

    def test_binding_failure_then_new_draft(self):
        self.pause()
        project = next(self.h.state_dir.glob("project-*.json"))
        original = project.read_text()
        project.write_text(json.dumps(dict(json.loads(original), projectId="other")))
        self.cli("abort")
        state = self.store.load_state()
        self.assertEqual(state.paseo_workspace.archive_status, "failed")
        project.write_text(original)
        self.assert_draft_protected(state)
        self.assertTrue(state.paseo_workspace.cleanup_fingerprint)

    def test_interrupted_merge_inspection_preserves_early_baseline(self):
        state = self.pause()
        state.state = State.MERGED
        state.head_sha = _run_git(self.repo, "rev-parse", state.branch)
        cfg = load_run_repo_config(self.store.load_intake(), Path(self.args[-1]))
        runner = PaseoRunner(binary=str(self.h.bin_dir / "paseo"))
        with (
            self.store.acquire_lock(),
            patch.dict(os.environ, self.h.make_env(), clear=True),
            patch("factory.engine_cleanup.verify_cleanup_binding", side_effect=SystemExit),
        ):
            self.store.save_state(state)
            with self.assertRaises(SystemExit):
                finish_cleanup(self.store, cfg, state, runner)
        saved = self.store.load_state()
        self.assertEqual(saved.paseo_workspace.cleanup_head, state.head_sha)
        self.assertTrue(saved.paseo_workspace.cleanup_fingerprint)
        self.assert_draft_protected(saved)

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
        self.assertEqual(
            json.loads((self.h.state_dir / "archive.jsonl").read_text()),
            dict(
                workspace=state.paseo_workspace.workspace_id,
                delivery="MERGED",
                exists=True,
                archive="archiving",
            ),
        )
        self.assertTrue(Path(state.worktree_path).exists())
        self.assertTrue(state.paseo_workspace.recovery)
        self.assertEqual(self.cli("abort")["state"], "MERGED")
        self.h.set_behavior({})
        # Fake SCM leaves the merged remote ref in place, so retry must preserve it.
        self.assertEqual(self.cli("retry-cleanup")["archive_status"], "archived")
        ref = f"refs/heads/{state.branch}"
        self.assertEqual(
            _run_git(self.repo, "ls-remote", "origin", ref), f"{state.head_sha}\t{ref}"
        )
        config_path = Path(self.args[-1])
        config = json.loads(config_path.read_text())
        config["defaults"]["delete_branch_on_merge"] = False
        config_path.write_text(json.dumps(config))
        self.assertEqual(self.cli("retry-cleanup")["archive_status"], "done")
        self.assertEqual(self.store.load_state().history, state.history)
        self.assertEqual(len(self.h.read_run_events()), len(state.paseo_workspace.agent_ids))
        self.assertFalse(Path(state.worktree_path).exists())

    def test_external_worktree_agent_archive_independent(self):
        external = self.base / "user"
        _run_git(self.repo, "worktree", "add", "-b", "user", str(external), "main")
        state = self.store.load_state()
        state.worktree_path = str(external)
        self.store.save_state(state)
        cfg = Path(self.args[-1])
        config = json.loads(cfg.read_text())
        config["defaults"]["runner"]["archive_agent_on_done"] = True
        cfg.write_text(json.dumps(config))
        self.pause()
        self.cli("abort")
        self.assertTrue(external.is_dir())
        self.assertEqual(self.store.load_state().paseo_workspace.archive_status, "done")
        agent = next((self.h.state_dir / "agents").glob("*.json"))
        # Frozen off at init. Config drift and a human pause cannot authorize stage archive.
        self.assertFalse((self.h.state_dir / "agent-archive.jsonl").exists())
        self.assertEqual(json.loads(agent.read_text())["status"], "closed")
        self.assertEqual(self.store.load_state().stage_archives, [])

    def test_user_arriving_during_member_check_prevents_archive(self):
        state = self.pause()
        self.h.set_behavior({"join_during_inspect": True})
        self.cli("abort")
        self.assertTrue(Path(state.worktree_path).exists())
        self.assertTrue(
            (self.h.state_dir / (state.paseo_workspace.workspace_id + ".json")).exists()
        )

    def test_inspect_run_conflict_blocks_archive(self):
        self._conflicting_inspect("Labels", "factory_run")

    def test_inspect_dispatch_conflict_blocks_archive(self):
        self._conflicting_inspect("labels", "factory_dispatch")

    def test_inspect_conflict_blocks_stop(self):
        self._conflicting_inspect("Labels", "factory_dispatch", running=True)

    def test_workspace_inspect_conflict_blocks_stop(self):
        self._conflicting_inspect("workspaceId", running=True)

    def test_background_inspect_conflict_blocks_stop(self):
        self._conflicting_inspect("Background", running=True, value=True)

    def test_id_inspect_conflict_blocks_stop(self):
        self._conflicting_inspect("id", running=True)

    def test_cwd_inspect_conflict_blocks_stop(self):
        self._conflicting_inspect("cwd", running=True)

    def _conflicting_inspect(self, key, field=None, *, running=False, value="other"):
        state = self.pause()
        cfg = load_run_repo_config(self.store.load_intake(), Path(self.args[-1]))
        runner = PaseoRunner(binary=str(self.h.bin_dir / "paseo"))
        aid, = state.paseo_workspace.agent_ids
        path = self.h.state_dir / "agents" / (aid + ".json")
        meta = json.loads(path.read_text())
        if running:
            meta["status"] = "running"
            path.write_text(json.dumps(meta))
            state.active_agent = ActiveAgentRef(aid, State.IMPLEMENTING)
            self.store.save_state(state)
        command = runner._workspace_command

        def conflict(*args):
            output = command(*args)
            if args[0] != "inspect":
                return output
            payload = json.loads(output)
            payload.update(Labels=meta["labels"], labels=meta["labels"])
            payload[key] = {**meta["labels"], field: "other"} if field else value
            return json.dumps(payload)

        with (
            self.store.acquire_lock(),
            patch.dict(os.environ, self.h.make_env(), clear=True),
            patch.object(runner, "_workspace_command", side_effect=conflict),
        ):
            engine_cleanup.abort_locked(self.store, cfg, runner, "cancel")
        self.assertEqual(json.loads(path.read_text())["status"], meta["status"])
        self.assertTrue((self.h.state_dir / (state.paseo_workspace.workspace_id + ".json")).exists())
        self.assertTrue(Path(state.worktree_path).exists())
        expected = "PASEO_STOP_FAILED" if running else "PASEO_MEMBERS_FAILED"
        self.assertEqual(self.store.load_state().paseo_workspace.error, expected)

    def test_inspection_warning_preserves_checkout(self):
        state = self.pause()
        self.h.set_behavior({"warn_inspect": True})
        self.cli("abort")
        self.assertTrue(Path(state.worktree_path).exists())
        self.assertTrue(self.store.load_state().paseo_workspace.recovery)

    def test_replaced_workspace_after_archive_prevents_first_delete(self):
        state = self.pause()
        self.h.set_behavior({"replace_workspace": True})
        self.cli("abort")
        self.assertTrue(Path(state.worktree_path).exists())
        self.assertEqual(self.store.load_state().paseo_workspace.archive_status, "archived")

    def test_new_member_after_archive_and_unwritable_log(self):
        state = self.pause()
        (self.store.logs_dir / "paseo-cleanup.log").mkdir()
        self.h.set_behavior({"join_after_archive": True})
        self.cli("abort")
        self.assertTrue(Path(state.worktree_path).exists())
        saved = self.store.load_state()
        self.assertEqual(saved.state, State.ABORTED)
        self.assertTrue(saved.paseo_workspace.recovery)

    def test_legacy_paseo_active_cannot_remove_checkout(self):
        state = self.pause()
        aid = state.paseo_workspace.agent_ids[0]
        state.paseo_workspace = None
        state.active_agent = ActiveAgentRef(aid, State.IMPLEMENTING)
        self.store.save_state(state)
        self.cli("abort")
        self.assertTrue(Path(state.worktree_path).exists())
        self.assertEqual(self.store.load_state().active_agent.agent_id, aid)
        self.assertEqual(
            json.loads((self.h.state_dir / "agents" / (aid + ".json")).read_text())["status"],
            "idle",
        )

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
        for failure in ("remote", "local", "moved", "retry"):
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
                    git_ops.delete_merged_branch(
                        self.repo,
                        "factory/a",
                        expected_head=sha,
                        preserve_remote=failure == "retry",
                    )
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

    def test_archive_retry_preserves_remote_even_at_merged_sha(self):
        state = self.pause()
        state.state = State.MERGED
        state.head_sha = _run_git(self.repo, "rev-parse", state.branch)
        config = Path(self.args[-1])
        cfg = load_run_repo_config(self.store.load_intake(), config)
        runner = PaseoRunner(binary=str(self.h.bin_dir / "paseo"))
        self.h.set_behavior({"fail_archive": True})
        writes = []
        real_git = git_ops._run_git_bytes

        def git(cwd, args, **kwargs):
            if args[0] == "ls-remote":
                row = f"{state.head_sha}\trefs/heads/{state.branch}\n"
                return subprocess.CompletedProcess(args, 0, row.encode(), b"")
            if args[0] in {"push", "update-ref"}:
                writes.append(args)
                return subprocess.CompletedProcess(args, 0, b"", b"")
            return real_git(cwd, args, **kwargs)

        with (
            patch.dict(os.environ, self.h.make_env(), clear=True),
            patch.object(git_ops, "_run_git_bytes", side_effect=git),
        ):
            with self.store.acquire_lock():
                self.store.save_state(state)
                finish_cleanup(self.store, cfg, state, runner)
            self.assertEqual(self.store.load_state().paseo_workspace.archive_status, "uncertain")
            self.h.set_behavior({})
            result = retry_cleanup(self.directory, config, _build_runtime_adapters)
        self.assertEqual(writes, [])
        self.assertFalse(result["ok"])
        self.assertEqual(result["archive_status"], "archived")
        self.assertIn("retry-cleanup", result["recovery"])
        self.assertEqual(self.store.load_state().state, State.MERGED)
