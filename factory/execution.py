"""Pure presentation of run execution state and text location."""

from __future__ import annotations

from dataclasses import dataclass

from factory.models import RunState
from factory.progress import STAGE_LABELS, display_text
from factory.states import PAUSED_STATES, ReverifyOrigin, State, VerifySubstep


@dataclass(frozen=True)
class ExecutionView:
    actor: str
    action: str
    agent_id: str | None = None


_QUEUE_REASONS = {
    "lease": "已取得调度租约，等待启动",
    "WAITING_DEPENDENCY": "等待依赖",
    "REPO_BUSY": "等待同仓任务",
    "CONCURRENCY_GROUP_BUSY": "等待并发组",
    "CONCURRENCY_LIMIT": "等待并发额度",
    "BRANCH_CONFLICT": "分支冲突",
    "WORKTREE_CONFLICT": "工作区冲突",
    "REPO_CONFIG_CONFLICT": "仓库配置冲突",
    "AMBIGUOUS_RUN_ID": "任务标识冲突",
}


def _stage_label(st: RunState) -> str:
    if st.state == State.VERIFYING:
        return {
            VerifySubstep.COMMIT_AND_VERIFY: "提交与全量验证",
            VerifySubstep.CAPTURE_AND_CHECK_UI: "采集与检查 UI",
            VerifySubstep.GATES: "执行门禁",
        }.get(st.verify_substep, "审计与 Wiki")
    if st.state == State.REVERIFYING:
        return {
            ReverifyOrigin.MERGING_REBASE: "变基后复验",
            ReverifyOrigin.RESOLVING: "审查整改后复验",
            ReverifyOrigin.CI_FIXING: "CI 修复后复验",
        }.get(st.reverify_origin, "全量复验")
    return STAGE_LABELS[st.state]


def describe_execution(st: RunState, *, queue_reason: str | None = None) -> ExecutionView:
    """Derive a concise execution view purely from persisted RunState."""
    stage = st.state
    if stage in (State.MERGED, State.ABORTED):
        return ExecutionView("terminal", "已合入" if stage == State.MERGED else "已中止")
    if stage in PAUSED_STATES:
        human = stage == State.WAITING_HUMAN
        reason = st.escalation.reason or st.escalation.code if st.escalation else st.last_error_summary
        label = "等待人工确认" if human else "已熔断"
        return ExecutionView("human" if human else "stopped", label + (f"：{display_text(reason, 120)}" if reason else ""))
    if stage == State.QUEUED:
        if st.resume_target_state is None and st.created_worktree_by_factory and st.worktree_path:
            return ExecutionView("factory", "准备工作区")
        reason_key = queue_reason or st.queue_block_reason
        return ExecutionView("queue", _QUEUE_REASONS.get(reason_key, "排队") if reason_key else "排队")
    if stage == State.INTAKE:
        return ExecutionView("human", STAGE_LABELS[stage])
    if stage == State.DESIGNING:
        return ExecutionView("human", "前台设计")

    label = _stage_label(st)
    if st.active_agent and st.active_agent.agent_id.strip() and st.dispatch_matches(stage):
        return ExecutionView("agent", f"正在{label}", st.active_agent.agent_id)
    if st.pending_dispatch and st.dispatch_matches(stage):
        return ExecutionView("agent", f"正在启动{label}代理")
    if stage == State.CI_WAITING:
        return ExecutionView("ci", f"正在{label}")
    return ExecutionView("factory", f"正在{label}")


def build_navigation(st: RunState, execution: ExecutionView | None = None) -> dict[str, str]:
    """Return text-only location for status and overview display."""
    view = execution or describe_execution(st)
    binding = st.paseo_workspace
    parts = [st.repo_name, STAGE_LABELS.get(st.state, view.action.split("：")[0])]
    if binding:
        parts.extend([binding.project_id, binding.title, binding.workspace_id])
    if view.agent_id:
        parts.append(view.agent_id)
    location = " · ".join(display_text(p, max(128, len(p))).replace("://", "：//") for p in parts if p)
    return {"location": location}
