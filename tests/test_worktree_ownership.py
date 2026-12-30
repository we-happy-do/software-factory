"""Real Git replacements and isolated fake provider processes."""

import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from factory import engine_cleanup, git_ops
from factory.engine_helpers import slugify_run_id
from factory.states import State
from tests import test_paseo_cleanup as fixture
from tests.test_origin_agent_binding_e2e import _run_git


class WorktreeOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.t = fixture.CleanupTests()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()
        self.repo = self.t.repo
        self.wt = self.repo / ".worktrees" / ("factory-" + self.t.rid)
        self.branch = "factory/" + slugify_run_id(self.t.rid)
        self.original = self.wt.with_name("original")

    def swap(self):
        before = _run_git(self.wt, "rev-parse", "--absolute-git-dir")
        _run_git(self.repo, "worktree", "move", str(self.wt), str(self.original))
        _run_git(self.original, "switch", "--detach")
        _run_git(self.repo, "worktree", "add", str(self.wt), self.branch)
        self.assertNotEqual(before, _run_git(self.wt, "rev-parse", "--absolute-git-dir"))
        self.assertEqual(git_ops.current_head_sha(self.original), git_ops.current_head_sha(self.wt))

    def test_existing_checkout_never_claimed(self):
        _run_git(self.repo, "worktree", "add", "-b", self.branch, str(self.wt), "HEAD")
        self.t.h.set_behavior({"needs_human_once": [self.t.rid + ":planning"]})
        self.t.cli("run")
        self.t.cli("abort")
        self.assertEqual(self.t.h.read_run_events(self.t.rid), [])
        self.assertTrue(self.wt.is_dir())

    def prepare(self, *commands):
        return git_ops.prepare_worktree(
            self.repo, self.t.rid, self.branch, "main", workspace_setup=commands
        )

    def test_swap_while_waiting_for_setup_lock(self):
        marker = self.t.base / "setup-ran"

        @contextmanager
        def guard(wt):
            self.assertEqual(wt, self.wt)
            self.swap()
            yield ()

        with self.assertRaises(git_ops.GitError):
            git_ops.prepare_worktree(
                self.repo, self.t.rid, self.branch, "main",
                workspace_setup=[["touch", str(marker)]], setup_guard=guard,
            )
        self.assertFalse(marker.exists())

    def test_setup_retry_original_only(self):
        marker = self.t.base / "setup-ran"
        with self.assertRaisesRegex(git_ops.GitError, "setup command"):
            self.prepare(["false"])
        self.prepare(["touch", str(marker)])
        self.assertTrue(marker.exists())
        marker.unlink()
        self.swap()
        with self.assertRaises(git_ops.GitError):
            self.prepare(["touch", str(marker)])
        self.assertFalse(marker.exists())

    def test_git_reuses_admin_directory_name(self):
        self.prepare()
        admin = _run_git(self.wt, "rev-parse", "--absolute-git-dir")
        _run_git(self.repo, "worktree", "remove", str(self.wt))
        _run_git(self.repo, "worktree", "add", str(self.wt), self.branch)
        self.assertEqual(admin, _run_git(self.wt, "rev-parse", "--absolute-git-dir"))
        with self.assertRaises(git_ops.GitError):
            self.prepare()

    def test_resume_reverify_refuses_replacement(self):
        self.t.pause()
        self.swap()
        rc, _ = self.t.h.invoke_cli(["resume", *self.t.args, "--note", "ok", "--reverify"])
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.t.store.load_state().state, State.WAITING_HUMAN)

    def test_swapped_after_resume_before_worker(self):
        self.t.pause()
        self.t.cli("resume", "--note", "ok")
        self.swap()
        before = self.t.h.read_run_events(self.t.rid)
        self.t.h.set_behavior({"needs_human_once": [self.t.rid + ":implementing"]})
        self.t.cli("run")
        self.assertEqual(self.t.h.read_run_events(self.t.rid), before)
        self.assertEqual(self.t.store.load_state().state, State.ESCALATED)

    def check_blocked(self):
        binding = self.t.store.load_state().paseo_workspace
        self.assertFalse((self.t.h.state_dir / (binding.workspace_id + ".archived")).exists())
        self.assertTrue(self.wt.is_dir() and self.original.is_dir())
        self.assertTrue(binding.recovery)

    def test_abort_blocks_archive_and_baseline(self):
        self.t.pause()
        self.swap()
        self.t.cli("abort")
        self.check_blocked()
        self.assertIsNone(self.t.store.load_state().paseo_workspace.cleanup_head)

    def test_retry_blocks_archive(self):
        self.t.pause()
        self.t.h.set_behavior({"fail_archive": True})
        self.t.cli("abort")
        self.assertEqual(self.t.store.load_state().paseo_workspace.archive_status, "uncertain")
        self.t.h.set_behavior({})
        self.swap()
        self.t.cli("retry-cleanup")
        self.check_blocked()

    def test_abort_before_binding_keeps_ignored_draft_with_valid_receipt(self):
        self.prepare()
        state = self.t.store.load_state()
        state.state = State.PLANNING
        state.worktree_path = str(self.wt)
        state.branch = self.branch
        state.created_worktree_by_factory = state.worktree_receipt_required = True
        self.t.store.save_state(state)
        draft = self.wt / "draft.local"
        with (self.repo / ".git/info/exclude").open("a") as exclude:
            exclude.write("\ndraft.local\n")
        draft.write_text("unfinished")
        self.assertEqual(_run_git(self.wt, "status", "--porcelain"), "")
        self.assertEqual(self.t.cli("abort")["state"], "ABORTED")
        self.assertTrue(draft.exists())
        self.assertEqual(draft.read_text(), "unfinished")

    def test_git_lock_rechecks_unbound_tree(self):
        state = self.t.pause()
        state.paseo_workspace = None
        cfg = engine_cleanup.load_run_repo_config(self.t.store.load_intake(), Path(self.t.args[-1]))
        lock = git_ops.repo_git_admin_lock

        @contextmanager
        def swap_on_lock(root):
            with lock(root):
                self.swap()
                yield

        with (
            patch.object(git_ops, "repo_git_admin_lock", swap_on_lock),
            self.assertRaises(git_ops.GitError),
        ):
            engine_cleanup._git_cleanup(state, cfg)
        self.assertTrue(self.wt.is_dir() and self.original.is_dir())

    def test_swap_during_retry_inventory(self):
        from factory.engine import FactoryEngine
        from factory.models import AgentLaunchSpec
        from factory.runner.base import RunnerError
        from factory.runner.paseo import PaseoRunner
        from factory.runner.paseo_payloads import Project, Workspace

        state = self.t.pause()
        cfg = engine_cleanup.load_run_repo_config(self.t.store.load_intake(), Path(self.t.args[-1]))
        runner = PaseoRunner(binary=str(self.t.h.bin_dir / "paseo"))
        engine = FactoryEngine(self.t.store, cfg, runner, None)
        binding = state.paseo_workspace
        binding.target_key = runner.target_key()
        project = Project(binding.project_id, binding.root, "target")
        ws = Workspace(binding.workspace_id, project.id, binding.path, binding.title, False)
        spec = AgentLaunchSpec(binding.path, "prompt", "title", "provider", workspace_id=ws.id)

        def inventory():
            self.swap()
            return []

        def launch(spec, *, before_attempt):
            self.assertIsNone(before_attempt())
            before_attempt()
            self.fail("Retry permitted after checkout replacement")

        with (
            patch.object(runner, "list_projects", return_value=[project]),
            patch.object(runner, "list_workspaces", return_value=[ws]),
            patch.object(runner, "list_agents", side_effect=inventory),
            patch.object(runner, "launch", launch),
            self.assertRaises(RunnerError) as error,
        ):
            engine._start(state, State.PLANNING, None, 2, spec, self.t.base / "result")
        self.assertEqual(error.exception.code, "PASEO_BINDING_INVALID")
        self.assertTrue(self.original.is_dir())

    def test_unbound_resume_missing_creation_receipt(self):
        state = self.t.pause()
        state.paseo_workspace = None
        self.t.store.save_state(state)
        receipt = self.t.directory / "worktree-owner.json"
        receipt.unlink()
        rc, _ = self.t.h.invoke_cli(["resume", *self.t.args, "--note", "ok", "--reverify"])
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.t.store.load_state().state, State.WAITING_HUMAN)
        self.t.cli("abort")
        self.assertFalse(receipt.exists())
        self.assertTrue(self.wt.is_dir())

    def stub_cli(self, cmd):
        rc, result = self.t.h.invoke_cli(
            [cmd, *self.t.args], extra_env={"FACTORY_TEST_STUB_MODE": "1"}
        )
        self.assertEqual(rc, 0, result)
        return result

    def legacy_pause(self, wt):
        from factory.machine import escalate

        self.t.h.write_config({"target": {"root": str(self.repo), "runner": {"type": "offline"}}})
        _run_git(self.repo, "worktree", "add", "-b", self.branch, str(wt), "HEAD")
        state = self.t.store.load_state()
        state.state = State.PLANNING
        state.created_worktree_by_factory = True
        state.worktree_path = str(wt)
        state.branch = self.branch
        self.t.store.save_state(escalate(state, "WORKER_DEAD", "legacy worker stopped", []))

    def test_legacy_non_paseo_resume_keeps_unproven_tree(self):
        self.legacy_pause(self.wt)
        self.assertEqual(self.stub_cli("resume")["state"], "PLANNING")
        # The offline runner exits without producing the expected stage output.
        self.assertEqual(self.stub_cli("run")["escalation_code"], "INVALID_STAGE_OUTPUT")
        self.assertTrue(list(self.t.store.prompts_dir.glob("planning-*-brief.md")))
        self.stub_cli("abort")
        self.assertTrue(self.wt.is_dir())
        self.assertFalse((self.t.directory / "worktree-owner.json").exists())

    def test_nonstandard_unproven_tree_is_not_removed(self):
        self.legacy_pause(self.original)
        self.stub_cli("abort")
        self.assertTrue(self.original.is_dir())

    def test_new_non_paseo_resume_requires_original_receipt(self):
        self.t.h.write_config({"target": {"root": str(self.repo), "runner": {"type": "offline"}}})
        self.assertEqual(self.stub_cli("run")["escalation_code"], "INVALID_STAGE_OUTPUT")
        (self.t.directory / "worktree-owner.json").unlink()
        rc, result = self.t.h.invoke_cli(
            ["resume", *self.t.args], extra_env={"FACTORY_TEST_STUB_MODE": "1"}
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(result["error_code"], "WORKTREE_IDENTITY_INVALID")
        self.assertEqual(self.t.store.load_state().state, State.ESCALATED)
