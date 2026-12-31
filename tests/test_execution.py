import unittest
from copy import deepcopy
from dataclasses import replace

from factory.execution import ExecutionView, build_navigation, describe_execution
from factory.models import ActiveAgentRef, EscalationInfo, PaseoWorkspace, PendingDispatch, RunState
from factory.states import ReverifyOrigin, State, VerifySubstep


class ExecutionTests(unittest.TestCase):
    def test_all_states_pure_projection(self):
        cases = {
            State.INTAKE: ("human", "需求受理"),
            State.DESIGNING: ("human", "前台设计"),
            State.DESIGN_FROZEN: ("factory", "正在准备工作区"),
            State.QUEUED: ("queue", "排队"),
            State.WORKSPACE_READY: ("factory", "正在准备工作区"),
            State.PLANNING: ("factory", "正在规划"),
            State.IMPLEMENTING: ("factory", "正在开发"),
            State.VERIFYING: ("factory", "正在审计与 Wiki"),
            State.PR_OPENING: ("factory", "正在建 PR"),
            State.REVIEWING: ("factory", "正在审查"),
            State.RESOLVING: ("factory", "正在审查整改"),
            State.LOCAL_FIXING: ("factory", "正在本地修复"),
            State.REVERIFYING: ("factory", "正在全量复验"),
            State.CI_WAITING: ("ci", "正在远端 CI"),
            State.CI_FIXING: ("factory", "正在CI 修复"),
            State.MERGING: ("factory", "正在合入终检"),
            State.WAITING_HUMAN: ("human", "等待人工确认"),
            State.ESCALATED: ("stopped", "已熔断"),
            State.MERGED: ("terminal", "已合入"),
            State.ABORTED: ("terminal", "已中止"),
        }
        self.assertEqual(set(cases), set(State))
        for stage, expected in cases.items():
            st = RunState("r", "repo", stage)
            original = deepcopy(st)
            view = describe_execution(st)
            self.assertEqual(st, original)
            self.assertEqual((view.actor, view.action), expected, stage)
            self.assertIsNone(view.agent_id)
            self.assertEqual(view, ExecutionView(*expected))

    def test_active_and_pending_agent_projection(self):
        st = RunState("r", "repo", State.IMPLEMENTING)
        st.pending_dispatch = PendingDispatch("tok", State.IMPLEMENTING, None, 1, "codex", "res.json")
        self.assertEqual(describe_execution(st), ExecutionView("agent", "正在启动开发代理"))

        st.pending_dispatch = None
        st.active_agent = ActiveAgentRef("agent-1", State.IMPLEMENTING)
        self.assertEqual(describe_execution(st), ExecutionView("agent", "正在开发", "agent-1"))

        # Stale agent from another stage is ignored
        st.active_agent = ActiveAgentRef("agent-old", State.PLANNING)
        self.assertEqual(describe_execution(st), ExecutionView("factory", "正在开发"))

    def test_verify_substeps_and_reverify_origins(self):
        for substep, keyword in (
            (VerifySubstep.AUDIT_AND_WIKI, "审计"),
            (VerifySubstep.COMMIT_AND_VERIFY, "提交与全量验证"),
            (VerifySubstep.CAPTURE_AND_CHECK_UI, "采集与检查 UI"),
            (VerifySubstep.GATES, "执行门禁"),
        ):
            st = RunState("r", "repo", State.VERIFYING, verify_substep=substep)
            self.assertIn(keyword, describe_execution(st).action)

        for origin, keyword in (
            (ReverifyOrigin.MERGING_REBASE, "变基后复验"),
            (ReverifyOrigin.RESOLVING, "审查整改后复验"),
            (ReverifyOrigin.CI_FIXING, "CI 修复后复验"),
        ):
            st = RunState("r", "repo", State.REVERIFYING, reverify_origin=origin)
            self.assertIn(keyword, describe_execution(st).action)

    def test_pause_and_queue_reasons(self):
        st = RunState(
            "r", "repo", State.WAITING_HUMAN,
            active_agent=ActiveAgentRef("id", State.PLANNING),
            escalation=EscalationInfo("CODE", "说明", State.PLANNING),
        )
        for stage, actor in ((State.WAITING_HUMAN, "human"), (State.ESCALATED, "stopped")):
            view = describe_execution(replace(st, state=stage))
            self.assertEqual((view.actor, view.agent_id), (actor, None))
            self.assertIn("说明", view.action)

        queued = RunState("r", "repo", State.QUEUED, queue_block_reason="WAITING_DEPENDENCY")
        self.assertIn("依赖", describe_execution(queued).action)
        self.assertIn("租约", describe_execution(queued, queue_reason="lease").action)

    def test_queued_factory_worktree_shows_workspace_preparation(self):
        preparing = RunState(
            "r", "repo", State.QUEUED,
            worktree_path="/repo/.worktrees/factory-r",
            created_worktree_by_factory=True,
        )
        self.assertEqual(describe_execution(preparing), ExecutionView("factory", "准备工作区"))
        self.assertEqual(describe_execution(preparing, queue_reason="lease"), ExecutionView("factory", "准备工作区"))

        resuming = replace(preparing, resume_target_state=State.IMPLEMENTING, queue_block_reason="REPO_BUSY")
        self.assertEqual(describe_execution(resuming), ExecutionView("queue", "等待同仓任务"))

        external = replace(preparing, created_worktree_by_factory=False)
        self.assertEqual(describe_execution(external), ExecutionView("queue", "排队"))

    def test_build_navigation_text_location_only(self):
        st = RunState(
            "r", "repo", State.REVIEWING,
            active_agent=ActiveAgentRef("agent-001", State.REVIEWING),
            paseo_workspace=PaseoWorkspace(
                "r", "target", "/main", "/wt", "🏭 Task", phase="bound",
                project_id="proj-1", workspace_id="ws-1", receipt_id="ws-1",
            ),
        )
        nav = build_navigation(st)
        self.assertEqual(set(nav.keys()), {"location"})
        for token in ("repo", "审查", "proj-1", "Task", "ws-1", "agent-001"):
            self.assertIn(token, nav["location"])
