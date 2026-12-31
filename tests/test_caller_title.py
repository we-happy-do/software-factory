"""Unit and integration tests for Paseo workspace title status-prefix sync."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.caller_title import (
    ACTIVE_PREFIX,
    ESCALATED_PREFIX,
    MERGED_PREFIX,
    WAITING_HUMAN_PREFIX,
    compose_caller_title,
    resolve_first_tab_agent_id,
    select_status_prefix,
    strip_managed_prefix,
    sync_caller_title,
    sync_caller_title_transition,
)
from factory.models import (
    DesignRef,
    IntakeSource,
    IntakeSpec,
    RepoConfig,
    RunState,
    TargetRepoRef,
)
from factory.repo_registry import ConfigError, load_repo_config
from factory.runner.base import RunnerError
from factory.runner.paseo_payloads import Agent, Workspace
from factory.states import State
from factory.store import RunStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "repos.example.json"


def _make_agent(
    agent_id: str,
    workspace_id: str | None,
    *,
    created_at: str | None = "2026-12-31T08:00:00Z",
    archived_at: str | None = None,
    background: bool = False,
) -> Agent:
    return Agent(
        id=agent_id,
        workspace_id=workspace_id,
        cwd="/tmp/repo",
        status="idle",
        labels={},
        archived_at=archived_at,
        background=background,
        created_at=created_at,
    )


def _make_workspace(
    workspace_id: str,
    title: str,
    *,
    background: bool = False,
) -> Workspace:
    return Workspace(
        id=workspace_id,
        project_id="proj-1",
        path="/tmp/repo",
        title=title,
        background=background,
    )


class _FakeWorkspaceRunner:
    def __init__(
        self,
        workspaces: dict[str, str] | list[Workspace],
        agents: list[Agent] | None = None,
        *,
        list_agents_error: Exception | None = None,
        list_workspaces_error: Exception | None = None,
        rename_error: Exception | None = None,
        list_workspaces_delay: float = 0.0,
    ) -> None:
        if isinstance(workspaces, dict):
            self._workspaces: dict[str, Workspace] = {
                wid: _make_workspace(wid, title) for wid, title in workspaces.items()
            }
        else:
            self._workspaces = {ws.id: ws for ws in workspaces}
        self._agents: list[Agent] = list(agents) if agents is not None else []
        self.list_agents_error = list_agents_error
        self.list_workspaces_error = list_workspaces_error
        self.rename_error = rename_error
        self.list_workspaces_delay = list_workspaces_delay
        self.list_agents_calls = 0
        self.list_workspaces_calls = 0
        self.rename_calls: list[tuple[str, str]] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._guard = threading.Lock()

    @property
    def titles(self) -> dict[str, str]:
        return {wid: ws.title for wid, ws in self._workspaces.items()}

    def set_title(self, workspace_id: str, title: str) -> None:
        ws = self._workspaces[workspace_id]
        self._workspaces[workspace_id] = Workspace(
            id=ws.id,
            project_id=ws.project_id,
            path=ws.path,
            title=title,
            background=ws.background,
            project_name=ws.project_name,
            isolation=ws.isolation,
            status=ws.status,
            server_id=ws.server_id,
        )

    def list_agents(self) -> list[Agent]:
        with self._guard:
            self.list_agents_calls += 1
        if self.list_agents_error is not None:
            raise self.list_agents_error
        return list(self._agents)

    def list_workspaces(self) -> list[Workspace]:
        with self._guard:
            self.list_workspaces_calls += 1
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.list_workspaces_delay:
                time.sleep(self.list_workspaces_delay)
            if self.list_workspaces_error is not None:
                raise self.list_workspaces_error
            return list(self._workspaces.values())
        finally:
            with self._guard:
                self.in_flight -= 1

    def rename_workspace(self, workspace_id: str, title: str) -> None:
        if self.rename_error is not None:
            raise self.rename_error
        self.set_title(workspace_id, title)
        self.rename_calls.append((workspace_id, title))


class _LegacyRunnerNoWorkspaceRename:
    def list_agents(self) -> list[Agent]:
        return []

    def list_workspaces(self) -> list[Workspace]:
        return []


def _write_managed_run(
    repo_root: Path,
    repo_name: str,
    run_id: str,
    state: State,
    *,
    caller_agent_id: str | None,
    created_at: str = "2026-12-31T10:00:00Z",
    updated_at: str = "2026-12-31T10:00:00Z",
) -> tuple[RunStore, RunState]:
    run_dir = repo_root / ".factory" / "runs" / run_id
    store = RunStore(run_dir)
    store.ensure_layout()
    intake = IntakeSpec(
        run_id=run_id,
        created_at=created_at,
        source=IntakeSource(type="conversation", ref="conv-1", author="dev"),
        target_repo=TargetRepoRef(name=repo_name, root=str(repo_root), base_branch="main"),
        title=f"Task {run_id}",
        summary="summary",
        design=DesignRef(spec_path=str(run_dir / "design.md"), frozen=True),
    )
    run_state = RunState(
        run_id=run_id,
        repo_name=repo_name,
        state=state,
        created_at=created_at,
        updated_at=updated_at,
        base_branch="main",
        caller_agent_id=caller_agent_id,
    )
    store.save_intake(intake)
    store.save_state(run_state)
    return store, run_state


def _make_run_state(
    run_id: str,
    state: State,
    *,
    created_at: str = "2026-12-31T10:00:00Z",
    updated_at: str = "2026-12-31T10:00:00Z",
) -> RunState:
    return RunState(
        run_id=run_id,
        repo_name="demo",
        state=state,
        created_at=created_at,
        updated_at=updated_at,
    )


class TestSyncCallerTitleConfig(unittest.TestCase):
    def test_repo_config_sync_caller_title_defaults_true(self) -> None:
        cfg = RepoConfig(name="demo", root="/tmp/demo")
        self.assertTrue(cfg.sync_caller_title)

    def test_example_config_declares_sync_caller_title_true(self) -> None:
        raw = json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertIs(raw["defaults"]["notifications"].get("sync_caller_title"), True)

    def test_load_repo_config_merges_and_validates_sync_caller_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_root = tmp_path / "demo"
            repo_root.mkdir()
            user_cfg = tmp_path / "repos.json"
            user_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"notifications": {"sync_caller_title": False}},
                        "repos": {"demo": {"root": str(repo_root)}},
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_repo_config("demo", user_config_path=user_cfg)
            self.assertFalse(cfg.sync_caller_title)

            repo_override = repo_root / ".factory" / "repo.json"
            repo_override.parent.mkdir(parents=True, exist_ok=True)
            repo_override.write_text(
                json.dumps({"notifications": {"sync_caller_title": True}}),
                encoding="utf-8",
            )
            cfg_override = load_repo_config("demo", user_config_path=user_cfg)
            self.assertTrue(cfg_override.sync_caller_title)

            repo_override.write_text(
                json.dumps({"notifications": {"sync_caller_title": "yes"}}),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_repo_config("demo", user_config_path=user_cfg)


class TestCallerTitlePureHelpers(unittest.TestCase):
    def test_strip_managed_prefix_is_idempotent_and_preserves_other_icons(self) -> None:
        self.assertEqual(strip_managed_prefix("Build feature"), "Build feature")
        self.assertEqual(strip_managed_prefix("🔄 Build feature"), "Build feature")
        self.assertEqual(strip_managed_prefix("✅ Build feature"), "Build feature")
        self.assertEqual(strip_managed_prefix("🚨 ⏸️ 🔄 ✅ Build feature"), "Build feature")
        self.assertEqual(strip_managed_prefix("🚀 Launch rocket"), "🚀 Launch rocket")
        self.assertEqual(strip_managed_prefix("✅ 🚀 Launch rocket"), "🚀 Launch rocket")
        self.assertEqual(strip_managed_prefix("🔄 "), "")

    def test_resolve_first_tab_agent_id_prefers_earliest_non_archived_and_tiebreaks_by_id(self) -> None:
        agents = [
            _make_agent("agt-other", "ws-2", created_at="2026-12-31T01:00:00Z"),
            _make_agent("agt-arch", "ws-1", created_at="2026-12-31T02:00:00Z", archived_at="2026-12-31T03:00:00Z"),
            _make_agent("agt-b", "ws-1", created_at="2026-12-31T05:00:00Z"),
            _make_agent("agt-a", "ws-1", created_at="2026-12-31T04:00:00Z"),
        ]
        self.assertEqual(resolve_first_tab_agent_id(agents, "ws-1"), "agt-a")

        # Fallback to archived agents when no non-archived agent exists
        archived_only = [
            _make_agent("agt-arch-2", "ws-1", created_at="2026-12-31T05:00:00Z", archived_at="2026-12-31T06:00:00Z"),
            _make_agent("agt-arch-1", "ws-1", created_at="2026-12-31T04:00:00Z", archived_at="2026-12-31T06:00:00Z"),
        ]
        self.assertEqual(resolve_first_tab_agent_id(archived_only, "ws-1"), "agt-arch-1")

        # Deterministic tie-break by id when timestamps match or are missing
        tied = [
            _make_agent("agt-z", "ws-1", created_at="2026-12-31T04:00:00Z"),
            _make_agent("agt-m", "ws-1", created_at="2026-12-31T04:00:00Z"),
            _make_agent("agt-none", "ws-1", created_at=None),
        ]
        self.assertEqual(resolve_first_tab_agent_id(tied, "ws-1"), "agt-m")

        all_missing_ts = [
            _make_agent("agt-2", "ws-1", created_at=None),
            _make_agent("agt-1", "ws-1", created_at=None),
        ]
        self.assertEqual(resolve_first_tab_agent_id(all_missing_ts, "ws-1"), "agt-1")
        self.assertIsNone(resolve_first_tab_agent_id(agents, "ws-missing"))

    def test_select_status_prefix_active_vs_stale_and_same_batch_alerts(self) -> None:
        self.assertEqual(select_status_prefix([]), "")
        self.assertEqual(
            select_status_prefix(
                [
                    _make_run_state("r1", State.INTAKE),
                    _make_run_state("r2", State.DESIGNING),
                    _make_run_state("r3", State.DESIGN_FROZEN),
                ]
            ),
            "",
        )
        self.assertEqual(select_status_prefix([_make_run_state("r1", State.QUEUED)]), ACTIVE_PREFIX)

        # Stale historical ESCALATED (updated before earliest active created_at) does NOT override active
        stale_esc = _make_run_state(
            "r-old",
            State.ESCALATED,
            created_at="2026-12-31T09:00:00Z",
            updated_at="2026-12-31T09:30:00Z",
        )
        new_active = _make_run_state(
            "r-new",
            State.IMPLEMENTING,
            created_at="2026-12-31T10:00:00Z",
            updated_at="2026-12-31T10:05:00Z",
        )
        self.assertEqual(select_status_prefix([stale_esc, new_active]), ACTIVE_PREFIX)

        # Same-batch / recent WAITING_HUMAN (updated >= earliest active created_at) takes precedence over active
        recent_wait = _make_run_state(
            "r-wait",
            State.WAITING_HUMAN,
            created_at="2026-12-31T10:01:00Z",
            updated_at="2026-12-31T10:06:00Z",
        )
        self.assertEqual(select_status_prefix([new_active, recent_wait]), WAITING_HUMAN_PREFIX)

        # Same-batch / recent ESCALATED takes precedence over WAITING_HUMAN and active
        recent_esc = _make_run_state(
            "r-esc",
            State.ESCALATED,
            created_at="2026-12-31T10:02:00Z",
            updated_at="2026-12-31T10:07:00Z",
        )
        self.assertEqual(select_status_prefix([new_active, recent_wait, recent_esc]), ESCALATED_PREFIX)

    def test_select_status_prefix_no_active_uses_latest_updated_executed_run(self) -> None:
        old_esc = _make_run_state(
            "r-old-esc",
            State.ESCALATED,
            created_at="2026-12-31T09:00:00Z",
            updated_at="2026-12-31T09:30:00Z",
        )
        new_merged = _make_run_state(
            "r-merged",
            State.MERGED,
            created_at="2026-12-31T10:00:00Z",
            updated_at="2026-12-31T10:30:00Z",
        )
        # Newly merged run turns ✅ instead of staying stuck on historical ESCALATED
        self.assertEqual(select_status_prefix([old_esc, new_merged]), MERGED_PREFIX)

        # Latest run ESCALATED -> 🚨
        newer_esc = _make_run_state(
            "r-new-esc",
            State.ESCALATED,
            created_at="2026-12-31T11:00:00Z",
            updated_at="2026-12-31T11:10:00Z",
        )
        self.assertEqual(select_status_prefix([new_merged, newer_esc]), ESCALATED_PREFIX)

        # Latest run WAITING_HUMAN -> ⏸️
        newer_wait = _make_run_state(
            "r-new-wait",
            State.WAITING_HUMAN,
            created_at="2026-12-31T11:00:00Z",
            updated_at="2026-12-31T11:20:00Z",
        )
        self.assertEqual(select_status_prefix([new_merged, newer_wait]), WAITING_HUMAN_PREFIX)

        # Latest run ABORTED -> "" (strips prefix)
        newer_aborted = _make_run_state(
            "r-aborted",
            State.ABORTED,
            created_at="2026-12-31T11:00:00Z",
            updated_at="2026-12-31T11:30:00Z",
        )
        self.assertEqual(select_status_prefix([new_merged, newer_aborted]), "")

        # Tie-break equal timestamps cleanly with current_state
        tied_merged = _make_run_state("r-a", State.MERGED, updated_at="2026-12-31T12:00:00Z")
        tied_aborted = _make_run_state("r-b", State.ABORTED, updated_at="2026-12-31T12:00:00Z")
        self.assertEqual(
            select_status_prefix([tied_merged, tied_aborted], current_state=tied_merged),
            MERGED_PREFIX,
        )
        self.assertEqual(
            select_status_prefix([tied_merged, tied_aborted], current_state=tied_aborted),
            "",
        )

    def test_compose_caller_title_skips_empty_base(self) -> None:
        self.assertIsNone(compose_caller_title("🔄 ", ACTIVE_PREFIX))
        self.assertIsNone(compose_caller_title("✅ ", MERGED_PREFIX))
        self.assertIsNone(compose_caller_title("   ", ""))
        self.assertEqual(compose_caller_title("🔄 My Workspace", WAITING_HUMAN_PREFIX), "⏸️ My Workspace")
        self.assertEqual(compose_caller_title("🔄 My Workspace", MERGED_PREFIX), "✅ My Workspace")
        self.assertEqual(compose_caller_title("🚨 My Workspace", ""), "My Workspace")


class TestSyncCallerTitle(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.lock_dir = self.tmp_path / "locks"
        env_patch = patch.dict(os.environ, {"FACTORY_PASEO_LOCK_DIR": str(self.lock_dir)})
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self.repo_a = self.tmp_path / "repo-a"
        self.repo_b = self.tmp_path / "repo-b"
        self.repo_a.mkdir()
        self.repo_b.mkdir()
        self.config_path = self.tmp_path / "repos.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "repos": {
                        "repo-a": {"root": str(self.repo_a)},
                        "repo-b": {"root": str(self.repo_b)},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.cfg_a = RepoConfig(name="repo-a", root=str(self.repo_a))

    def test_cross_repo_workspace_sync_preserves_user_rename_and_transitions_to_merged_green(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a,
            "repo-a",
            "run-a",
            State.IMPLEMENTING,
            caller_agent_id="caller-1",
            created_at="2026-12-31T10:00:00Z",
            updated_at="2026-12-31T10:00:00Z",
        )
        store_b, st_b = _write_managed_run(
            self.repo_b,
            "repo-b",
            "run-b",
            State.QUEUED,
            caller_agent_id="caller-1",
            created_at="2026-12-31T10:01:00Z",
            updated_at="2026-12-31T10:01:00Z",
        )
        runner = _FakeWorkspaceRunner(
            {"ws-1": "Initial Workspace"},
            agents=[_make_agent("caller-1", "ws-1", created_at="2026-12-31T08:00:00Z")],
        )

        self.assertTrue(
            sync_caller_title(
                "caller-1",
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_a,
                store=store_a,
                config_path=self.config_path,
            )
        )
        self.assertEqual(runner.titles["ws-1"], "🔄 Initial Workspace")

        # User renames workspace manually; next sync preserves the renamed text
        runner.set_title("ws-1", "🔄 User Renamed Workspace")
        st_a.state = State.WAITING_HUMAN
        st_a.updated_at = "2026-12-31T10:05:00Z"
        store_a.save_state(st_a)
        self.assertTrue(
            sync_caller_title(
                "caller-1",
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_a,
                store=store_a,
                config_path=self.config_path,
            )
        )
        self.assertEqual(runner.titles["ws-1"], "⏸️ User Renamed Workspace")

        # No-op when desired title equals current title
        calls_before = len(runner.rename_calls)
        self.assertFalse(
            sync_caller_title(
                "caller-1",
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_a,
                store=store_a,
                config_path=self.config_path,
            )
        )
        self.assertEqual(len(runner.rename_calls), calls_before)

        # Escalation in repo-b wins over WAITING_HUMAN in repo-a
        st_b.state = State.ESCALATED
        st_b.updated_at = "2026-12-31T10:06:00Z"
        store_b.save_state(st_b)
        self.assertTrue(
            sync_caller_title(
                "caller-1",
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_b,
                store=store_b,
                config_path=self.config_path,
            )
        )
        self.assertEqual(runner.titles["ws-1"], "🚨 User Renamed Workspace")

        # Later run starts -> active 🔄 overrides stale ESCALATED
        store_c, st_c = _write_managed_run(
            self.repo_a,
            "repo-a",
            "run-c",
            State.IMPLEMENTING,
            caller_agent_id="caller-1",
            created_at="2026-12-31T11:00:00Z",
            updated_at="2026-12-31T11:00:00Z",
        )
        self.assertTrue(
            sync_caller_title(
                "caller-1",
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_c,
                store=store_c,
                config_path=self.config_path,
            )
        )
        self.assertEqual(runner.titles["ws-1"], "🔄 User Renamed Workspace")

        # Later run merges -> turns ✅ even though older run-b is still ESCALATED
        st_c.state = State.MERGED
        st_c.updated_at = "2026-12-31T11:30:00Z"
        store_c.save_state(st_c)
        self.assertTrue(
            sync_caller_title(
                "caller-1",
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_c,
                store=store_c,
                config_path=self.config_path,
            )
        )
        self.assertEqual(runner.titles["ws-1"], "✅ User Renamed Workspace")

    def test_only_first_tab_updates_workspace_title(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a, "repo-a", "run-a", State.IMPLEMENTING, caller_agent_id="tab-2"
        )
        runner = _FakeWorkspaceRunner(
            {"ws-1": "Shared Workspace"},
            agents=[
                _make_agent("tab-1", "ws-1", created_at="2026-12-31T08:00:00Z"),
                _make_agent("tab-2", "ws-1", created_at="2026-12-31T09:00:00Z"),
            ],
        )
        self.assertFalse(
            sync_caller_title(
                "tab-2",
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_a,
                store=store_a,
                config_path=self.config_path,
            )
        )
        self.assertEqual(runner.titles["ws-1"], "Shared Workspace")
        self.assertEqual(runner.rename_calls, [])

    def test_ignores_background_missing_or_unbound_workspaces_and_empty_base(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a, "repo-a", "run-a", State.IMPLEMENTING, caller_agent_id="caller-bg"
        )
        runner = _FakeWorkspaceRunner(
            workspaces=[
                _make_workspace("ws-bg", "BG Workspace", background=True),
                _make_workspace("ws-empty", "🔄 ", background=False),
            ],
            agents=[
                _make_agent("caller-bg", "ws-bg"),
                _make_agent("caller-missing", "ws-missing"),
                _make_agent("caller-unbound", None),
                _make_agent("caller-empty", "ws-empty"),
            ],
        )
        for cid in ("caller-bg", "caller-missing", "caller-unbound", "caller-empty", "caller-unknown"):
            st_a.caller_agent_id = cid
            store_a.save_state(st_a)
            self.assertFalse(
                sync_caller_title(
                    cid,
                    repo_cfg=self.cfg_a,
                    runner=runner,
                    current_state=st_a,
                    store=store_a,
                    config_path=self.config_path,
                )
            )
        self.assertEqual(runner.rename_calls, [])

    def test_disabled_by_config_or_missing_runner_method(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a, "repo-a", "run-a", State.IMPLEMENTING, caller_agent_id="caller-1"
        )
        runner = _FakeWorkspaceRunner(
            {"ws-1": "Title"},
            agents=[_make_agent("caller-1", "ws-1")],
        )
        disabled_cfg = RepoConfig(name="repo-a", root=str(self.repo_a), sync_caller_title=False)
        self.assertFalse(
            sync_caller_title(
                "caller-1",
                repo_cfg=disabled_cfg,
                runner=runner,
                current_state=st_a,
                store=store_a,
                config_path=self.config_path,
            )
        )
        self.assertEqual(runner.list_agents_calls, 0)
        self.assertEqual(runner.rename_calls, [])

        self.assertFalse(
            sync_caller_title(
                "caller-1",
                repo_cfg=self.cfg_a,
                runner=_LegacyRunnerNoWorkspaceRename(),
                current_state=st_a,
                store=store_a,
                config_path=self.config_path,
            )
        )
        self.assertFalse(
            sync_caller_title(
                None,
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_a,
                store=store_a,
                config_path=self.config_path,
            )
        )

    def test_best_effort_logs_errors_to_notify_log_without_raising(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a, "repo-a", "run-a", State.ESCALATED, caller_agent_id="caller-err"
        )
        runner = _FakeWorkspaceRunner(
            {"ws-1": "Title"},
            agents=[_make_agent("caller-err", "ws-1")],
            rename_error=RunnerError("daemon unreachable", code="RUNNER_UNAVAILABLE"),
        )
        self.assertFalse(
            sync_caller_title(
                "caller-err",
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_a,
                store=store_a,
                config_path=self.config_path,
            )
        )
        log_path = store_a.logs_dir / "notify.log"
        self.assertTrue(log_path.is_file())
        log_text = log_path.read_text(encoding="utf-8")
        self.assertIn("TITLE_SYNC", log_text)
        self.assertIn("daemon unreachable", log_text)

    def test_caller_reassignment_refreshes_both_old_and_new_workspaces(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a, "repo-a", "run-a", State.IMPLEMENTING, caller_agent_id="caller-new"
        )
        runner = _FakeWorkspaceRunner(
            {"ws-old": "⏸️ Old Workspace", "ws-new": "New Workspace"},
            agents=[
                _make_agent("caller-old", "ws-old"),
                _make_agent("caller-new", "ws-new"),
            ],
        )
        sync_caller_title_transition(
            "caller-old",
            "caller-new",
            repo_cfg=self.cfg_a,
            runner=runner,
            current_state=st_a,
            store=store_a,
            config_path=self.config_path,
        )
        self.assertEqual(runner.titles["ws-old"], "Old Workspace")
        self.assertEqual(runner.titles["ws-new"], "🔄 New Workspace")

    def test_sync_and_transition_derive_caller_and_state_from_state_or_store(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a, "repo-a", "run-a", State.IMPLEMENTING, caller_agent_id="caller-new"
        )
        runner = _FakeWorkspaceRunner(
            {"ws-old": "⏸️ Old Workspace", "ws-new": "New Workspace"},
            agents=[
                _make_agent("caller-old", "ws-old"),
                _make_agent("caller-new", "ws-new"),
            ],
        )
        # Derive caller_agent_id directly from current_state without repeating it.
        self.assertTrue(
            sync_caller_title(
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_a,
                store=store_a,
                config_path=self.config_path,
            )
        )
        self.assertEqual(runner.titles["ws-new"], "🔄 New Workspace")

        # Derive both current_state and new_caller_agent_id directly from store.
        runner.titles["ws-new"] = "New Workspace"
        sync_caller_title_transition(
            "caller-old",
            repo_cfg=self.cfg_a,
            runner=runner,
            store=store_a,
            config_path=self.config_path,
        )
        self.assertEqual(runner.titles["ws-old"], "Old Workspace")
        self.assertEqual(runner.titles["ws-new"], "🔄 New Workspace")

    def test_exclusive_lock_serializes_concurrent_syncs_for_same_workspace(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a, "repo-a", "run-a", State.IMPLEMENTING, caller_agent_id="caller-lock"
        )
        runner = _FakeWorkspaceRunner(
            {"ws-lock": "Concurrent Workspace"},
            agents=[_make_agent("caller-lock", "ws-lock")],
            list_workspaces_delay=0.05,
        )

        def _worker() -> None:
            sync_caller_title(
                "caller-lock",
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_a,
                store=store_a,
                config_path=self.config_path,
            )

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(runner.max_in_flight, 1)
        self.assertEqual(runner.titles["ws-lock"], "🔄 Concurrent Workspace")
        self.assertEqual(len(runner.rename_calls), 1)


class TestCallerTitleLifecycleIntegration(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.lock_dir = self.tmp_path / "locks"
        self.queue_dir = self.tmp_path / "queue"
        env_patch = patch.dict(
            os.environ,
            {"FACTORY_PASEO_LOCK_DIR": str(self.lock_dir)},
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self.repo_a = self.tmp_path / "repo-a"
        self.repo_a.mkdir()
        self.config_path = self.tmp_path / "repos.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "defaults": {"queue": {"state_dir": str(self.queue_dir)}},
                    "repos": {"repo-a": {"root": str(self.repo_a)}},
                }
            ),
            encoding="utf-8",
        )
        self.cfg_a = RepoConfig(name="repo-a", root=str(self.repo_a), desktop_notify=False)

    def test_finalize_run_reports_and_notify_syncs_paused_and_merged_green(self) -> None:
        from factory.models import EscalationInfo
        from factory.reporting import finalize_run_reports_and_notify

        store, st = _write_managed_run(
            self.repo_a, "repo-a", "run-fin", State.WAITING_HUMAN, caller_agent_id="caller-fin"
        )
        st.escalation = EscalationInfo("NEED_INPUT", "please confirm", State.IMPLEMENTING)
        store.save_state(st)
        intake = store.load_intake()
        runner = _FakeWorkspaceRunner(
            {"ws-fin": "🔄 Delivery Workspace"},
            agents=[_make_agent("caller-fin", "ws-fin")],
        )

        finalize_run_reports_and_notify(
            store, self.cfg_a, intake, st, runner, config_path=self.config_path
        )
        self.assertEqual(runner.titles["ws-fin"], "⏸️ Delivery Workspace")

        st.state = State.MERGED
        st.updated_at = "2026-12-31T10:30:00Z"
        store.save_state(st)
        finalize_run_reports_and_notify(
            store, self.cfg_a, intake, st, runner, config_path=self.config_path
        )
        self.assertEqual(runner.titles["ws-fin"], "✅ Delivery Workspace")

    def test_watchdog_escalate_dead_worker_syncs_escalated_prefix(self) -> None:
        from factory.watchdog import escalate_dead_worker

        store, _st = _write_managed_run(
            self.repo_a, "repo-a", "run-dead", State.IMPLEMENTING, caller_agent_id="caller-dead"
        )
        runner = _FakeWorkspaceRunner(
            {"ws-dead": "🔄 Dead Worker Workspace"},
            agents=[_make_agent("caller-dead", "ws-dead")],
        )
        escalated = escalate_dead_worker(
            store,
            code="WORKER_DEAD",
            reason="worker vanished",
            config_path=self.config_path,
            runner_factory=lambda _cfg: runner,
        )
        self.assertIsNotNone(escalated)
        self.assertEqual(runner.titles["ws-dead"], "🚨 Dead Worker Workspace")

    def test_abort_locked_strips_workspace_title_prefix(self) -> None:
        from factory.engine_cleanup import abort_locked

        store, _st = _write_managed_run(
            self.repo_a, "repo-a", "run-abort", State.IMPLEMENTING, caller_agent_id="caller-abort"
        )
        runner = _FakeWorkspaceRunner(
            {"ws-abort": "🔄 Abort Workspace"},
            agents=[_make_agent("caller-abort", "ws-abort")],
        )
        aborted, changed = abort_locked(
            store, self.cfg_a, runner, "user cancelled", config_path=self.config_path
        )
        self.assertTrue(changed)
        self.assertEqual(aborted.state, State.ABORTED)
        self.assertEqual(runner.titles["ws-abort"], "Abort Workspace")

    def test_engine_run_until_pause_syncs_on_start_and_finalize(self) -> None:
        from factory.engine import FactoryEngine
        from factory.machine import escalate as machine_escalate

        store, _st = _write_managed_run(
            self.repo_a, "repo-a", "run-eng", State.IMPLEMENTING, caller_agent_id="caller-eng"
        )
        runner = _FakeWorkspaceRunner(
            {"ws-eng": "Engine Workspace"},
            agents=[_make_agent("caller-eng", "ws-eng")],
        )
        observed_title_in_step: list[str] = []

        class _StepEngine(FactoryEngine):
            def _step(self, ctx, state):  # type: ignore[override]
                observed_title_in_step.append(runner.titles["ws-eng"])
                return machine_escalate(state, "TEST_STOP", "stop for test", [])

        engine = _StepEngine(
            store, self.cfg_a, runner, scm=None, config_path=self.config_path  # type: ignore[arg-type]
        )
        final_state = engine.run_until_pause()
        self.assertEqual(final_state.state, State.ESCALATED)
        self.assertEqual(observed_title_in_step, ["🔄 Engine Workspace"])
        self.assertEqual(runner.titles["ws-eng"], "🚨 Engine Workspace")

    def test_queue_enqueue_syncs_workspace_title_to_active_prefix(self) -> None:
        from factory import queue_relay

        store, _st = _write_managed_run(
            self.repo_a, "repo-a", "run-q", State.DESIGN_FROZEN, caller_agent_id="caller-q"
        )
        runner = _FakeWorkspaceRunner(
            {"ws-q": "Queued Workspace"},
            agents=[_make_agent("caller-q", "ws-q")],
        )
        with (
            patch("factory.queue_relay.spawn_detached_worker", return_value=(99999, store.logs_dir / "worker.log")),
            patch("factory.caller_title.create_runner", return_value=runner),
            patch.dict(os.environ, {"FACTORY_TEST_STUB_MODE": "0"}),
        ):
            res = queue_relay.enqueue_and_dispatch(
                [store.run_dir], after_refs=[], config_path=self.config_path, single_mode=True
            )
        self.assertTrue(res["ok"])
        self.assertEqual(runner.titles["ws-q"], "🔄 Queued Workspace")

    def test_cli_resume_refreshes_old_and_new_workspaces_on_reassignment(self) -> None:
        from factory import cli
        from factory.models import EscalationInfo

        store, st = _write_managed_run(
            self.repo_a, "repo-a", "run-res", State.WAITING_HUMAN, caller_agent_id="caller-old"
        )
        st.escalation = EscalationInfo("NEED_INPUT", "confirm", State.IMPLEMENTING)
        store.save_state(st)
        runner = _FakeWorkspaceRunner(
            {"ws-old": "⏸️ Old Workspace", "ws-new": "New Workspace"},
            agents=[
                _make_agent("caller-old", "ws-old"),
                _make_agent("caller-new", "ws-new"),
            ],
        )
        args = cli.build_parser().parse_args(
            [
                "resume",
                "--run",
                str(store.run_dir),
                "--config",
                str(self.config_path),
                "--notify-agent",
                "caller-new",
            ]
        )
        with (
            patch("factory.caller_title.create_runner", return_value=runner),
            patch.dict(os.environ, {"FACTORY_TEST_STUB_MODE": "0"}),
        ):
            res = cli._cmd_resume(args)
        self.assertTrue(res["ok"])
        self.assertEqual(runner.titles["ws-old"], "Old Workspace")
        self.assertEqual(runner.titles["ws-new"], "🔄 New Workspace")
