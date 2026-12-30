import unittest
from copy import deepcopy
from dataclasses import replace
from itertools import product

from factory.concurrency_models import PhaseWaitState
from factory.execution import Observation, describe_execution
from factory.models import ActiveAgentRef, EscalationInfo, PendingDispatch, RunState
from factory.states import ReverifyOrigin, State, VerifySubstep

LIVE = Observation("alive", "agent", "running", fresh=True, consistent=True, observed_at="stamp")


class ExecutionTests(unittest.TestCase):
    def test_all_states_without_observation(self):
        cases = {
            State.INTAKE: ("unknown", "预期：需求受理", "unknown"),
            State.DESIGNING: ("human", "前台设计", "confirmed"),
            State.DESIGN_FROZEN: ("unknown", "预期：准备工作区", "unknown"),
            State.QUEUED: ("queue", "排队", "confirmed"),
            State.WORKSPACE_READY: ("unknown", "预期：准备规划", "unknown"),
            State.PLANNING: ("unknown", "预期：规划", "unknown"),
            State.IMPLEMENTING: ("unknown", "预期：开发", "unknown"),
            State.VERIFYING: ("unknown", "预期：审计与 Wiki", "unknown"),
            State.PR_OPENING: ("unknown", "预期：建 PR", "unknown"),
            State.REVIEWING: ("unknown", "预期：审查", "unknown"),
            State.RESOLVING: ("unknown", "预期：审查整改", "unknown"),
            State.LOCAL_FIXING: ("unknown", "预期：本地修复", "unknown"),
            State.REVERIFYING: ("unknown", "预期：全量复验", "unknown"),
            State.CI_WAITING: ("unknown", "预期：远端 CI", "unknown"),
            State.CI_FIXING: ("unknown", "预期：CI 修复", "unknown"),
            State.MERGING: ("unknown", "预期：合入终检", "unknown"),
            State.WAITING_HUMAN: ("human", "等待人工确认", "confirmed"),
            State.ESCALATED: ("stopped", "已熔断", "confirmed"),
            State.MERGED: ("terminal", "已合入", "confirmed"),
            State.ABORTED: ("terminal", "已中止", "confirmed"),
        }
        self.assertEqual(set(cases), set(State))
        for stage, expected in cases.items():
            v = describe_execution(RunState("r", "repo", stage), Observation())
            self.assertEqual((v.actor, v.action, v.confidence), expected, stage)

    def test_wait_beats_reverify_and_stale_agent(self):
        st = RunState("r", "repo", State.REVERIFYING, reverify_origin=ReverifyOrigin.MERGING_REBASE,
                      active_agent=ActiveAgentRef("old", State.REVERIFYING, VerifySubstep.CAPTURE_AND_CHECK_UI))
        v = describe_execution(st, Observation())
        self.assertEqual(v.confidence, "unknown")
        self.assertIn("变基", v.action)
        for kind, label in (("WAITING_GROUP_LOCK", "操作组锁"), ("WAITING_VERIFY_SLOT", "验证槽"),
                            ("WAITING_MERGE_LOCK", "合入锁"), ("PRE_VERIFY_MERGE_WAIT", "同仓合入")):
            waiting = replace(st, phase_wait=PhaseWaitState(kind))
            obs = Observation("alive", kind, fresh=True, consistent=True)
            view = describe_execution(waiting, obs)
            self.assertEqual((view.actor, view.agent_id), ("resource", None))
            self.assertIn(label, view.action)
            lost = describe_execution(waiting, replace(obs, worker="dead"))
            self.assertEqual((lost.actor, lost.confidence), ("unknown", "last_seen"))
        st.ui_checkpoint = dict(stage="REVERIFYING", phase="reviewing", sequence=2,
                                run_id="r", origin="MERGING_REBASE")
        self.assertIsNone(describe_execution(st, LIVE).agent_id)
        st.active_agent.round_num = 2
        self.assertEqual(describe_execution(st, LIVE).agent_id, "old")
        st.ui_checkpoint["origin"] = "CI_FIXING"
        self.assertIsNone(describe_execution(st, LIVE).agent_id)
        st.ui_checkpoint["origin"] = "MERGING_REBASE"
        st.ui_checkpoint["run_id"] = "another"
        self.assertIsNone(describe_execution(st, LIVE).agent_id)
        st.ui_checkpoint["run_id"] = "r"
        st.ui_checkpoint["closed"] = True
        self.assertIsNone(describe_execution(st, LIVE).agent_id)

    def test_ui_requires_explicit_run_and_origin_including_null(self):
        visual = VerifySubstep.CAPTURE_AND_CHECK_UI
        for stage, origin in ((State.VERIFYING, None), (State.REVERIFYING, ReverifyOrigin.RESOLVING)):
            cp = dict(stage=stage.value, phase="reviewing", sequence=1)
            st = RunState("r", "repo", stage, active_agent=ActiveAgentRef("id", stage, visual),
                          verify_substep=visual if stage == State.VERIFYING else None, reverify_origin=origin)
            for fields in ({}, {"run_id": "r"}, {"origin": origin}):
                with self.subTest(stage=stage, fields=fields):
                    st.ui_checkpoint = dict(cp, **fields)
                    self.assertIsNone(describe_execution(st, LIVE).agent_id)
            st.ui_checkpoint = dict(cp, run_id="r", origin=origin)
            self.assertEqual(describe_execution(st, LIVE).agent_id, "id")

    def test_pause_beats_reference(self):
        st = RunState("r", "repo", State.WAITING_HUMAN, active_agent=ActiveAgentRef("id", State.PLANNING),
                      escalation=EscalationInfo("CODE", "说明", State.PLANNING))
        for stage, actor in ((State.WAITING_HUMAN, "human"), (State.ESCALATED, "stopped")):
            view = describe_execution(replace(st, state=stage), LIVE)
            self.assertEqual((view.actor, view.agent_id), (actor, None))
            self.assertIn("说明", view.action)

    def test_recovered_round_survives_queue_resume_only(self):
        from factory import machine, queue_scheduler
        from factory.models import RepoConfig

        stage = State.IMPLEMENTING
        for code in ("WORKER_CRASHED", "PASEO_DISPATCH_UNCERTAIN"):
            st = RunState("r", "repo", stage, active_agent=ActiveAgentRef("id", stage))
            paused = machine.escalate(st, code, "crash", [])
            resumed = machine.apply_resume(paused, RepoConfig("repo", "/tmp"))
            queued = queue_scheduler.park_resumed_in_queue(paused, resumed, queued_at="now")
            for _ in range(2):
                queued = queue_scheduler.enqueue_run(queued, queued_at="later")
            current = queue_scheduler.activate_queued_resume(queued)
            self.assertEqual(describe_execution(current, LIVE).agent_id, "id")
            current.history.insert(0, {"from": "IMPLEMENTING", "to": "VERIFYING"})
            self.assertIsNone(describe_execution(current, LIVE).agent_id)

    def test_launch_and_verified_round(self):
        stage = State.IMPLEMENTING
        st = RunState("r", "repo", stage, history=[{"from": "IMPLEMENTING", "to": "VERIFYING"}])
        for action, confidence in (("prepare", "preparing"), ("provider_lock", "preparing")):
            self.assertEqual(describe_execution(st, Observation("alive", action, fresh=True,
                                                               consistent=True)).confidence, confidence)
        st.pending_dispatch = PendingDispatch("token", stage, None, 2, "provider", "result")
        self.assertEqual(describe_execution(st, Observation("alive", "starting", fresh=True,
                                                           consistent=True)).confidence, "starting")
        st.pending_dispatch.receipt_agent_id = "id"
        self.assertEqual(describe_execution(st, LIVE).confidence, "awaiting_receipt")
        st.pending_dispatch.receipt_conflict = "conflict"
        self.assertEqual(describe_execution(st, LIVE).actor, "unknown")
        st.pending_dispatch = None
        st.active_agent = ActiveAgentRef("id", stage)
        self.assertIsNone(describe_execution(st, LIVE).agent_id)
        st.active_agent.round_num = 2
        v = describe_execution(st, LIVE)
        self.assertEqual((v.name, v.agent_id, v.confidence), ("阶段定位 · 开发 r2", "id", "confirmed"))
        self.assertEqual(describe_execution(st, replace(LIVE, agent_status="initializing")).confidence, "starting")
        for override in (dict(worker="dead"), dict(consistent=False), dict(fresh=False),
                         dict(agent_status="idle"), dict(agent_status="crashed"), dict(action="verify")):
            self.assertIsNone(describe_execution(st, replace(LIVE, **override)).agent_id)

    def test_actions_are_stage_specific_and_pure(self):
        for stage, worker, action, ref in product(State, ("alive", "dead", None), ("verify", "agent", "ci_pending"),
                                                  (None, ActiveAgentRef("id", State.IMPLEMENTING))):
            st = RunState("r", "repo", stage, active_agent=ref, verify_substep=VerifySubstep.COMMIT_AND_VERIFY)
            original = deepcopy(st)
            obs = Observation(worker, action, "running" if action == "agent" else None, fresh=True, consistent=True)
            v = describe_execution(st, obs)
            self.assertEqual(v, describe_execution(st, obs))
            self.assertEqual(st, original)
            self.assertEqual(v.agent_id is not None, bool(ref and worker == "alive" and action == "agent"
                                                        and stage == State.IMPLEMENTING))
            if ref is None and worker == "alive" and action == "verify":
                self.assertEqual(v.actor == "factory", stage in (State.VERIFYING, State.REVERIFYING))
            if action == "ci_pending":
                self.assertEqual(v.actor == "ci", stage == State.CI_WAITING and not ref and worker == "alive")

    def test_queue_setup_needs_evidence(self):
        st = RunState("r", "repo", State.QUEUED, queue_block_reason="WAITING_DEPENDENCY")
        self.assertIn("依赖", describe_execution(st, Observation()).action)
        lease = Observation(queue_reason="lease", fresh=True, consistent=True)
        self.assertIn("租约", describe_execution(st, lease).action)
        for obs in (replace(lease, fresh=False), replace(lease, consistent=False), Observation(queue_reason="lease")):
            with self.subTest(obs=obs):
                self.assertIn("依赖", describe_execution(st, obs).action)
        self.assertEqual(describe_execution(st, Observation("alive", "setup", fresh=True, consistent=True)).actor,
                         "factory")
