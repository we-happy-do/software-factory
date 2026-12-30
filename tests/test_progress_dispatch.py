"""Saved transitions, ordered delivery and failure isolation at the worker boundary."""

import fcntl
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from factory import machine
from factory.concurrency_models import PhaseWaitState
from factory.engine import FactoryEngine
from factory.execution import Observation
from factory.git_ops import current_head_sha
from factory.models import (
    ActiveAgentRef,
    AgentStatus,
    CIStatus,
    CSRResolveOutcome,
    CSRReviewOutcome,
    PaseoWorkspace,
    PendingDispatch,
)
from factory.queue_scheduler import park_resumed_in_queue
from factory.states import State, VerifySubstep
from tests.test_engine_e2e import (
    StubRunner,
    StubSCM,
    _create_temp_git_env,
    _make_repo_cfg,
    _seed_frozen_run,
    _write_csr_artifacts,
)


def _happy(spec, result, aid):
    stage = spec.labels["factory_stage"]
    wt = Path(spec.cwd)
    if stage == "implementing":
        (wt / "README.md").write_text("implemented", encoding="utf8")
        return {"status": "completed", "modified_working_tree": True}
    if stage == "reviewing":
        csr = result.parent / aid
        _, final = _write_csr_artifacts(csr, head_sha=current_head_sha(wt), merge_allowed=True)
        return {"status": "completed", "csr_run_dir": str(csr), "final_json_path": str(final)}
    return {"status": "passed", "commit_message": "feat(demo): deliver"}


class DispatchTests(unittest.TestCase):
    def engine(self, handler=_happy):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        origin, repo, csr = _create_temp_git_env(Path(tmp.name))
        store, _, st = _seed_frozen_run(repo, ui_touched=False)
        st.caller_agent_id = "caller"
        st.origin_agent_id = "origin"
        store.save_state(st)
        cfg = _make_repo_cfg(repo, csr, ui=False)
        return FactoryEngine(store, cfg, StubRunner(handler), StubSCM(origin), queue_dir=Path(tmp.name) / "queue",
                             sleep_fn=lambda _: None)

    def planning_dispatch(self):
        from factory.progress_dispatch import ProgressDispatch
        engine = self.engine()
        store = engine.store
        st = store.load_state()
        st.state = State.WORKSPACE_READY
        dispatch = ProgressDispatch(store, engine.repo_cfg, store.load_intake(), engine.runner)
        self.addCleanup(dispatch.close)
        return engine, dispatch, machine.start_planning(st)

    def test_first_evidence_or_deadline(self):
        for delay in (0.249, 0.250, 0.251):
            with self.subTest(delay=delay):
                engine, dispatch, st = self.planning_dispatch()
                now = [0.0]
                with mock.patch("factory.progress_dispatch.monotonic", lambda now=now: now[0]):
                    dispatch.submit(st)
                    st.pending_dispatch = PendingDispatch("secret", st.state, None, 1, "codex", "path")
                    dispatch.observe(st, Observation("alive", "starting", fresh=True, consistent=True))
                    receipt = st.pending_dispatch.token
                    st.pending_dispatch = None
                    st.active_agent = ActiveAgentRef("first-agent", st.state, dispatch_token=receipt)
                    now[0] = delay
                    dispatch.observe(st, Observation("alive", "agent", "running", fresh=True, consistent=True))
                    dispatch.close()
                [(caller, msg, _)] = engine.runner.sent_messages
                self.assertEqual(caller, "caller")
                self.assertNotIn("secret", msg)
                if delay < 0.250:
                    self.assertIn("first-agent", msg)
                    self.assertIn("主体：阶段代理", msg)
                    self.assertIn("正在规划", msg)
                else:
                    self.assertIn("等待回执", msg)
                    self.assertNotIn("进行中", msg)
                    self.assertNotIn("first-agent", msg)

    def test_next_round_cannot_fill_previous(self):
        engine, dispatch, st = self.planning_dispatch()
        blocked, release = threading.Event(), threading.Event()
        send = engine.runner.send_message

        def hold(*args, **kwargs):
            blocked.set()
            release.wait(3)
            send(*args, **kwargs)

        engine.runner.send_message = hold
        obs = Observation("alive", "agent", "running", fresh=True, consistent=True)
        try:
            dispatch.submit(st)
            st.active_agent = ActiveAgentRef("A", st.state)
            dispatch.observe(st, obs)
            self.assertTrue(blocked.wait(1))
            st.active_agent = None
            st.history.extend([{"from": "PLANNING"}, dict(st.history[-1])])
            dispatch.submit(st)
            st.caller_agent_id = "changed"
            st.active_agent = ActiveAgentRef("old-agent", st.state, round_num=2)
            dispatch.observe(st, obs)
            st.history.extend([{"from": "PLANNING"}, dict(st.history[-1])])
            st.active_agent = ActiveAgentRef("new-agent", st.state, round_num=3)
            dispatch.observe(st, obs)
        finally:
            release.set()
            dispatch.close()
        self.assertEqual(len(engine.runner.sent_messages), 2)
        caller, msg, _ = engine.runner.sent_messages[-1]
        self.assertEqual(caller, "caller")
        self.assertIn("上次观测", msg)
        self.assertNotIn("正在", msg)
        self.assertNotIn("进行中", msg)
        self.assertNotIn("new-agent", msg)
        self.assertNotIn("paseo://", msg)

    def test_fifo_delay_expires_confirmed_action_without_transition(self):
        engine, dispatch, st = self.planning_dispatch()
        blocked, release = threading.Event(), threading.Event()

        def hold(*_):
            blocked.set()
            release.wait(3)

        engine.runner.send_hook = hold
        obs = Observation("alive", "agent", "running", fresh=True, consistent=True)
        now = [0.0]
        with mock.patch("factory.progress_dispatch.monotonic", lambda: now[0]):
            try:
                dispatch.submit(st)
                st.active_agent = ActiveAgentRef("first", st.state)
                dispatch.observe(st, obs)
                self.assertTrue(blocked.wait(1))
                st.active_agent = None
                st.history.extend([{"from": "PLANNING"}, dict(st.history[-1])])
                dispatch.submit(st)
                st.active_agent = ActiveAgentRef("delayed", st.state, round_num=2)
                now[0] = 0.100
                dispatch.observe(st, obs)
                now[0] = 0.251
            finally:
                release.set()
                dispatch.close()
        [_, (_, msg, _)] = engine.runner.sent_messages
        self.assertIn("上次观测", msg)
        self.assertIn("规划", msg)
        for text in ("等待回执", "正在", "进行中", "paseo://", "delayed"):
            self.assertNotIn(text, msg)

    def test_same_observation_in_three_views(self):
        from types import SimpleNamespace

        from factory.navigation import TargetProof
        from factory.overview import _row
        from factory.queue_relay_helpers import build_run_status_payload

        engine, dispatch, st = self.planning_dispatch()
        st.worktree_path = "/checkout"
        st.paseo_workspace = PaseoWorkspace(
            st.run_id, "target", "/main", st.worktree_path, "title", phase="bound",
            project_id="project", workspace_id="workspace01", receipt_id="workspace01", server_id="server01",
        )
        dispatch.submit(st)
        st.active_agent = ActiveAgentRef("inspected-id", st.state, dispatch_token=st.run_id)
        st.paseo_workspace.agent_ids = [st.active_agent.agent_id]
        obs = Observation("alive", "agent", "running", "已核实名", fresh=True, consistent=True, parent="verified")
        proof = TargetProof("verified", "server01", "workspace01", "inspected-id", "verified")
        args = SimpleNamespace(pending=False, history=False, budgets=True)
        with mock.patch("factory.navigation.CAPABILITIES", frozenset(("agent",))):
            dispatch.observe(st, obs, proof)
            dispatch.close()
            payload = build_run_status_payload(st, engine.repo_cfg, obs=obs, proof=proof)
        with mock.patch("factory.overview._observation", return_value=obs):
            row = _row(st, engine.store.load_intake(), engine.repo_cfg, str(engine.store.run_dir), args, {})
        [(_, msg, _)] = engine.runner.sent_messages
        self.assertEqual(row["execution"], payload["execution"])
        self.assertIn(payload["navigation"]["links"]["agent"], msg)
        self.assertIn("主体：阶段代理", msg)
        self.assertEqual(row["execution"]["actor"], "agent")
        for field in ("action", "agent_id", "name"):
            self.assertIn(row["execution"][field], msg)
        for item in row["budgets"]:
            line = "| {label} | {used} / {limit} |".format(**item)
            self.assertIn(line, msg)
            self.assertIn(line, payload["progress"]["tables"])

    def test_first_binding(self):
        engine, dispatch, st = self.planning_dispatch()
        st.worktree_path = "/checkout"
        st.management_mode = "project"
        dispatch.submit(st)
        st.active_agent = ActiveAgentRef("first-agent", st.state, dispatch_token=st.run_id)
        st.paseo_workspace = PaseoWorkspace(
            st.run_id, "target", "/main", st.worktree_path, "新工作区", phase="bound",
            project_id="project", workspace_id="workspace-123", receipt_id="workspace-123",
            agent_ids=["first-agent"], dispatch_tokens={"first-agent": st.run_id},
        )
        dispatch.observe(st, Observation("alive", "agent", "running", fresh=True, consistent=True))
        st.paseo_workspace.title = "later"
        dispatch.close()
        [(_, msg, _)] = engine.runner.sent_messages
        self.assertIn("新工作区", msg)
        self.assertIn("workspace-123", msg)

    def test_existing_binding_must_still_match_when_inspected(self):
        for change in ({}, {"phase": "creating"}, {"receipt_id": "changed"}, {"agent_ids": []},
                       {"dispatch_tokens": {"inspected-id": "changed"}}):
            with self.subTest(change=change):
                engine, dispatch, st = self.planning_dispatch()
                st.worktree_path = "/checkout"
                st.paseo_workspace = PaseoWorkspace(
                    st.run_id, "target", "/main", st.worktree_path, "title", phase="bound",
                    project_id="project", workspace_id="ws", receipt_id="ws", server_id="server",
                )
                dispatch.submit(st)
                st.pending_dispatch = PendingDispatch(st.run_id, st.state, None, 1, "codex", "path")
                dispatch.observe(st, Observation())
                st.pending_dispatch = None
                st.active_agent = ActiveAgentRef("inspected-id", st.state, dispatch_token=st.run_id)
                st.paseo_workspace.agent_ids = [st.active_agent.agent_id]
                for key, value in change.items():
                    setattr(st.paseo_workspace, key, value)
                dispatch.observe(st, Observation("alive", "agent", "running", fresh=True, consistent=True))
                dispatch.close()
                [(_, msg, _)] = engine.runner.sent_messages
                self.assertEqual("inspected-id" in msg, not change)

    def test_changed_dispatch_token_cannot_supply_receipt(self):
        engine, dispatch, st = self.planning_dispatch()
        dispatch.submit(st)
        st.pending_dispatch = PendingDispatch("original", st.state, None, 1, "codex", "path")
        dispatch.observe(st, Observation())
        st.pending_dispatch = None
        st.active_agent = ActiveAgentRef("wrong-agent", st.state, dispatch_token=st.run_id)
        dispatch.observe(st, Observation("alive", "agent", "running", fresh=True, consistent=True))
        dispatch.close()
        [(_, msg, _)] = engine.runner.sent_messages
        self.assertNotIn("wrong-agent", msg)
        engine.runner.sent_messages.clear()
        from factory.progress_dispatch import ProgressDispatch
        replay = ProgressDispatch(engine.store, engine.repo_cfg, engine.store.load_intake(), engine.runner)
        replay.submit(st)
        replay.close()
        self.assertEqual(engine.runner.sent_messages, [])

    def test_probe_wait_reaches_claimed_transition(self):
        engine = self.engine()
        sent = threading.Event()
        engine.runner.send_hook = lambda *_: sent.set()
        step = engine._step

        def wait_for_slot(ctx, st):
            if st.state != State.PLANNING:
                return step(ctx, st)
            st.phase_wait = PhaseWaitState("WAITING_VERIFY_SLOT")
            engine._save_state(st)
            engine.probe.record(st, "WAITING_VERIFY_SLOT")
            self.assertTrue(sent.wait(2))
            raise KeyboardInterrupt

        with mock.patch.object(engine, "_step", wait_for_slot), self.assertRaises(KeyboardInterrupt):
            engine.run_until_pause()
        [(_, msg, _)] = engine.runner.sent_messages
        self.assertIn("等待验证槽", msg)

    def test_saved_edges_only(self):
        engine = self.engine()
        store = engine.store
        save = store.save_state

        def fail_planning(st):
            if st.state == State.PLANNING:
                raise OSError("save failed")
            save(st)

        with mock.patch.object(store, "save_state", fail_planning), self.assertRaisesRegex(OSError, "save failed"):
            engine.run_until_pause()
        self.assertEqual(engine.runner.sent_messages, [])

        from factory.progress_dispatch import ProgressDispatch
        saved, submitted = [], []
        submit = ProgressDispatch.submit

        def record(dispatch, st):
            disk = store.load_state()
            saved.append((disk.state, len(disk.history)))
            submitted.append((st.state, len(st.history)))
            submit(dispatch, st)

        now = [0.0]
        engine.clock_fn = lambda: now[0]
        engine.scm.ci_queue = [lambda sha: CIStatus(sha, "PENDING")] * 3
        step = engine._step

        def refresh(ctx, st):
            if st.state == State.PLANNING:
                for i in range(3):
                    st.phase_wait = PhaseWaitState("WAITING_GROUP_LOCK", reason=str(i))
                    engine._save_state(st)
                st.phase_wait = None
                now[0] += 3600
            return step(ctx, st)

        with mock.patch.object(ProgressDispatch, "submit", record), mock.patch.object(engine, "_step", refresh):
            self.assertEqual(engine.run_until_pause().state, State.MERGED)
        self.assertEqual(saved, submitted)
        self.assertEqual(len(set(saved)), len(saved))
        self.assertEqual(len(engine.runner.sent_messages), 7)
        self.assertFalse(engine.scm.ci_queue)

    def test_delivery_sequence(self):
        stages = ["规划", "开发", "初验", "第一轮审查", "远端 CI", "合入终检", "最终合入"]
        completed = [("准备工作区", "已准备"), ("规划", "已完成"), ("开发", "已完成"), ("初验", "通过"),
                     ("建 PR", "已创建"), ("第一轮审查", "通过，评分 96"), ("远端 CI", "通过")]
        pending = ["开发", "初验", "建 PR", "审查", "远端 CI", "最终合入"]
        for with_pr in (False, True):
            engine = self.engine()
            if with_pr:
                engine.repo_cfg.paseo_notify_events.append("PR_OPENED")
            self.assertEqual(engine.run_until_pause().state, State.MERGED)
            engine.run_until_pause()
            sent = engine.runner.sent_messages
            events = ["PROGRESS"] * 6 + ["MERGED"]
            if with_pr:
                events[3] = "PR_OPENED"
            self.assertEqual([m.split()[1] for _, m, _ in sent], events)
            for i, (target, msg, behavior) in enumerate(sent):
                self.assertEqual((target, behavior), ("caller", "queue"))
                self.assertIn(stages[i] if i < 6 else "已合入", msg.splitlines()[0])
                self.assertIn("demo · Add toolbar filter presets" if i < 3 else
                              "[PR #101](https://github.com/example/demo/pull/101)", msg)
                rows = [f"| {label} | ✅ {value} |" for label, value in completed[:[1, 2, 3, 5, 6, 7, 7][i]]]
                detail = "当时进入" if "上次观测" in msg else "进行中"
                rows.append(f"| {stages[i]} | 🔄 {detail} |" if i < 6 else "| 最终合入 | ✅ 已合入 |")
                rows.extend(f"| {label} | ⏳ 待完成 |" for label in pending[[0, 1, 2, 4, 5, 5, 6][i]:])
                self.assertEqual(msg.split("| --- | --- |")[1].strip().splitlines()[0:-2], rows)
                self.assertEqual(msg.split("| --- | --- |")[2].strip().split("\n\n")[0].splitlines(), [
                    "| 开发返工 | 0 / 2 |", "| 审查返工 | 0 / 3 |", "| 本地修复 | 0 / 2 |",
                    "| CI 修复 | 0 / 2 |", "| 变基 | 0 / 2 |",
                ])

    def test_queued_reattach_is_silent_until_next_transition(self):
        def interrupt():
            raise KeyboardInterrupt

        for queued in (False, True):
            with self.subTest(queued=queued):
                engine = self.engine()
                store, runner = engine.store, engine.runner
                ready = machine.on_workspace_ready(
                    store.load_state(), worktree_path=str(engine.repo_cfg.root),
                    branch="factory/reattach", created_worktree_by_factory=False,
                )
                planning = machine.start_planning(ready)
                planning.active_agent = ActiveAgentRef("A", State.PLANNING)
                paused = machine.escalate(planning, "WORKER_CRASHED", "crash", [])
                resumed = machine.apply_resume(paused, engine.repo_cfg)
                store.save_state(park_resumed_in_queue(paused, resumed, queued_at="now") if queued else resumed)
                runner.agents["A"] = AgentStatus("A", "running")
                runner.wait_hooks["A"] = interrupt
                with self.assertRaises(KeyboardInterrupt):
                    engine.run_until_pause()
                self.assertEqual(runner.launches, [])
                self.assertEqual([aid for aid, _ in runner.wait_calls], ["A"])
                self.assertEqual(runner.sent_messages, [])
                self.assertFalse(list(store.logs_dir.glob("*.claimed")))

    def test_resume_and_replay(self):
        for outcome, event in (({"status": "needs_human", "summary": "clarify"}, "WAITING_HUMAN"),
                               ("timeout", "ESCALATED")):
            engine = self.engine(lambda *_, outcome=outcome: outcome)
            paused = engine.run_until_pause()
            engine.run_until_pause()
            engine.store.save_state(machine.apply_resume(paused, engine.repo_cfg))
            with mock.patch.object(engine, "_step", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                engine.run_until_pause()
            engine.run_until_pause()
            engine.run_until_pause()
            self.assertEqual([m.split()[1] for _, m, _ in engine.runner.sent_messages],
                             ["PROGRESS", event, "PROGRESS", event])

    def test_dispatch_init_failure_preserves_delivery_and_final_callback(self):
        for target in ("factory.progress_dispatch.Queue", "factory.progress_dispatch.Event",
                       "factory.engine.ProgressDispatch"):
            with self.subTest(target=target):
                engine = self.engine()
                with mock.patch(target, side_effect=RuntimeError("dispatcher init failed")) as injected:
                    result = engine.run_until_pause()
                injected.assert_called_once()
                self.assertEqual(result.state, State.MERGED)
                self.assertEqual(engine.store.load_state().state, State.MERGED)
                self.assertTrue((engine.store.run_dir / "delivery-report.md").is_file())
                self.assertEqual([msg.split()[1] for _, msg, _ in engine.runner.sent_messages], ["MERGED"])
                log = (engine.store.logs_dir / "notify.log").read_text(encoding="utf8")
                self.assertIn("dispatcher init failed", log)

    def test_fault_isolation(self):
        def run(fault):
            engine = self.engine(lambda spec, *_: "timeout" if spec.labels["factory_stage"] == "implementing"
                                 else {"status": "completed", "commit_message": "feat(demo): timeout"})
            if fault == "send":
                engine.runner.send_error = RuntimeError("offline")
                (engine.store.logs_dir / "notify.log").mkdir()
            with mock.patch("factory.reporting.send_desktop_notification") as desk:
                if fault in ("send", None):
                    result = engine.run_until_pause()
                else:
                    with mock.patch(fault, side_effect=RuntimeError("broken")) as injected:
                        result = engine.run_until_pause()
                        self.assertTrue(injected.called)
            self.assertEqual(result.escalation.code, "STAGE_TIMEOUT")
            return (result.state, result.budgets, engine.runner.wait_calls, engine.runner.stopped,
                    engine.runner.archived, desk.call_count)

        control = run(None)
        for fault in ("send", "factory.progress_dispatch.select_event", "factory.reporting.claim_notification",
                      "factory.reporting.render_paseo_callback_message", "factory.progress_dispatch.Thread.start",
                      "factory.progress_dispatch.Queue.put_nowait"):
            with self.subTest(fault=fault):
                self.assertEqual(run(fault), control)

    def test_ineligible_events_leave_no_claim(self):
        from factory.progress_dispatch import ProgressDispatch
        engine = self.engine()
        cfg, store = engine.repo_cfg, engine.store
        st = store.load_state()
        st.state = State.WORKSPACE_READY
        st = machine.start_planning(st)
        for events, interval, caller, runner in [
            ([], 300, "caller", engine.runner),
            (["UNKNOWN"], 300, "caller", engine.runner),
            (["HEARTBEAT"], 0, "caller", engine.runner),
            (["MERGED"], 300, "caller", engine.runner),
            (["PROGRESS"], 300, None, engine.runner),
            (["PROGRESS"], 300, "caller", object()),
            (["HEARTBEAT"], 300, "caller", engine.runner),
        ]:
            cfg.paseo_notify_events = events
            cfg.heartbeat_interval_sec = interval
            st.caller_agent_id = caller
            self.assertFalse(list(store.logs_dir.glob("*.claimed")))
            dispatch = ProgressDispatch(store, cfg, store.load_intake(), runner)
            dispatch.submit(st)
            dispatch.close()
        self.assertEqual([m.split()[1] for _, m, _ in engine.runner.sent_messages], ["PROGRESS"])

    def test_retry_history(self):
        from factory.progress_dispatch import ProgressDispatch
        engine = self.engine()
        cfg, store = engine.repo_cfg, engine.store
        dispatch = ProgressDispatch(store, cfg, store.load_intake(), engine.runner)
        st = store.load_state()
        st.state = State.VERIFYING
        dispatch.submit(machine.on_verifying_step_done(st, substep=VerifySubstep.AUDIT_AND_WIKI,
                                                       passed=False, repo_cfg=cfg))
        st.state = State.PR_OPENING
        st = machine.on_pr_opened(st, pr_number=1, pr_url="https://example.com", head_sha="same")
        st = machine.on_review_done(st, CSRReviewOutcome("same", False), cfg)
        st = machine.on_resolve_done(st, CSRResolveOutcome("dismissed_only"), "tree", cfg)
        dispatch.submit(st)
        st.budgets.local_fix_rounds = 1
        st = machine.on_review_done(st, CSRReviewOutcome("same", False), cfg)
        dispatch.submit(st)
        st = machine.on_resolve_done(st, CSRResolveOutcome("dismissed_only"), "tree", cfg)
        st = machine.on_review_done(st, CSRReviewOutcome("same", True), cfg)
        st = machine.on_ci_result(st, ci_status=CIStatus("same", "FAILURE"), repo_cfg=cfg)
        st = machine.on_ci_fix_done(st, tree_fp="fixed")
        dispatch.submit(machine.on_reverify_done(st, passed=False, repo_cfg=cfg, tree_fp="other"))
        dispatch.close()
        rollback, dismissed, reset, retry = [msg for _, msg, _ in engine.runner.sent_messages]
        self.assertIn("| 开发返工 | 🔄", rollback)
        self.assertIn("| 第二轮审查 | 🔄", dismissed)
        self.assertIn("| 本地修复 | 0 / 2", reset)
        self.assertIn("| CI 修复 | 2 / 2", retry)

    def test_progress_send_isolates_caller_environment(self):
        from factory.runner.paseo import PaseoRunner

        engine = self.engine(lambda *_: {"status": "needs_human", "summary": "clarify"})
        cli = engine.store.logs_dir / "fake-paseo"
        cli.write_text("""#!/usr/bin/env python3
import os, sys
from pathlib import Path
event = sys.argv[sys.argv.index("--prompt") + 1].split()[1]
with Path(sys.argv[0]).with_suffix(".log").open("a") as out:
    clean = not {"PASEO_WORKSPACE_ID", "PASEO_AGENT_ID"}.intersection(os.environ)
    print(event, clean, file=out)
""")
        cli.chmod(0o700)
        engine.runner.send_message = PaseoRunner(binary=str(cli)).send_message
        with mock.patch.dict(os.environ, PASEO_AGENT_ID="parent", PASEO_WORKSPACE_ID="workspace"):
            self.assertEqual(engine.run_until_pause().state, State.WAITING_HUMAN)
        self.assertEqual(cli.with_suffix(".log").read_text().splitlines(), ["PROGRESS True", "WAITING_HUMAN True"])

    def test_slow_cli_cannot_deliver_after_final(self):
        from factory.runner.paseo import PaseoRunner

        for state, handler in ((State.MERGED, _happy),
                               (State.WAITING_HUMAN, lambda *_: {"status": "needs_human", "summary": "clarify"})):
            with self.subTest(state=state):
                engine = self.engine(handler)
                cli = engine.store.logs_dir / "fake-paseo"
                cli.write_text("""#!/usr/bin/env python3
import sys, time
from pathlib import Path

path = Path(sys.argv[0])
event = sys.argv[sys.argv.index("--prompt") + 1].split()[1]
log = path.with_suffix(".log")
if event == "PROGRESS":
    path.with_suffix(".started").touch()
    deadline = time.monotonic() + 5
    while not log.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
with log.open("a") as out:
    print(event, file=out)
""", encoding="utf8")
                cli.chmod(0o700)
                wrapper = cli.with_name("wrapper")
                wrapper.write_text('#!/bin/sh\n"$(dirname "$0")/fake-paseo" "$@" &\nwait\n')
                wrapper.chmod(0o700)
                engine.runner.send_message = PaseoRunner(binary=str(wrapper)).send_message
                from threading import enumerate as threads
                run_id = engine.store.load_state().run_id
                self.assertEqual(engine.run_until_pause().state, state)
                self.assertTrue(cli.with_suffix(".started").exists())
                for thread in threads():
                    if thread.name == f"factory-progress-{run_id}":
                        thread.join(timeout=2)
                        self.assertFalse(thread.is_alive())
                self.assertEqual(cli.with_suffix(".log").read_text().splitlines(), [state.value])

    def test_blocked_launch_does_not_delay_final_or_start_stale_cli(self):
        from factory.runner.paseo import PaseoRunner

        engine = self.engine(lambda *_: {"status": "needs_human", "summary": "clarify"})
        cli = engine.store.logs_dir / "fake-paseo"
        cli.write_text("""#!/usr/bin/env python3
import sys
from pathlib import Path
with Path(sys.argv[0]).with_suffix(".log").open("a") as out:
    print(sys.argv[sys.argv.index("--prompt") + 1].split()[1], file=out)
""")
        cli.chmod(0o700)
        engine.runner.send_message = PaseoRunner(binary=str(cli)).send_message
        started, release = threading.Event(), threading.Event()
        senders = []
        launch = subprocess.Popen

        def block_launch(cmd, *args, **kwargs):
            proc = launch(cmd, *args, **kwargs)
            if "--prompt" in cmd and "PROGRESS" in cmd[cmd.index("--prompt") + 1]:
                senders.append(threading.current_thread())
                started.set()
                release.wait(5)
            return proc

        with mock.patch("factory.cmd_runner.subprocess.Popen", block_launch):
            worker = threading.Thread(target=engine.run_until_pause)
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive(), "final callback still blocked by launch")
                self.assertEqual(cli.with_suffix(".log").read_text().splitlines(), ["WAITING_HUMAN"])
            finally:
                release.set()
                worker.join(timeout=3)
                for sender in senders:
                    sender.join(timeout=2)
                    self.assertFalse(sender.is_alive())
        self.assertEqual(cli.with_suffix(".log").read_text().splitlines(), ["WAITING_HUMAN"])

    def test_cli_timeout_kills_wrapped_sender(self):
        from factory.cmd_runner import CancellableCommand

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "events"
            script = 'echo started > "$1"; (sleep 1; echo stale >> "$1") & wait'
            with self.assertRaises(subprocess.TimeoutExpired):
                CancellableCommand().run(["sh", "-c", script, "wrapper", str(log)], timeout=0.5)
            threading.Event().wait(0.7)
            self.assertEqual(log.read_text().splitlines(), ["started"])

    def test_worker_sigkill_stops_progress_before_crash_alert(self):
        from factory.runner.paseo import PaseoRunner
        from factory.watchdog import escalate_dead_worker

        engine = self.engine()
        store = engine.store
        st = store.load_state()
        st.state = State.WORKSPACE_READY
        store.save_state(machine.start_planning(st))
        cli = store.logs_dir / "fake-paseo"
        cli.write_text("""#!/usr/bin/env python3
import fcntl, sys, time
from pathlib import Path
path = Path(sys.argv[0])
event = sys.argv[sys.argv.index("--prompt") + 1].split()[1]
log = path.with_suffix(".log")
if event == "PROGRESS":
    lock = path.with_suffix(".lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    path.with_suffix(".started").touch()
    deadline = time.monotonic() + 5
    while not log.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
with log.open("a") as out:
    print(event, file=out)
""")
        cli.chmod(0o700)
        worker = """import sys, time
from factory.models import RepoConfig
from factory.progress_dispatch import ProgressDispatch
from factory.runner.paseo import PaseoRunner
from factory.store import RunStore
store = RunStore(sys.argv[1])
dispatch = ProgressDispatch(store, RepoConfig("demo", "."), store.load_intake(), PaseoRunner(binary=sys.argv[2]))
dispatch.submit(store.load_state())
time.sleep(10)
"""
        with subprocess.Popen([sys.executable, "-c", worker, str(store.run_dir), str(cli)]) as proc:
            try:
                deadline = time.monotonic() + 4
                while not cli.with_suffix(".started").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(cli.with_suffix(".started").exists())
            finally:
                proc.kill()
                proc.wait(timeout=2)
        engine.repo_cfg.desktop_notify = False
        with mock.patch("factory.watchdog._load_run_repo_config_best_effort", return_value=engine.repo_cfg):
            st = escalate_dead_worker(store, code="WORKER_CRASHED", reason="SIGKILL",
                                      runner_factory=lambda _: PaseoRunner(binary=str(cli)))
        self.assertEqual(st.escalation.code, "WORKER_CRASHED")
        with cli.with_suffix(".lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        self.assertEqual(cli.with_suffix(".log").read_text().splitlines(), ["ESCALATED"])

    def test_wrapper_exit_stops_background_sender(self):
        from factory.cmd_runner import CancellableCommand

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "events"
            script = 'echo started > "$1"; (sleep 0.4; echo stale >> "$1") >/dev/null 2>&1 &'
            result = CancellableCommand().run(["sh", "-c", script, "wrapper", str(log)], timeout=2)
            self.assertEqual(result.returncode, 0)
            time.sleep(0.6)
            self.assertEqual(log.read_text().splitlines(), ["started"])

    def test_guarded_sender_without_deadline_can_finish(self):
        from factory.cmd_runner import CancellableCommand

        result = CancellableCommand().run([sys.executable, "-c", "import time; time.sleep(0.1)"], timeout=None)
        self.assertEqual(result.returncode, 0, result.stderr)
