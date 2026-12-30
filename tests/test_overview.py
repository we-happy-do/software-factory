import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from factory import cli
from factory.models import (
    DesignRef,
    IntakeSource,
    IntakeSpec,
    PaseoWorkspace,
    PendingDispatch,
    RunState,
    TargetRepoRef,
)
from factory.queue_models import QueueRegistryEntry
from factory.queue_store import QueueStore
from factory.states import State
from factory.store import RunStore


class OverviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.cfg = self.base / "repos.json"
        self.cfg.write_text(json.dumps({"repos": {
            key: {"root": str(self.base / name)} for key, name in
            (("one", "one"), ("two", "two"), ("alias", "one"))}}))
        self.create("one", "a", State.QUEUED, queue_block_reason="other-secret")
        self.create("two", "a", State.IMPLEMENTING)
        self.create("two", "b", State.ESCALATED, last_error_summary="other-secret")
        self.create("one", "other-secret", State.PLANNING, origin="other")
        self.create("two", "no-origin", State.PLANNING, origin=None)
        self.queue = QueueStore(self.base / "queue")
        foreign = self.create("outside", "foreign", State.PLANNING)
        self.queue.save_registry([QueueRegistryEntry("foreign", "one", str(foreign))])

    def create(self, project, rid, state, origin="mine", **kw):
        root = self.base / project
        store = RunStore(root / ".factory/runs" / rid)
        store.ensure_layout()
        store.save_intake(IntakeSpec(rid, "", IntakeSource(), TargetRepoRef(project, str(root)),
                                     "相同标题", "", DesignRef("design.md")))
        st = RunState(rid, project, state, origin_agent_id=origin, caller_agent_id="mine", **kw)
        st.budgets.dev_fix_rounds = 99
        store.save_state(st)
        return store.run_dir

    def overview(self, *options, origin=" mine ", success=True):
        stream = io.StringIO()
        with redirect_stdout(stream), patch.dict(os.environ, PASEO_AGENT_ID=origin,
                                                 FACTORY_QUEUE_DIR=str(self.queue.queue_dir)):
            rc = cli.main(["overview", "--config", str(self.cfg), *options])
        self.assertEqual(rc == 0, success, stream.getvalue())
        self.assertLessEqual(len(stream.getvalue().splitlines()), 30)
        return json.loads(stream.getvalue())

    def test_live_queue_lease_replaces_stale_blocker(self):
        path = self.create("one", "q", State.QUEUED, queue_block_reason="REPO_BUSY")
        for pid, directory, leased in ((0, path, False), (os.getpid(), path.parent, False),
                                       (os.getpid(), path, True)):
            self.queue.save_registry([QueueRegistryEntry("q", "one", str(directory),
                                                         dispatched_pid=pid, dispatched_at="recent")])
            row = next(r for r in self.overview()["runs"] if r["run_id"] == "q")
            self.assertEqual(row["execution"]["action"], "已取得调度租约，等待启动" if leased else "等待同仓任务")
            self.assertEqual(row["pending"], not leased)
            self.assertEqual(row["execution"]["confidence"], "confirmed" if leased else "last_seen")

    def test_live_wait_with_lease(self):
        from factory.concurrency_models import PhaseWaitState
        from factory.execution_probe import ExecutionProbe

        wait = PhaseWaitState("WAITING_GROUP_LOCK")
        path = self.create("one", "q", State.QUEUED, phase_wait=wait)
        self.queue.save_registry([QueueRegistryEntry("q", "one", str(path),
                                                     dispatched_pid=os.getpid(), dispatched_at="recent")])
        store = RunStore(path)
        with store.acquire_lock():
            ExecutionProbe(store).record(store.load_state(), wait.kind)
            row = next(r for r in self.overview()["runs"] if r["run_id"] == "q")
            self.assertEqual(row["execution"]["actor"], "resource")
        row = next(r for r in self.overview()["runs"] if r["run_id"] == "q")
        self.assertIn("租约", row["execution"]["action"])

    def test_parent_components(self):
        data = json.loads(self.cfg.read_text())
        data["repos"]["one"]["root"] = str(self.base / "two/../one")
        self.cfg.write_text(json.dumps(data))
        self.cfg = self.base / "one/../repos.json"
        row = next(r for r in self.overview("--repo", "one")["runs"] if r["run_id"] == "a")
        self.assertEqual(row["run_dir"], str(self.base / "one/.factory/runs/a"))
        (self.base / "link").symlink_to(self.base / "one")
        self.cfg = self.base / "link/../repos.json"
        self.assertEqual(self.overview(success=False)["error_code"], "CONFIG_UNAVAILABLE")

    def test_pending_after_workspace_cleanup(self):
        from factory.archive_models import StageArchive

        for rid, decision, status in (("lost", "eligible", "uncertain"), ("held", "held", "pending"),
                                      ("done", "eligible", "confirmed")):
            row = StageArchive("id", State.PLANNING, None, 1, "ws", "t", "p", "h", "passed",
                               "planning", decision=decision, paseo=status)
            self.create("one", rid, State.MERGED, stage_archives=[row], paseo_workspace=PaseoWorkspace(
                rid, "target", str(self.base / "one"), "path", "title", archive_status="done"))
        self.assertEqual({r["run_id"] for r in self.overview("--pending")["runs"]}, {"a", "b", "lost"})

    def test_origin_only_no_fallback(self):
        no_origin = self.overview(origin=" ", success=False)
        self.assertEqual(no_origin["error_code"], "SCOPE_REQUIRED")
        mine = self.overview("--budgets")
        self.assertNotIn("other-secret", json.dumps(mine))
        rows = mine["runs"]
        self.assertEqual({r["run_id"] for r in rows}, {"a", "b"})
        self.assertEqual(len({r["run_dir"] for r in rows}), 3)
        self.assertEqual(len({r["title"] for r in rows}), 3)
        self.assertEqual(len(rows[0]["budgets"]), 5)
        self.assertEqual(rows[0]["budgets"][0]["remaining"], 0)
        self.assertTrue(all(not r["navigation"]["links"] for r in rows))

    def test_explicit_and_history(self):
        self.create("one", "cold", State.DESIGN_FROZEN)
        self.create("one", "warm", State.DESIGN_FROZEN, queued_at="yesterday")
        self.create("one", "done", State.MERGED)
        self.create("one", "cleanup", State.ABORTED, paseo_workspace=PaseoWorkspace(
            "cleanup", "target", str(self.base / "one"), "path", "title", archive_status="failed"))
        self.assertEqual(self.overview("--all", origin="")["count"], 6)
        for selector in ("alias", str(self.base / "one")):
            self.assertEqual(self.overview("--repo", selector, "--history", origin="")["count"], 6)
        self.assertEqual({r["run_id"] for r in self.overview("--pending")["runs"]}, {"a", "b", "cleanup"})
        self.overview("--repo", str(self.base / "one/.factory"), success=False)
        self.overview("--repo", str(self.base / "outside"), success=False)

    def test_no_mutation_or_scope_escape(self):
        root = self.base / "one/.factory"
        (root / "repo.json").write_text(json.dumps({"root": str(self.base / "outside")}))
        (root / "runs/link").symlink_to(self.base / "outside/.factory/runs/foreign")
        bad = self.create("one", "broken", State.PLANNING)
        (bad / "state.json").write_text("other-secret")
        bad = self.create("one", "mismatch", State.PLANNING)
        bad.rename(bad.with_name("wrong"))
        bad = self.create("one", "fifo", State.PLANNING)
        (bad / "state.json").unlink()
        os.mkfifo(bad / "state.json")

        def snapshot():
            return {p: p.read_bytes() if p.is_file() else None for p in self.base.rglob("*")}

        before = snapshot()
        with patch("subprocess.Popen") as popen:
            mine = self.overview("--budgets")
        self.assertEqual(before, snapshot())
        popen.assert_not_called()
        self.assertTrue(mine["partial"])
        self.assertEqual(mine["count"], 3)
        self.assertNotIn("other-secret", json.dumps(mine))
        self.assertNotIn("outside", json.dumps(mine))
        self.assertIn("fallback", {r["limits_source"] for r in mine["runs"]})

    def test_optional_evidence_is_untrusted_and_lease_matches_full_path(self):
        warm = self.create("one", "lease", State.DESIGN_FROZEN)
        self.create("two", "lease", State.DESIGN_FROZEN)
        self.queue.save_registry([QueueRegistryEntry("lease", "one", str(warm),
                                                     dispatched_pid=12, dispatched_at="recent")])
        from factory.execution_probe import read_observation

        target = self.base / "outside/marker.json"
        target.write_text('{"external":true}')
        (self.base / "two/.factory/runs/a/execution.json").symlink_to(target)
        with patch("factory.overview.read_observation", wraps=read_observation) as read:
            rows = self.overview()["runs"]
        self.assertEqual([call.kwargs["data"] for call in read.call_args_list
                          if call.args[1].repo_name == "two" and call.args[1].run_id == "a"], [None])
        self.assertEqual([r["project"] for r in rows if r["run_id"] == "lease"], ["one"])
        self.assertEqual([r["execution"]["actor"] for r in rows
                          if r["project"] == "two" and r["run_id"] == "a"], ["unknown"])

    def test_wrong_root_and_file_links_are_isolated(self):
        bad = self.create("one", "bad-root", State.PLANNING)
        intake = json.loads((bad / "intake.json").read_text())
        intake["target_repo"]["root"] = str(self.base / "outside")
        (bad / "intake.json").write_text(json.dumps(intake))
        bad = self.create("one", "linked", State.PLANNING)
        (bad / "state.json").rename(self.base / "outside/state.json")
        (bad / "state.json").symlink_to(self.base / "outside/state.json")
        mine = self.overview()
        self.assertEqual(mine["warnings"]["INVALID_RUN"], 2)
        self.assertEqual(mine["count"], 3)
        self.assertNotIn("bad-root", json.dumps(mine))

    def test_repository_override_limits_and_no_example_root_fallback(self):
        (self.base / "two/.factory/repo.json").write_text(json.dumps({"budgets": {"max_review_rounds": 8}}))
        rows = self.overview("--repo", "two", "--budgets")["runs"]
        self.assertTrue(all(r["budgets"][1]["remaining"] == 8 for r in rows))
        self.cfg.write_text('{"repos":{}}')
        self.assertEqual(self.overview("--all")["count"], 0)
        self.overview("--repo", str(self.base / "two"), success=False)

    def test_pending_includes_unresolved_unbound_terminal_runs(self):
        self.create("one", "missing", State.ABORTED, created_worktree_by_factory=True)
        self.create("one", "unresolved", State.ABORTED, pending_dispatch=PendingDispatch(
            "token", State.PLANNING, None, 1, "codex", "result"))
        owned = self.base / "one/.worktrees"
        (owned / "factory-retained").mkdir(parents=True)
        for rid in ("retained", "removed"):
            self.create("one", rid, State.ABORTED, created_worktree_by_factory=True,
                        worktree_path=str(owned / f"factory-{rid}"))
        rows = self.overview("--pending")["runs"]
        self.assertEqual({r["run_id"] for r in rows if r["state"] == "ABORTED"},
                         {"missing", "unresolved", "retained"})

    def test_alias_is_only_a_filter_not_a_budget_override(self):
        data = json.loads(self.cfg.read_text())
        data["repos"]["one"]["budgets"] = {"max_review_rounds": 6}
        data["repos"]["alias"]["budgets"] = {"max_review_rounds": 20}
        self.cfg.write_text(json.dumps(data))
        for selector in ([], ["--repo", "alias"], ["--repo", str(self.base / "one")], ["--all"]):
            rows = self.overview("--budgets", *selector)["runs"]
            row = next(r for r in rows if r["project"] == "one")
            self.assertEqual(row["budgets"][1]["limit"], 6, selector)

    def test_queue_parent_symlink_cannot_supply_dispatch_evidence(self):
        cold = self.create("one", "cold", State.DESIGN_FROZEN)
        self.queue.save_registry([QueueRegistryEntry("cold", "one", str(cold),
                                                     dispatched_pid=12, dispatched_at="recent")])
        link = self.base / ".factory-queue"
        link.symlink_to(self.queue.queue_dir)
        for env in ("", str(link)):
            with self.subTest(env=env):
                stream = io.StringIO()
                with redirect_stdout(stream), patch.dict(os.environ, FACTORY_QUEUE_DIR=env):
                    rc = cli.main(["overview", "--all", "--config", str(self.cfg)])
                self.assertEqual(rc, 0)
                result = json.loads(stream.getvalue())
                self.assertNotIn("cold", {r["run_id"] for r in result["runs"]})
                self.assertEqual(result["warnings"]["QUEUE_UNAVAILABLE"], 1)
