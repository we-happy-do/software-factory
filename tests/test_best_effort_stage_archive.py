"""TDD tests for best-effort stage archive and simplified worktree cleanup."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from factory import git_ops
from factory.engine_dispatch import StageDispatcher
from factory.execution_probe import ExecutionProbe
from factory.models import (
    AgentStatus,
    DesignRef,
    IntakeSource,
    IntakeSpec,
    RepoConfig,
    RunState,
    StageResult,
    TargetRepoRef,
)
from factory.runner.base import RunnerError
from factory.states import State
from factory.store import RunStore


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(base: Path) -> Path:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


class _DummyRunner:
    def __init__(self, agent_id: str, result_payload: dict, *, archive_exc: Exception | None = None) -> None:
        self.agent_id = agent_id
        self.result_payload = result_payload
        self.archive_exc = archive_exc
        self.archived: list[str] = []

    def launch(self, spec) -> str:
        # Extract result_path from prompt or write directly via hook
        return self.agent_id

    def wait(self, agent_id: str, timeout_sec: int) -> AgentStatus:
        return AgentStatus(agent_id=agent_id, status="completed", exit_code=0)

    def inspect(self, agent_id: str) -> AgentStatus:
        return AgentStatus(agent_id=agent_id, status="completed", exit_code=0)

    def logs(self, agent_id: str, tail: int = 40) -> str:
        return "log"

    def stop(self, agent_id: str) -> None:
        pass

    def archive(self, agent_id: str) -> None:
        self.archived.append(agent_id)
        if self.archive_exc is not None:
            raise self.archive_exc


class _MiniDispatcher(StageDispatcher):
    def __init__(self, store: RunStore, repo_cfg: RepoConfig, runner) -> None:
        self.store = store
        self.repo_cfg = repo_cfg
        self.runner = runner
        self.probe = ExecutionProbe(store)


class BestEffortStageArchiveTests(unittest.TestCase):
    def _dispatch_once(
        self,
        *,
        archive_enabled: bool,
        agent_id: str = "agent-stage-1",
        origin_id: str | None = "origin-1",
        caller_id: str | None = "caller-1",
        protected_ids: list[str] | None = None,
        payload: dict | None = None,
        archive_exc: Exception | None = None,
    ):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / ".factory" / "runs" / "20261230-000000-run-1"
            store = RunStore(run_dir)
            store.ensure_layout()
            cfg = RepoConfig(name="demo", root=str(root))
            cfg.runner.archive_agent_on_done = archive_enabled
            intake = IntakeSpec(
                run_id="20261230-000000-run-1",
                created_at="2026-12-30T00:00:00Z",
                source=IntakeSource(type="manual"),
                title="Demo",
                summary="Demo summary",
                target_repo=TargetRepoRef(name="demo", root=str(root)),
                design=DesignRef(spec_path=str(run_dir / "design.md"), frozen=True),
            )
            state = RunState(
                run_id=intake.run_id,
                repo_name="demo",
                state=State.IMPLEMENTING,
                worktree_path=str(root),
                branch="factory/demo",
                origin_agent_id=origin_id,
                caller_agent_id=caller_id,
                protected_agent_ids=list(protected_ids or []),
                archive_agent_on_done=archive_enabled,
            )
            store.save_state(state)
            res_payload = payload or {"status": "completed", "summary": "ok"}

            runner = _DummyRunner(agent_id, res_payload, archive_exc=archive_exc)
            result_path = store.results_dir / "implementing-r1.json"

            orig_launch = runner.launch

            def _launch_and_write(spec):
                result_path.write_text(json.dumps(res_payload), encoding="utf-8")
                return orig_launch(spec)

            runner.launch = _launch_and_write
            dispatcher = _MiniDispatcher(store, cfg, runner)
            out = dispatcher._dispatch_stage_agent(
                intake,
                state,
                State.IMPLEMENTING,
                None,
                1,
                validator=lambda raw, _: StageResult.from_dict(raw),
            )
            log_file = store.logs_dir / "stage-archive.log"
            log_text = log_file.read_text(encoding="utf-8") if log_file.is_file() else ""
            return out, runner.archived, log_text

    def test_best_effort_archives_completed_stage_immediately(self) -> None:
        out, archived, _ = self._dispatch_once(archive_enabled=True)
        self.assertIsInstance(out, tuple)
        self.assertEqual(archived, ["agent-stage-1"])

    def test_archive_failure_logs_and_does_not_block_stage(self) -> None:
        out, archived, log_text = self._dispatch_once(
            archive_enabled=True,
            archive_exc=RunnerError("daemon busy", code="ARCHIVE_FAILED"),
        )
        self.assertIsInstance(out, tuple)
        self.assertEqual(archived, ["agent-stage-1"])
        self.assertIn("agent-stage-1", log_text)

    def test_protected_origin_caller_and_history_agents_are_never_archived(self) -> None:
        for protected_agent in ("origin-1", "caller-1", "former-caller"):
            with self.subTest(protected_agent=protected_agent):
                out, archived, _ = self._dispatch_once(
                    archive_enabled=True,
                    agent_id=protected_agent,
                    protected_ids=["former-caller"],
                )
                self.assertIsInstance(out, tuple)
                self.assertEqual(archived, [])

    def test_needs_human_stage_is_not_archived(self) -> None:
        out, archived, _ = self._dispatch_once(
            archive_enabled=True,
            payload={"status": "needs_human", "needs_human_reason": "need review", "summary": "wait"},
        )
        self.assertIsInstance(out, tuple)
        self.assertEqual(archived, [])

    def test_legacy_state_json_with_stage_archives_and_receipt_deserializes(self) -> None:
        raw = RunState(run_id="r1", repo_name="demo").to_dict()
        raw["stage_archives"] = [{"agent_id": "a1", "paseo": "pending"}]
        raw["worktree_receipt_required"] = True
        loaded = RunState.from_dict(raw)
        self.assertEqual(loaded.run_id, "r1")
        self.assertFalse(hasattr(loaded, "stage_archives"))
        self.assertFalse(hasattr(loaded, "worktree_receipt_required"))


class SimplifiedWorktreeCleanupTests(unittest.TestCase):
    def test_prepare_creates_no_owner_receipt_and_cleanup_removes_dirty_factory_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            ws = git_ops.prepare_worktree(repo, "run-1", "run-1", "main")
            self.assertTrue(ws.created_by_factory)
            self.assertTrue(ws.worktree_path.is_dir())
            # No anti-tamper worktree-owner.json receipt created
            self.assertFalse((repo / ".factory" / "runs" / "run-1" / "worktree-owner.json").exists())
            # Even with untracked files and assume-unchanged flags, factory worktree cleans up directly
            (ws.worktree_path / "draft.txt").write_text("temp", encoding="utf-8")
            _git(ws.worktree_path, "update-index", "--assume-unchanged", "--", "README.md")
            (ws.worktree_path / "README.md").write_text("changed\n", encoding="utf-8")
            git_ops.cleanup_worktree(repo, ws.worktree_path, created_by_factory=True)
            self.assertFalse(ws.worktree_path.exists())

    def test_external_worktree_is_never_removed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = _init_repo(base)
            ext = base / "external-wt"
            _git(repo, "worktree", "add", "-b", "feat/ext", str(ext), "main")
            ws = git_ops.prepare_worktree(repo, "run-2", "run-2", "main", existing_worktree=ext)
            self.assertFalse(ws.created_by_factory)
            git_ops.cleanup_worktree(repo, ws.worktree_path, created_by_factory=False)
            self.assertTrue(ext.is_dir())


if __name__ == "__main__":
    unittest.main()
