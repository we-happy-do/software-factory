"""Unit and integration tests for caller Paseo agent title status-prefix sync."""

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
    WAITING_HUMAN_PREFIX,
    compose_caller_title,
    select_status_prefix,
    strip_managed_prefix,
    sync_caller_title,
    sync_caller_title_transition,
)
from factory.models import (
    AgentStatus,
    DesignRef,
    IntakeSource,
    IntakeSpec,
    RepoConfig,
    RunState,
    TargetRepoRef,
)
from factory.repo_registry import ConfigError, load_repo_config
from factory.runner.base import RunnerError
from factory.states import State
from factory.store import RunStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "repos.example.json"


class _FakeTitleRunner:
    def __init__(
        self,
        names: dict[str, str],
        *,
        name_key: str = "Name",
        inspect_error: Exception | None = None,
        update_error: Exception | None = None,
        inspect_delay: float = 0.0,
    ) -> None:
        self.names = dict(names)
        self.name_key = name_key
        self.inspect_error = inspect_error
        self.update_error = update_error
        self.inspect_delay = inspect_delay
        self.inspect_calls: list[str] = []
        self.update_calls: list[tuple[str, str]] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._guard = threading.Lock()

    def inspect(self, agent_id: str) -> AgentStatus:
        with self._guard:
            self.inspect_calls.append(agent_id)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.inspect_delay:
                time.sleep(self.inspect_delay)
            if self.inspect_error is not None:
                raise self.inspect_error
            raw: dict[str, object] = {"Id": agent_id, "Status": "idle"}
            if agent_id in self.names:
                raw[self.name_key] = self.names[agent_id]
            return AgentStatus(agent_id=agent_id, status="idle", raw=raw)
        finally:
            with self._guard:
                self.in_flight -= 1

    def update_agent_name(self, agent_id: str, name: str) -> None:
        if self.update_error is not None:
            raise self.update_error
        self.names[agent_id] = name
        self.update_calls.append((agent_id, name))


class _LegacyRunnerNoUpdate:
    def inspect(self, agent_id: str) -> AgentStatus:
        return AgentStatus(agent_id=agent_id, status="idle", raw={"Name": "Original"})


def _write_managed_run(
    repo_root: Path,
    repo_name: str,
    run_id: str,
    state: State,
    *,
    caller_agent_id: str | None,
) -> tuple[RunStore, RunState]:
    run_dir = repo_root / ".factory" / "runs" / run_id
    store = RunStore(run_dir)
    store.ensure_layout()
    intake = IntakeSpec(
        run_id=run_id,
        created_at="2026-12-31T00:00:00Z",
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
        base_branch="main",
        caller_agent_id=caller_agent_id,
    )
    store.save_intake(intake)
    store.save_state(run_state)
    return store, run_state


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
        self.assertEqual(strip_managed_prefix("🚨 ⏸️ 🔄 Build feature"), "Build feature")
        self.assertEqual(strip_managed_prefix("🚀 Launch rocket"), "🚀 Launch rocket")
        self.assertEqual(strip_managed_prefix("🔄 🚀 Launch rocket"), "🚀 Launch rocket")
        self.assertEqual(strip_managed_prefix("🔄 "), "")

    def test_select_status_prefix_priority(self) -> None:
        self.assertEqual(select_status_prefix([]), "")
        self.assertEqual(
            select_status_prefix(
                [State.INTAKE, State.DESIGNING, State.DESIGN_FROZEN, State.MERGED, State.ABORTED]
            ),
            "",
        )
        self.assertEqual(select_status_prefix([State.QUEUED]), ACTIVE_PREFIX)
        self.assertEqual(select_status_prefix([State.MERGED, State.IMPLEMENTING]), ACTIVE_PREFIX)
        self.assertEqual(
            select_status_prefix([State.IMPLEMENTING, State.WAITING_HUMAN]),
            WAITING_HUMAN_PREFIX,
        )
        self.assertEqual(
            select_status_prefix([State.IMPLEMENTING, State.WAITING_HUMAN, State.ESCALATED]),
            ESCALATED_PREFIX,
        )

    def test_compose_caller_title_skips_empty_base(self) -> None:
        self.assertIsNone(compose_caller_title("🔄 ", ACTIVE_PREFIX))
        self.assertIsNone(compose_caller_title("   ", ""))
        self.assertEqual(compose_caller_title("🔄 My Chat", WAITING_HUMAN_PREFIX), "⏸️ My Chat")
        self.assertEqual(compose_caller_title("🚨 My Chat", ""), "My Chat")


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

    def test_cross_repo_priority_and_restore_preserves_user_rename(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a, "repo-a", "run-a", State.IMPLEMENTING, caller_agent_id="caller-1"
        )
        _store_b, st_b = _write_managed_run(
            self.repo_b, "repo-b", "run-b", State.QUEUED, caller_agent_id="caller-1"
        )
        runner = _FakeTitleRunner({"caller-1": "Initial Title"})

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
        self.assertEqual(runner.names["caller-1"], "🔄 Initial Title")

        # User renames conversation manually; next sync preserves the renamed text
        runner.names["caller-1"] = "🔄 User Renamed Title"
        st_a.state = State.WAITING_HUMAN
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
        self.assertEqual(runner.names["caller-1"], "⏸️ User Renamed Title")

        # No-op when desired title equals current title
        calls_before = len(runner.update_calls)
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
        self.assertEqual(len(runner.update_calls), calls_before)

        # Escalation in repo-b wins over WAITING_HUMAN in repo-a
        st_b.state = State.ESCALATED
        _store_b.save_state(st_b)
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
        self.assertEqual(runner.names["caller-1"], "🚨 User Renamed Title")

        # Both finish -> restores user-renamed title without managed prefix
        st_a.state = State.MERGED
        store_a.save_state(st_a)
        st_b.state = State.ABORTED
        _store_b.save_state(st_b)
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
        self.assertEqual(runner.names["caller-1"], "User Renamed Title")

    def test_lowercase_name_key_and_empty_base_name_skip(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a, "repo-a", "run-a", State.IMPLEMENTING, caller_agent_id="caller-low"
        )
        runner = _FakeTitleRunner({"caller-low": "Lowercase Name"}, name_key="name")
        self.assertTrue(
            sync_caller_title(
                "caller-low",
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_a,
                store=store_a,
                config_path=self.config_path,
            )
        )
        self.assertEqual(runner.names["caller-low"], "🔄 Lowercase Name")

        # Empty base name skips update
        runner.names["caller-low"] = "🔄 "
        calls_before = len(runner.update_calls)
        self.assertFalse(
            sync_caller_title(
                "caller-low",
                repo_cfg=self.cfg_a,
                runner=runner,
                current_state=st_a,
                store=store_a,
                config_path=self.config_path,
            )
        )
        self.assertEqual(len(runner.update_calls), calls_before)

    def test_disabled_by_config_or_missing_runner_method(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a, "repo-a", "run-a", State.IMPLEMENTING, caller_agent_id="caller-1"
        )
        runner = _FakeTitleRunner({"caller-1": "Title"})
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
        self.assertEqual(runner.inspect_calls, [])
        self.assertEqual(runner.update_calls, [])

        self.assertFalse(
            sync_caller_title(
                "caller-1",
                repo_cfg=self.cfg_a,
                runner=_LegacyRunnerNoUpdate(),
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
        runner = _FakeTitleRunner(
            {"caller-err": "Title"},
            update_error=RunnerError("daemon unreachable", code="RUNNER_UNAVAILABLE"),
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

    def test_caller_reassignment_refreshes_both_old_and_new_callers(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a, "repo-a", "run-a", State.IMPLEMENTING, caller_agent_id="caller-new"
        )
        runner = _FakeTitleRunner({"caller-old": "⏸️ Old Chat", "caller-new": "New Chat"})
        sync_caller_title_transition(
            "caller-old",
            "caller-new",
            repo_cfg=self.cfg_a,
            runner=runner,
            current_state=st_a,
            store=store_a,
            config_path=self.config_path,
        )
        self.assertEqual(runner.names["caller-old"], "Old Chat")
        self.assertEqual(runner.names["caller-new"], "🔄 New Chat")

    def test_exclusive_lock_serializes_concurrent_syncs_for_same_caller(self) -> None:
        store_a, st_a = _write_managed_run(
            self.repo_a, "repo-a", "run-a", State.IMPLEMENTING, caller_agent_id="caller-lock"
        )
        runner = _FakeTitleRunner({"caller-lock": "Concurrent Chat"}, inspect_delay=0.05)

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
        self.assertEqual(runner.names["caller-lock"], "🔄 Concurrent Chat")
        self.assertEqual(len(runner.update_calls), 1)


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

    def test_finalize_run_reports_and_notify_syncs_paused_and_merged(self) -> None:
        from factory.models import EscalationInfo
        from factory.reporting import finalize_run_reports_and_notify

        store, st = _write_managed_run(
            self.repo_a, "repo-a", "run-fin", State.WAITING_HUMAN, caller_agent_id="caller-fin"
        )
        st.escalation = EscalationInfo("NEED_INPUT", "please confirm", State.IMPLEMENTING)
        store.save_state(st)
        intake = store.load_intake()
        runner = _FakeTitleRunner({"caller-fin": "🔄 Delivery Chat"})

        finalize_run_reports_and_notify(
            store, self.cfg_a, intake, st, runner, config_path=self.config_path
        )
        self.assertEqual(runner.names["caller-fin"], "⏸️ Delivery Chat")

        st.state = State.MERGED
        store.save_state(st)
        finalize_run_reports_and_notify(
            store, self.cfg_a, intake, st, runner, config_path=self.config_path
        )
        self.assertEqual(runner.names["caller-fin"], "Delivery Chat")

    def test_watchdog_escalate_dead_worker_syncs_escalated_prefix(self) -> None:
        from factory.watchdog import escalate_dead_worker

        store, _st = _write_managed_run(
            self.repo_a, "repo-a", "run-dead", State.IMPLEMENTING, caller_agent_id="caller-dead"
        )
        runner = _FakeTitleRunner({"caller-dead": "🔄 Dead Worker Chat"})
        escalated = escalate_dead_worker(
            store,
            code="WORKER_DEAD",
            reason="worker vanished",
            config_path=self.config_path,
            runner_factory=lambda _cfg: runner,
        )
        self.assertIsNotNone(escalated)
        self.assertEqual(runner.names["caller-dead"], "🚨 Dead Worker Chat")

    def test_abort_locked_restores_caller_title(self) -> None:
        from factory.engine_cleanup import abort_locked

        store, _st = _write_managed_run(
            self.repo_a, "repo-a", "run-abort", State.IMPLEMENTING, caller_agent_id="caller-abort"
        )
        runner = _FakeTitleRunner({"caller-abort": "🔄 Abort Chat"})
        aborted, changed = abort_locked(
            store, self.cfg_a, runner, "user cancelled", config_path=self.config_path
        )
        self.assertTrue(changed)
        self.assertEqual(aborted.state, State.ABORTED)
        self.assertEqual(runner.names["caller-abort"], "Abort Chat")

    def test_engine_run_until_pause_syncs_on_start_and_finalize(self) -> None:
        from factory.engine import FactoryEngine
        from factory.machine import escalate as machine_escalate

        store, _st = _write_managed_run(
            self.repo_a, "repo-a", "run-eng", State.IMPLEMENTING, caller_agent_id="caller-eng"
        )
        runner = _FakeTitleRunner({"caller-eng": "Engine Chat"})
        observed_title_in_step: list[str] = []

        class _StepEngine(FactoryEngine):
            def _step(self, ctx, state):  # type: ignore[override]
                observed_title_in_step.append(runner.names["caller-eng"])
                return machine_escalate(state, "TEST_STOP", "stop for test", [])

        engine = _StepEngine(
            store, self.cfg_a, runner, scm=None, config_path=self.config_path  # type: ignore[arg-type]
        )
        final_state = engine.run_until_pause()
        self.assertEqual(final_state.state, State.ESCALATED)
        self.assertEqual(observed_title_in_step, ["🔄 Engine Chat"])
        self.assertEqual(runner.names["caller-eng"], "🚨 Engine Chat")

    def test_queue_enqueue_syncs_caller_title_to_active_prefix(self) -> None:
        from factory import queue_relay

        store, _st = _write_managed_run(
            self.repo_a, "repo-a", "run-q", State.DESIGN_FROZEN, caller_agent_id="caller-q"
        )
        runner = _FakeTitleRunner({"caller-q": "Queued Chat"})
        with (
            patch("factory.queue_relay.spawn_detached_worker", return_value=(99999, store.logs_dir / "worker.log")),
            patch("factory.caller_title.create_runner", return_value=runner),
            patch.dict(os.environ, {"FACTORY_TEST_STUB_MODE": "0"}),
        ):
            res = queue_relay.enqueue_and_dispatch(
                [store.run_dir], after_refs=[], config_path=self.config_path, single_mode=True
            )
        self.assertTrue(res["ok"])
        self.assertEqual(runner.names["caller-q"], "🔄 Queued Chat")

    def test_cli_resume_refreshes_old_and_new_callers_on_reassignment(self) -> None:
        from factory import cli
        from factory.models import EscalationInfo

        store, st = _write_managed_run(
            self.repo_a, "repo-a", "run-res", State.WAITING_HUMAN, caller_agent_id="caller-old"
        )
        st.escalation = EscalationInfo("NEED_INPUT", "confirm", State.IMPLEMENTING)
        store.save_state(st)
        runner = _FakeTitleRunner({"caller-old": "⏸️ Old Chat", "caller-new": "New Chat"})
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
        self.assertEqual(runner.names["caller-old"], "Old Chat")
        self.assertEqual(runner.names["caller-new"], "🔄 New Chat")

