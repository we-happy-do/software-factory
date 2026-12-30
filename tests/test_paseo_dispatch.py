"""Recovery after a worker dies or loses the launch receipt."""

import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from factory.cli_stubs import StubRunner
from factory.engine import FactoryEngine
from factory.engine_helpers import stage_attempt_num
from factory.machine import apply_resume, escalate
from factory.models import (
    ActiveAgentRef,
    AgentLaunchSpec,
    AgentStatus,
    PaseoWorkspace,
    RepoConfig,
    RunState,
)
from factory.queue_scheduler import activate_queued_resume, enqueue_run, park_resumed_in_queue
from factory.runner.base import RunnerError
from factory.runner.paseo import PaseoRunner
from factory.runner.paseo_payloads import Agent, Project, Workspace
from factory.states import State
from factory.store import RunStore
from tests.test_origin_agent_binding_e2e import _E2EHarness, _init_git_repo_with_remote


class DispatchTests(unittest.TestCase):
    def test_binding_and_retry_token_rechecked_after_provider_lock_wait(self):
        for event, expected_runs, error in (
            ("config", 1, "RUNNER_UNAVAILABLE"),
            ("config_timeout", 1, "PASEO_DISPATCH_UNCERTAIN"),
            ("config_conflict", 1, "PASEO_DISPATCH_UNCERTAIN"),
            ("config_partial", 1, "PASEO_DISPATCH_UNCERTAIN"),
            ("lock_first", 0, "RUNNER_UNAVAILABLE"),
            ("lock_retry", 1, "PASEO_DISPATCH_UNCERTAIN"),
            ("lost_first", 0, "PASEO_BINDING_INVALID"),
            ("lost_retry", 1, "PASEO_BINDING_INVALID"),
            ("visible_retry", 1, None),
            ("duplicate_retry", 1, "PASEO_DISPATCH_UNCERTAIN"),
        ):
            with self.subTest(event=event):
                self._check_dispatch_at_acquisition(event, expected_runs, error)

    def _check_dispatch_at_acquisition(self, event, expected_runs, error):
        with tempfile.TemporaryDirectory() as tmp:
            root, wt = Path(tmp), Path(tmp) / "wt"
            wt.mkdir()
            runner = PaseoRunner(launch_lock_dir=root, sleep_fn=lambda _: None)
            workspace = Workspace("workspace1", "project", str(wt), "Task", False)
            workspaces, agents, runs = [workspace], [], []
            binding = PaseoWorkspace(
                "rid",
                runner.target_key(),
                tmp,
                str(wt),
                "Task",
                "bound",
                "project",
                workspace.id,
                workspace.id,
            )
            state = RunState(
                "rid",
                "repo",
                State.PLANNING,
                paseo_workspace=binding,
                worktree_path=str(wt),
                branch="feature",
            )
            engine = FactoryEngine(RunStore(root / "rid"), RepoConfig("repo", tmp), runner, None)
            spec = AgentLaunchSpec(
                str(wt),
                "prompt",
                "title",
                "provider",
                workspace_id=workspace.id,
                labels={"factory_run": "rid", "factory_stage": "planning", "factory_round": "1"},
            )
            lock = runner._provider_launch_lock

            @contextmanager
            def changed_before_acquisition(provider):
                if event == "lock_first" or (event == "lock_retry" and runs):
                    runner.launch_lock_dir = root / "not-a-directory"
                    runner.launch_lock_dir.touch()
                with lock(provider):
                    if event == "lost_first" or (event == "lost_retry" and runs):
                        workspaces.clear()
                    elif runs and event in ("visible_retry", "duplicate_retry"):
                        ids = (
                            ["original"] if event == "visible_retry" else ["original", "duplicate"]
                        )
                        agents[:] = [
                            Agent(a, workspace.id, str(wt), "running", dict(spec.labels))
                            for a in ids
                        ]
                    yield

            def run(cmd, **kwargs):
                runs.append(cmd)
                if event.startswith("config"):
                    message = "timeout" if event == "config_timeout" else "unknown model foo"
                    if event == "config_partial":
                        runner.list_agents.side_effect = RunnerError("partial")
                    stdout = '{"agentId":"other"}' if event == "config_conflict" else ""
                    error = {"code": "AGENT_CREATE_FAILED", "message": message}
                    return CompletedProcess(cmd, 1, stdout, json.dumps({"error": error}))
                if len(runs) == 1:
                    return CompletedProcess(
                        cmd, 1, "", '{"error":{"code":"AGENT_CREATE_FAILED","message":"busy"}}'
                    )
                return CompletedProcess(cmd, 0, '{"agentId":"unexpected"}', "")

            with (
                patch("factory.engine_workspace._checkout", return_value=(root, wt)),
                patch.object(
                    runner, "list_projects", return_value=[Project("project", tmp, "repo")]
                ),
                patch.object(runner, "list_workspaces", return_value=workspaces),
                patch.object(runner, "list_agents", return_value=agents),
                patch.object(
                    runner,
                    "inspect",
                    return_value=AgentStatus(
                        "original", "running", raw={"id": "original", "cwd": str(wt)}
                    ),
                ),
                patch.object(runner, "_provider_launch_lock", changed_before_acquisition),
                patch("factory.runner.paseo.subprocess.run", side_effect=run),
            ):
                if error:
                    with self.assertRaises(RunnerError) as caught:
                        engine._start(state, state.state, None, 1, spec, wt / "result")
                    self.assertEqual(len(runs), expected_runs)
                    self.assertEqual(caught.exception.code, error)
                    if event == "config":
                        self.assertIsNone(engine.store.load_state().pending_dispatch)
                        self.assertIsNone(state.pending_dispatch)
                        return
                    if event.startswith("lock_"):
                        saved = engine.store.load_state()
                        self.assertEqual(saved.pending_dispatch is not None, bool(expected_runs))
                    self.assertEqual(state.pending_dispatch is not None, bool(expected_runs))
                else:
                    active, _ = engine._start(state, state.state, None, 1, spec, wt / "result")
                    self.assertEqual(active.agent_id, "original")
                self.assertEqual(len(runs), expected_runs)

    def test_crash_then_queued_resume_preserves_round_and_result(self):
        for code in ("WORKER_CRASHED", "WORKER_DEAD", "RUNTIME_ERROR"):
            with self.subTest(code=code):
                cfg = RepoConfig("repo", "/repo")
                active = ActiveAgentRef("A", State.REVIEWING, result_path="/original.json")
                state = RunState(
                    "run",
                    "repo",
                    State.REVIEWING,
                    active_agent=active,
                    worktree_path="/wt",
                    branch="branch",
                )
                paused = escalate(state, code, "worker lost", [])
                resumed = apply_resume(paused, cfg)
                queued = park_resumed_in_queue(paused, resumed, queued_at="now")
                restored = activate_queued_resume(enqueue_run(queued, queued_at="later"))
                self.assertEqual(restored.active_agent, active)
                self.assertEqual(stage_attempt_num(restored, State.REVIEWING), 1)
                with self.assertRaises(ValueError):
                    apply_resume(paused, cfg, reverify=True)

    def test_runner_switch_or_conflicting_dispatch_blocks_stage_transition(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = FactoryEngine(RunStore(Path(tmp)), RepoConfig("repo", tmp), StubRunner(), None)
            for state in (
                RunState(
                    "id",
                    "repo",
                    State.WORKSPACE_READY,
                    paseo_workspace=PaseoWorkspace("id", "daemon", "/repo", "/wt", "Task"),
                ),
                RunState(
                    "id",
                    "repo",
                    State.WORKSPACE_READY,
                    active_agent=ActiveAgentRef("A", State.PLANNING),
                ),
            ):
                with self.subTest(state=state):
                    paused = engine._step(None, state)
                    self.assertEqual(paused.state, State.ESCALATED)
                    self.assertEqual(paused.active_agent, state.active_agent)

    def _run(self, behavior):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        harness = _E2EHarness(base)
        self.addCleanup(harness.cleanup_processes)
        repo, _ = _init_git_repo_with_remote(base, "target")
        cfg = harness.write_config({"target": {"root": str(repo), "base_branch": "main"}})
        rid, directory, _ = harness.init_and_freeze(
            "target", "Lost response", cfg, paseo_agent_id=None
        )
        harness.set_behavior({behavior: "implementing", "needs_human_once": [rid + ":implementing"]})
        _, out = harness.invoke_cli(
            ["run", "--run", str(directory), "--config", str(cfg)],
            paseo_agent_id="other",
            paseo_workspace_id="foreign",
        )
        return harness, rid, directory, cfg, out

    def test_idle_with_work_or_pending_permissions_blocks_consumption(self):
        for event in ("busy_idle", "permission_idle", "waiting_idle"):
            with self.subTest(event=event):
                harness, rid, directory, cfg, out = self._run(event)
                self.assertEqual(out["state"], "ESCALATED")
                ref = RunStore(directory).load_state().active_agent
                self.assertIsNotNone(ref)
                Path(ref.result_path).unlink()
                args = ["--run", str(directory), "--config", str(cfg)]
                self.assertEqual(harness.invoke_cli(["resume", *args])[0], 0)
                _, after = harness.invoke_cli(["run", *args])
                self.assertEqual(after["escalation_code"], "PASEO_DISPATCH_UNCERTAIN")
                self.assertEqual(RunStore(directory).load_state().active_agent, ref)
                self.assertEqual(len(harness.read_run_events(rid)), 1)

    def test_duplicate_token_never_relaunches_or_deletes_result(self):
        harness, rid, directory, cfg, out = self._run("duplicate")
        self.assertEqual(out["escalation_code"], "PASEO_DISPATCH_UNCERTAIN")
        args = ["--run", str(directory), "--config", str(cfg)]
        rc, resumed = harness.invoke_cli(["resume", *args])
        self.assertEqual(rc, 0)
        self.assertEqual(resumed["state"], "IMPLEMENTING")
        rc, after = harness.invoke_cli(["run", *args])
        self.assertEqual(rc, 0)
        self.assertEqual(after["escalation_code"], "PASEO_DISPATCH_UNCERTAIN")
        _, status = harness.invoke_cli(["status", *args])
        self.assertEqual(status["state"], "ESCALATED")
        self.assertTrue(status["paseo_workspace"]["pending_dispatch"])
        self.assertTrue(status["paseo_workspace"]["recovery"])
        self.assertEqual(len(harness.read_run_events(rid)), 1)
        self.assertEqual((directory / "results/implementing-r1.json").read_bytes(), b"unchanged")

    def test_invalid_binding_blocks_resume(self):
        harness, rid, directory, cfg, out = self._run("normal")
        self.assertEqual(out["state"], "WAITING_HUMAN")
        for ws in harness.state_dir.glob("workspace-*.json"):
            ws.rename(ws.with_suffix(".missing"))
        args = ["--run", str(directory), "--config", str(cfg)]
        harness.invoke_cli(["resume", *args])
        harness.invoke_cli(["run", *args])
        _, status = harness.invoke_cli(["status", *args])
        self.assertEqual(status["state"], "ESCALATED")
        self.assertTrue(status["paseo_workspace"]["recovery"])
        self.assertEqual(len(harness.read_run_events(rid)), 1)

    def test_transient_failure_after_create_never_launches_twice(self):
        harness, rid, _, _, out = self._run("transient_after_create")
        self.assertEqual(len(harness.read_run_events(rid)), 1)
        self.assertEqual(out["state"], "WAITING_HUMAN")

    def test_launch_response_lost_recovers_unique_agent(self):
        harness, rid, directory, _, out = self._run("lost_response")
        self.assertEqual(out["state"], "WAITING_HUMAN")
        self.assertEqual(len(harness.read_run_events(rid)), 1)
        state = RunStore(directory).load_state()
        self.assertEqual(len(state.paseo_workspace.agent_ids), 1)
        self.assertIsNone(state.pending_dispatch)
        self.assertIsNone(state.active_agent)

    def test_contradictory_launch_receipt_remains_blocked_after_restart(self):
        for field in ("wrong_cwd", "wrong_id"):
            with self.subTest(field=field):
                harness, rid, directory, cfg, out = self._run(field)
                self.assertEqual(out["escalation_code"], "PASEO_DISPATCH_UNCERTAIN")
                args = ["--run", str(directory), "--config", str(cfg)]
                rc, _ = harness.invoke_cli(["resume", *args])
                self.assertEqual(rc, 0)
                rc, after = harness.invoke_cli(["run", *args])
                self.assertEqual(rc, 0)
                self.assertEqual(after["state"], "ESCALATED")
                self.assertEqual(after["escalation_code"], "PASEO_DISPATCH_UNCERTAIN")
                state = RunStore(directory).load_state()
                self.assertIsNotNone(state.pending_dispatch)
                self.assertIsNone(state.active_agent)
                self.assertEqual(state.paseo_workspace.agent_ids, [])
                self.assertEqual(len(harness.read_run_events(rid)), 1)

    def test_active_recovery_requires_original_unique_token_and_full_id(self):
        harness, rid, directory, _, _ = self._run("normal")
        store = RunStore(directory)
        state = store.load_state()
        state.state = State.PLANNING
        cfg = RepoConfig("target", str(directory.parents[2]))
        env = patch.dict(os.environ, harness.make_env(), clear=True)
        env.start()
        self.addCleanup(env.stop)
        runner = PaseoRunner(binary=str(harness.bin_dir / "paseo"))
        engine = FactoryEngine(store, cfg, runner, None)
        intake = store.load_intake()
        with patch.object(runner, "wait", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            engine._handle_planning(intake, state)

        active = store.load_state().active_agent
        path = harness.state_dir / "agents" / (active.agent_id + ".json")
        metadata = json.loads(path.read_text())
        result = Path(active.result_path)
        result.write_bytes(b'{"status":"needs_human"}')
        late = dict(metadata, agent_id=active.agent_id + "-late")
        late_path = path.with_name(late["agent_id"] + ".json")
        for event in ("duplicate", "changed", "replacement"):
            with self.subTest(event=event):
                original = dict(metadata, labels=dict(metadata["labels"]))
                if event != "changed":
                    late_path.write_text(json.dumps(late))
                else:
                    late_path.unlink(missing_ok=True)
                if event != "duplicate":
                    original["labels"]["factory_dispatch"] = "changed"
                path.write_text(json.dumps(original))
                outcome = engine._handle_planning(intake, store.load_state())
                self.assertEqual(outcome.state, State.ESCALATED)
                self.assertEqual(outcome.escalation.code, "PASEO_DISPATCH_UNCERTAIN")
                self.assertEqual(outcome.active_agent, active)
                self.assertEqual(result.read_bytes(), b'{"status":"needs_human"}')
                self.assertEqual(len(harness.read_run_events(rid)), 2)

        late_path.unlink(missing_ok=True)
        path.write_text(json.dumps(metadata))
        legacy = store.load_state().to_dict()
        legacy["active_agent"].pop("dispatch_token", None)
        restored = RunState.from_dict(legacy)
        outcome = engine._handle_planning(intake, restored)
        self.assertEqual(outcome.state, State.IMPLEMENTING)
        self.assertEqual(len(harness.read_run_events(rid)), 2)

    def test_legacy_active(self):
        harness, rid, directory, _, _ = self._run("normal")
        store = RunStore(directory)
        state = store.load_state()
        aid = state.paseo_workspace.agent_ids[0]
        state.paseo_workspace = None
        state.state = State.PLANNING
        state.escalation = None
        cfg = RepoConfig("target", str(directory.parents[2]))
        cfg.runner.archive_agent_on_done = True
        runner = PaseoRunner(binary=str(harness.bin_dir / "paseo"))
        engine = FactoryEngine(store, cfg, runner, None)
        path = harness.state_dir / "agents" / (aid + ".json")
        metadata = json.loads(path.read_text())
        for status in ("idle", "timeout", "exception"):
            with self.subTest(status=status):
                initial = dict(metadata, status="idle" if status == "idle" else "running")
                path.write_text(json.dumps(initial))
                state.active_agent = ActiveAgentRef(
                    aid, state.state, result_path=metadata["result_path"]
                )
                with patch.object(
                    runner,
                    "wait",
                    return_value=AgentStatus(aid, status),
                    side_effect=RunnerError("lost") if status == "exception" else None,
                ):
                    outcome = engine._handle_planning(store.load_intake(), state)
                self.assertEqual(json.loads(path.read_text()), initial)
                if status == "idle":
                    self.assertEqual(outcome.state, State.WAITING_HUMAN)
                else:
                    self.assertEqual(outcome.state, State.ESCALATED)
                    self.assertEqual(outcome.active_agent.agent_id, aid)
                self.assertIsNone(outcome.paseo_workspace)
                self.assertEqual(len(harness.read_run_events(rid)), 1)

    def test_settled_idle_or_completed_agent_with_background_and_valid_result_succeeds(self):
        from factory.engine_dispatch import _reconcile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wt = root / "wt"
            wt.mkdir()
            result_file = root / "implementing-r1.json"
            result_file.write_text(json.dumps({"status": "completed", "summary": "done"}), encoding="utf-8")

            runner = PaseoRunner(launch_lock_dir=root, sleep_fn=lambda _: None)
            dispatch_id = "tok-bg-settled-1"
            aid = "agent-bg-0001"
            labels = {
                "factory_run": "rid-bg",
                "factory_stage": "implementing",
                "factory_round": "1",
                "factory_dispatch": dispatch_id,
            }
            binding = PaseoWorkspace(
                "rid-bg",
                runner.target_key(),
                tmp,
                str(wt),
                "Task",
                "bound",
                "proj-1",
                "ws-1",
                "ws-1",
                agent_ids=[aid],
                dispatch_tokens={aid: dispatch_id},
            )
            active = ActiveAgentRef(
                aid,
                State.IMPLEMENTING,
                None,
                1,
                "codex",
                str(result_file),
                "2026-12-30T00:00:00Z",
                dispatch_token=dispatch_id,
            )
            state = RunState(
                "rid-bg",
                "repo",
                State.IMPLEMENTING,
                worktree_path=str(wt),
                branch="factory/rid-bg",
                active_agent=active,
                paseo_workspace=binding,
            )

            for status in ("idle", "completed"):
                with self.subTest(status=status):
                    agent_row = Agent(
                        aid,
                        "ws-1",
                        str(wt),
                        status,
                        dict(labels),
                        background_work=None,
                        waiting_on=0,
                        archived_at=None,
                        background=True,
                    )
                    inspected = AgentStatus(
                        aid,
                        status,
                        raw={
                            "Id": aid,
                            "WorkspaceId": "ws-1",
                            "Cwd": str(wt),
                            "Status": status,
                            "Labels": dict(labels),
                            "Background": True,
                            "WaitingOn": 0,
                            "PendingPermissions": [],
                            "Archived": False,
                            "ArchivedAt": None,
                        },
                    )
                    with (
                        patch.object(runner, "list_agents", return_value=[agent_row]),
                        patch.object(runner, "inspect", return_value=inspected),
                    ):
                        ref, obs = _reconcile(state, runner, settled=True)
                    self.assertEqual(ref.agent_id, aid)
                    self.assertEqual(obs.status, status)

                    # Re-attaching after restart (settled=False) also accepts settled idle/completed with valid result.
                    with (
                        patch.object(runner, "list_agents", return_value=[agent_row]),
                        patch.object(runner, "inspect", return_value=inspected),
                    ):
                        ref2, obs2 = _reconcile(state, runner, settled=False)
                    self.assertEqual(ref2.agent_id, aid)
                    self.assertEqual(obs2.status, status)

            # Still reject when pending_permissions is non-empty, running, stopping, or result missing.
            agent_bg = Agent(
                aid, "ws-1", str(wt), "idle", dict(labels),
                background_work=None, waiting_on=0, archived_at=None, background=True,
            )
            inspected_clean = AgentStatus(
                aid, "idle",
                raw={
                    "Id": aid, "WorkspaceId": "ws-1", "Cwd": str(wt), "Status": "idle",
                    "Labels": dict(labels), "Background": True,
                    "WaitingOn": 0, "PendingPermissions": [], "Archived": False, "ArchivedAt": None,
                },
            )
            inspected_pending = AgentStatus(
                aid, "idle",
                raw={
                    "Id": aid, "WorkspaceId": "ws-1", "Cwd": str(wt), "Status": "idle",
                    "Labels": dict(labels), "Background": True,
                    "WaitingOn": 0, "PendingPermissions": ["perm-1"], "Archived": False, "ArchivedAt": None,
                },
            )
            for settled_flag in (True, False):
                with (
                    patch.object(runner, "list_agents", return_value=[agent_bg]),
                    patch.object(runner, "inspect", return_value=inspected_pending),
                    self.assertRaises(RunnerError) as ctx_perm,
                ):
                    _reconcile(state, runner, settled=settled_flag)
                self.assertEqual(ctx_perm.exception.code, "PASEO_DISPATCH_UNCERTAIN")

            with (
                patch.object(runner, "list_agents", return_value=[agent_bg]),
                patch.object(runner, "inspect", return_value=inspected_clean) as mock_stop_inspect,
                self.assertRaises(RunnerError) as ctx_stopping,
            ):
                _reconcile(state, runner, stopping=True)
            self.assertEqual(ctx_stopping.exception.code, "PASEO_DISPATCH_UNCERTAIN")
            mock_stop_inspect.assert_not_called()

            agent_running = Agent(
                aid, "ws-1", str(wt), "running", dict(labels),
                background_work=None, waiting_on=0, archived_at=None, background=True,
            )
            with (
                patch.object(runner, "list_agents", return_value=[agent_running]),
                patch.object(runner, "inspect", return_value=inspected_clean) as mock_run_inspect,
                self.assertRaises(RunnerError) as ctx_running,
            ):
                _reconcile(state, runner, settled=False)
            self.assertEqual(ctx_running.exception.code, "PASEO_DISPATCH_UNCERTAIN")
            mock_run_inspect.assert_not_called()

            result_file.unlink()
            with (
                patch.object(runner, "list_agents", return_value=[agent_bg]),
                patch.object(runner, "inspect", return_value=inspected_clean) as mock_missing_inspect,
                self.assertRaises(RunnerError) as ctx_missing,
            ):
                _reconcile(state, runner, settled=True)
            self.assertEqual(ctx_missing.exception.code, "PASEO_DISPATCH_UNCERTAIN")
            mock_missing_inspect.assert_not_called()
