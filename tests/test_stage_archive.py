"""Stage archive safety through the CLI, worker and isolated daemon fixture."""

import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.cli import _build_runtime_adapters
from factory.engine import FactoryEngine
from factory.engine_cleanup import load_run_repo_config
from factory.states import State
from tests import test_paseo_cleanup as cleanup


class InspectionTests(unittest.TestCase):
    def test_conflicting_activity(self):
        from factory.runner.paseo_payloads import Agent, check_activity

        agent = Agent("id", "ws", "/tmp", "idle", {}, {"count": 0}, 0)
        for alias in ({"waiting_on": 1}, {"background_work": {"count": 1}}, {"pending_permissions": [1]}):
            with self.subTest(alias=alias), self.assertRaises(ValueError):
                check_activity(agent, alias, archived=False, attention=False)

    def test_conflicting_server(self):
        from factory.models import AgentStatus, PaseoWorkspace, RunState
        from factory.runner.base import RunnerError
        from factory.stage_archive import _check_inspection

        binding = PaseoWorkspace("r", "target", "/", "/tmp", "title", server_id="server-1")
        st = RunState("r", "repo", State.IMPLEMENTING, worktree_path="/tmp", paseo_workspace=binding)
        raw = dict(Id="id", Cwd="/tmp", ServerId="server-2")
        with self.assertRaises(RunnerError):
            _check_inspection(st, AgentStatus("id", "running", raw=raw), "id")

    def test_members_allows_background_only_with_archive_evidence(self):
        from factory.archive_models import StageArchive
        from factory.models import AgentStatus, PaseoWorkspace, RunState
        from factory.runner.paseo import PaseoRunner
        from factory.runner.paseo_payloads import Agent
        from factory.stage_archive import _members

        labels = {
            "factory_run": "r",
            "factory_stage": "implementing",
            "factory_round": "1",
            "factory_dispatch": "tok-1",
        }
        binding = PaseoWorkspace(
            "r", "target", "/", "/tmp", "title",
            workspace_id="ws-1", agent_ids=["a1"], dispatch_tokens={"a1": "tok-1"},
        )
        agent = Agent("a1", "ws-1", "/tmp", "idle", labels, background_work=None, waiting_on=0, background=True)
        inspected = AgentStatus(
            "a1", "idle",
            raw={
                "Id": "a1", "WorkspaceId": "ws-1", "Cwd": "/tmp", "Status": "idle",
                "Labels": labels, "Background": True, "WaitingOn": 0,
                "PendingPermissions": [], "Archived": False, "ArchivedAt": None,
            },
        )
        runner = PaseoRunner()
        st_no_evidence = RunState("r", "repo", State.VERIFYING, worktree_path="/tmp", paseo_workspace=binding)
        with (
            patch.object(runner, "list_agents", return_value=[agent]),
            patch.object(runner, "inspect", return_value=inspected),
            self.assertRaises(ValueError),
        ):
            _members(st_no_evidence, runner, strict=True)

        st_with_evidence = RunState(
            "r", "repo", State.VERIFYING, worktree_path="/tmp", paseo_workspace=binding,
            stage_archives=[
                StageArchive("a1", State.IMPLEMENTING, None, 1, "ws-1", "tok-1", "/tmp/ev.json", "h", "completed", "implementing")
            ],
        )
        with (
            patch.object(runner, "list_agents", return_value=[agent]),
            patch.object(runner, "inspect", return_value=inspected),
        ):
            members = _members(st_with_evidence, runner, strict=True)
        self.assertEqual([m.id for m in members], ["a1"])

    def test_members_allows_background_with_result_json_and_completed_status(self):
        import tempfile

        from factory.models import AgentStatus, PaseoWorkspace, RunState
        from factory.runner.paseo import PaseoRunner
        from factory.runner.paseo_payloads import Agent
        from factory.stage_archive import _members
        from factory.store import RunStore

        labels = {
            "factory_run": "r",
            "factory_stage": "implementing",
            "factory_round": "1",
            "factory_dispatch": "tok-1",
        }
        binding = PaseoWorkspace(
            "r", "target", "/", "/tmp", "title",
            workspace_id="ws-1", agent_ids=["a1"], dispatch_tokens={"a1": "tok-1"},
        )
        runner = PaseoRunner()
        with tempfile.TemporaryDirectory() as td:
            store = RunStore(Path(td) / "run")
            store.results_dir.mkdir(parents=True, exist_ok=True)
            st = RunState("r", "repo", State.MERGED, worktree_path="/tmp", paseo_workspace=binding)

            for status in ("idle", "completed"):
                agent = Agent("a1", "ws-1", "/tmp", status, labels, background_work=None, waiting_on=0, background=True)
                inspected = AgentStatus(
                    "a1", status,
                    raw={
                        "Id": "a1", "WorkspaceId": "ws-1", "Cwd": "/tmp", "Status": status,
                        "Labels": labels, "Background": True, "WaitingOn": 0,
                        "PendingPermissions": [], "Archived": False, "ArchivedAt": None,
                    },
                )
                # Without result.json on disk -> still rejected
                res_file = store.results_dir / "implementing-r1.json"
                if res_file.exists():
                    res_file.unlink()
                with (
                    patch.object(runner, "list_agents", return_value=[agent]),
                    patch.object(runner, "inspect", return_value=inspected),
                    self.assertRaises(ValueError),
                ):
                    _members(st, runner, strict=True, store=store)

                # With valid result.json on disk -> allowed
                res_file.write_text(json.dumps({"status": "completed"}), encoding="utf-8")
                with (
                    patch.object(runner, "list_agents", return_value=[agent]),
                    patch.object(runner, "inspect", return_value=inspected),
                ):
                    members = _members(st, runner, strict=True, store=store)
                self.assertEqual([m.id for m in members], ["a1"])

                # With pending_permissions non-empty -> rejected even when result.json exists
                inspected_perm = AgentStatus(
                    "a1", status,
                    raw={**inspected.raw, "PendingPermissions": [{"id": "perm-1"}]},
                )
                with (
                    patch.object(runner, "list_agents", return_value=[agent]),
                    patch.object(runner, "inspect", return_value=inspected_perm),
                    self.assertRaises(ValueError),
                ):
                    _members(st, runner, strict=True, store=store)


class ArchiveTests(unittest.TestCase):
    setUp = cleanup.CleanupTests.setUp
    cli = cleanup.CleanupTests.cli

    def enable(self, pause="implementing", **kwargs):
        cfg = Path(self.args[-1])
        data = json.loads(cfg.read_text())
        data["defaults"]["runner"]["archive_agent_on_done"] = True
        cfg.write_text(json.dumps(data))
        st = self.store.load_state()
        st.archive_agent_on_done = True
        self.store.save_state(st)
        self.h.set_behavior(dict(observe_stage=str(self.directory / "state.json"),
                                 needs_human_once=[self.rid + ":" + pause], **kwargs))

    def calls(self):
        path = self.h.state_dir / "stages.jsonl"
        return [json.loads(s) for s in path.read_text().splitlines()] if path.exists() else []

    def test_pause_preserves_agent(self):
        self.enable()
        self.assertEqual(self.cli("run")["state"], "WAITING_HUMAN")
        self.assertEqual(self.calls(), [])
        row, = self.store.load_state().stage_archives
        self.assertEqual(row.decision, "held")
        self.assertTrue(Path(row.result_path).is_file())

    def test_retry_is_idempotent(self):
        self.enable("reviewing")
        self.assertEqual(self.cli("run")["state"], "WAITING_HUMAN")
        call, = self.calls()
        self.assertEqual(call["state"]["state"], "VERIFYING")
        self.assertIsNone(call["state"]["active_agent"])
        self.assertEqual(call["state"]["stage_archives"][0]["paseo"], "archiving")
        row = self.store.load_state().stage_archives[0]
        self.assertEqual((row.paseo, row.codex), ("confirmed", "unobservable"))
        self.assertNotIn(row.token, json.dumps(self.cli("status")))
        self.cli("abort")
        self.cli("retry-cleanup")
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(len(self.h.read_run_events()), 2)

    def test_lost_receipt_does_not_repeat(self):
        self.enable("reviewing", lose_stage_ack=True)
        self.cli("run")
        self.assertEqual(self.store.load_state().stage_archives[0].paseo, "uncertain")
        self.cli("abort")
        self.cli("retry-cleanup")
        self.assertEqual(len(self.calls()), 1)

    def test_failed_save_preserves_agent(self):
        self.enable("reviewing")
        cfg = load_run_repo_config(self.store.load_intake(), Path(self.args[-1]))
        save = self.store.save_state

        def fail(st):
            if st.state == State.VERIFYING:
                raise OSError("storage failed")
            save(st)

        with (
            patch.dict(os.environ, self.h.make_env(), clear=True),
            patch.object(self.store, "save_state", side_effect=fail),
            self.assertRaises(OSError),
        ):
            FactoryEngine(self.store, cfg, *_build_runtime_adapters(cfg)).run_until_pause()
        self.assertEqual(self.calls(), [])
        self.assertTrue(Path(self.store.load_state().active_agent.result_path).is_file())

    def test_resume_rechecks_held_and_protects_former_caller(self):
        self.enable()
        self.cli("run")
        paused = self.store.load_state()
        old, = paused.stage_archives
        paused.caller_agent_id = "former-caller"
        self.store.save_state(paused)
        self.cli("resume", "--note", "approved", "--notify-agent", "new-caller")
        self.enable("reviewing")
        self.cli("run")
        current = self.store.load_state()
        self.assertEqual(set(current.protected_agent_ids), {"former-caller", "new-caller"})
        self.assertNotIn("former-caller", json.dumps(self.cli("status")))
        self.assertEqual([r.paseo for r in current.stage_archives], ["confirmed", "confirmed", "pending"])
        self.assertEqual(json.loads(Path(old.result_path).read_text())["status"], "needs_human")
        self.assertEqual(len({r.result_path for r in current.stage_archives}), 3)

    def test_terminal_cleanup_blocks_changed_token_even_when_disabled(self):
        paused = cleanup.CleanupTests.pause(self)
        aid, = paused.paseo_workspace.agent_ids
        path = self.h.state_dir / "agents" / (aid + ".json")
        agent = json.loads(path.read_text())
        agent["labels"]["factory_dispatch"] = "swapped-token"
        path.write_text(json.dumps(agent))
        self.cli("abort")
        self.assertTrue(Path(paused.worktree_path).is_dir())
        self.assertTrue((self.h.state_dir / (paused.paseo_workspace.workspace_id + ".json")).is_file())

    def interrupt(self, after_receipt):
        self.enable("reviewing")
        cfg = load_run_repo_config(self.store.load_intake(), Path(self.args[-1]))
        save = self.store.save_state

        def die(st):
            save(st)
            if (st.stage_archives and st.stage_archives[0].paseo == "archiving"
                    and bool(st.stage_archives[0].receipt) == after_receipt):
                raise SystemExit(1)

        with (
            patch.dict(os.environ, self.h.make_env(), clear=True),
            patch.object(self.store, "save_state", side_effect=die),
            self.assertRaises(SystemExit),
        ):
            FactoryEngine(self.store, cfg, *_build_runtime_adapters(cfg)).run_until_pause()
        self.assertEqual(len(self.calls()), int(after_receipt))
        self.assertEqual(len(self.h.read_run_events()), 1)
        return cfg

    def test_archive_inspection_budget(self):
        from factory.stage_archive import reconcile_archives

        cfg = self.interrupt(False)
        state = self.store.load_state()
        with patch.dict(os.environ, self.h.make_env(), clear=True):
            runner, _ = _build_runtime_adapters(cfg)
            with patch.object(runner, "inspect", wraps=runner.inspect) as inspect:
                reconcile_archives(self.store, cfg, state, runner)
        self.assertEqual(state.stage_archives[0].paseo, "confirmed")
        self.assertEqual(inspect.call_count, 2)

    def test_crash_before_command_then_drift_blocks_archive(self):
        from factory.stage_archive import reconcile_archives
        cfg = self.interrupt(False)
        state = self.store.load_state()
        row, = state.stage_archives
        path = self.h.state_dir / "agents" / (row.agent_id + ".json")
        agent = json.loads(path.read_text())
        outsider = path.with_name("other-person.json")
        with self.store.acquire_lock(), patch.dict(os.environ, self.h.make_env(), clear=True):
            runner, _ = _build_runtime_adapters(cfg)
            for labels in ({}, agent["labels"]):
                outsider.write_text(json.dumps(dict(agent, agent_id="other-person", labels=labels)))
                reconcile_archives(self.store, cfg, state, runner)
                self.assertFalse(self.calls())
                outsider.unlink()
            evidence = Path(row.result_path)
            data = evidence.read_bytes()
            evidence.write_bytes(b"{}")
            reconcile_archives(self.store, cfg, state, runner)
            self.assertFalse(self.calls())
            evidence.write_bytes(data)
            reconcile_archives(self.store, cfg, state, runner)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(len(self.h.read_run_events()), 1)
        self.assertEqual(self.store.load_state().stage_archives[0].paseo, "confirmed")

    def test_crash_after_receipt_recovers_without_repeating_archive(self):
        self.interrupt(True)
        self.cli("run")
        self.assertEqual(self.store.load_state().stage_archives[0].paseo, "confirmed")
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(len(self.h.read_run_events()), 2)

    def test_unbound_stub_abort_preserves_former_recipient(self):
        from factory.cli_stubs import StubRunner
        from factory.engine_cleanup import abort_locked
        from factory.models import ActiveAgentRef

        cfg = load_run_repo_config(self.store.load_intake(), Path(self.args[-1]))
        runner = StubRunner()
        with self.store.acquire_lock(), patch.object(runner, "stop") as stop:
            state = self.store.load_state()
            state.state = State.PLANNING
            state.active_agent = ActiveAgentRef("former-caller", State.PLANNING)
            state.protected_agent_ids.append("former-caller")
            self.store.save_state(state)
            aborted, _ = abort_locked(self.store, cfg, runner, "cancel")
            self.assertEqual(aborted.state, State.ABORTED)
            stop.assert_not_called()

    def test_former_recipient_blocks_stop_and_workspace_archive(self):
        from factory.models import ActiveAgentRef
        paused = cleanup.CleanupTests.pause(self)
        aid, = paused.paseo_workspace.agent_ids
        path = self.h.state_dir / "agents" / (aid + ".json")
        path.write_text(json.dumps(dict(json.loads(path.read_text()), status="running")))
        paused.active_agent = ActiveAgentRef(aid, State.PLANNING)
        paused.protected_agent_ids.append(aid)
        self.store.save_state(paused)
        self.cli("abort")
        self.cli("retry-cleanup")
        self.assertEqual(json.loads(path.read_text())["status"], "running")
        self.assertTrue(Path(paused.worktree_path).is_dir())
        self.assertFalse((self.h.state_dir / (paused.paseo_workspace.workspace_id + ".archived")).exists())

    def test_receipt_rejects_conflicting_aliases(self):
        from factory.runner.base import RunnerError
        from factory.runner.paseo_payloads import stage_receipt
        for conflict in (dict(ArchivedAt="other"), dict(Status="failed"), dict(archived=False)):
            data = dict(agentId="verified-id", status="archived", archivedAt="stamp", **conflict)
            with self.subTest(conflict=conflict), self.assertRaises(RunnerError):
                stage_receipt(json.dumps(data), "verified-id")

    def test_same_path_tree_swap_during_inspect_retains_both_drafts(self):
        from factory.stage_archive import reconcile_archives
        from tests.test_origin_agent_binding_e2e import _run_git
        cfg = self.interrupt(False)
        state = self.store.load_state()
        wt = Path(state.worktree_path)
        original = wt.with_name("original")
        (wt / "saved").write_text("original")
        with self.store.acquire_lock(), patch.dict(os.environ, self.h.make_env(), clear=True):
            runner, _ = _build_runtime_adapters(cfg)
            inspect = runner.inspect

            def replace_tree(aid):
                data = inspect(aid)
                _run_git(self.repo, "worktree", "move", str(wt), str(original))
                _run_git(original, "switch", "--detach")
                _run_git(self.repo, "worktree", "add", str(wt), state.branch)
                (wt / "saved").write_text("replacement")
                return data

            with patch.object(runner, "inspect", side_effect=replace_tree):
                reconcile_archives(self.store, cfg, state, runner)
        self.cli("abort")
        self.cli("retry-cleanup")
        self.assertEqual(self.calls(), [])
        self.assertEqual(len(self.h.read_run_events()), 1)
        self.assertEqual((wt / "saved").read_text(), "replacement")
        self.assertEqual((original / "saved").read_text(), "original")


class ArchiveDecisionTests(unittest.TestCase):
    def test_review_without_status(self):
        from factory.archive_models import StageArchive
        from factory.models import RunState
        from factory.stage_archive import decide_archives

        for target, event, expected in ((State.CI_WAITING, "review_passed", "eligible"),
                                        (State.RESOLVING, "review_failed", "eligible"),
                                        (State.ESCALATED, "escalate", "held")):
            row = StageArchive("agent", State.REVIEWING, None, 1, "ws", "token", "path", "hash", "", "reviewing")
            st = RunState("run", "repo", target, stage_archives=[row])
            st.history = [{"from": "REVIEWING", "to": target.value, "event": event}]
            decide_archives(st, State.REVIEWING, 0)
            self.assertEqual(row.decision, expected)

    def test_automatic_rework_requires_evidence_and_real_transition(self):
        from factory.archive_models import StageArchive
        from factory.models import RunState
        from factory.stage_archive import decide_archives
        from factory.states import VerifySubstep
        for status, target, decision in (
            ("failed", State.IMPLEMENTING, "eligible"),
            ("unknown", State.IMPLEMENTING, "held"),
            ("failed", State.ESCALATED, "held"),
        ):
            with self.subTest(status=status, target=target):
                st = RunState("run", "repo", target)
                row = StageArchive("agent", State.VERIFYING, VerifySubstep.AUDIT_AND_WIKI, 1,
                                   "ws", "token", "result", "digest", status, "verifying_audit")
                st.stage_archives = [row]
                st.history = [{"from": "VERIFYING", "to": target.value, "event": "verifying_failed"}]
                decide_archives(st, State.VERIFYING, 0)
                self.assertEqual(row.decision, decision)

    def test_invalid_human_payload_cannot_be_reclassified_on_retry(self):
        from dataclasses import replace
        from uuid import uuid4

        from factory.archive_models import StageArchive
        from factory.models import RunState
        from factory.stage_archive import decide_archives
        st = RunState("run", "repo", State.ESCALATED)
        old = StageArchive("agent", State.RESOLVING, None, 1,
                           "ws", "token", "result", "digest", "needs_human", "resolving")
        new = replace(old, agent_id="another", token=uuid4().hex, round_num=2, status="resolved")
        st.stage_archives = [old]
        st.history = [{"from": "RESOLVING", "to": "ESCALATED", "event": "escalate"}]
        decide_archives(st, State.RESOLVING, 0)
        st.stage_archives.append(new)
        st.state = State.REVERIFYING
        st.history.append({"from": "RESOLVING", "to": "REVERIFYING", "event": "resolved"})
        decide_archives(st, State.RESOLVING, 1)
        self.assertEqual((old.decision, new.decision), ("held", "eligible"))


class CleanupRevisionTests(unittest.TestCase):
    setUp = cleanup.CleanupTests.setUp
    cli = cleanup.CleanupTests.cli
    pause = cleanup.CleanupTests.pause
    enable = ArchiveTests.enable
    calls = ArchiveTests.calls

    def test_changed_server_blocks_stop_and_archive(self):
        from factory.models import ActiveAgentRef
        st = self.pause()
        ws = st.paseo_workspace
        ws.server_id = "server-original"
        path = self.h.state_dir / (ws.workspace_id + ".json")
        path.write_text(json.dumps(dict(json.loads(path.read_text()), serverId="server-replacement")))
        aid, = ws.agent_ids
        agent = self.h.state_dir / "agents" / (aid + ".json")
        agent.write_text(json.dumps(dict(json.loads(agent.read_text()), status="running")))
        st.active_agent = ActiveAgentRef(aid, State.PLANNING)
        self.store.save_state(st)
        self.cli("abort")
        self.cli("retry-cleanup")
        self.assertEqual(json.loads(agent.read_text())["status"], "running")
        self.assertTrue(path.is_file())
        self.assertTrue(Path(st.worktree_path).is_dir())

    def test_alias_conflict_blocks_workspace_archive(self):
        st = self.pause()
        path = self.h.state_dir / (st.paseo_workspace.workspace_id + ".json")
        path.write_text(json.dumps(dict(json.loads(path.read_text()), WorkspaceId="unrelated")))
        self.cli("abort")
        self.assertTrue(path.is_file())
        self.assertTrue(Path(st.worktree_path).is_dir())

    def test_zero_counters_without_closed_members_preserve_tree(self):
        st = self.pause()
        self.h.set_behavior({"leave_members_open": True})
        self.cli("abort")
        self.assertFalse(self.cli("retry-cleanup")["ok"])
        self.assertEqual(self.store.load_state().paseo_workspace.error, "PASEO_RECHECK_FAILED")
        self.assertTrue(Path(st.worktree_path).is_dir())

    def test_snapshot_error_preserves_active_and_result_until_recovery(self):
        self.enable()
        cfg = load_run_repo_config(self.store.load_intake(), Path(self.args[-1]))
        with (
            patch.dict(os.environ, self.h.make_env(), clear=True),
            patch("factory.stage_archive._write_evidence_snapshot", side_effect=OSError("private-error")),
        ):
            FactoryEngine(self.store, cfg, *_build_runtime_adapters(cfg)).run_until_pause()
        st = self.store.load_state()
        self.assertEqual(st.state, State.ESCALATED)
        path = Path(st.active_agent.result_path)
        self.assertIn(str(path), st.escalation.evidence_paths)
        self.assertNotIn("private-error", st.escalation.reason)
        self.assertEqual(json.loads(path.read_text())["status"], "needs_human")
        self.cli("resume", "--note", "storage restored")
        self.assertEqual(self.cli("run")["state"], "WAITING_HUMAN")
        self.assertEqual(self.calls(), [])
        self.assertEqual(len(self.h.read_run_events()), 1)
        row, = self.store.load_state().stage_archives
        self.assertEqual(json.loads(Path(row.result_path).read_text())["status"], "needs_human")
