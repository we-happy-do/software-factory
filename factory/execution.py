"""Pure presentation of execution evidence. Never used for dispatch decisions."""

from __future__ import annotations

from dataclasses import dataclass

from factory.models import RunState
from factory.progress import STAGE_LABELS, WAIT_LABELS, display_text
from factory.states import PAUSED_STATES, ReverifyOrigin, State, VerifySubstep


@dataclass(frozen=True)
class Observation:
    worker: str | None = None
    action: str | None = None
    agent_status: str | None = None
    agent_name: str | None = None
    fresh: bool = False
    consistent: bool = False
    observed_at: str | None = None
    queue_reason: str | None = None
    parent: str = "unknown"


@dataclass(frozen=True)
class ExecutionView:
    actor: str
    action: str
    confidence: str
    agent_id: str | None = None
    name: str | None = None
    observed_at: str | None = None


_AGENT_STAGES = {
    State.PLANNING, State.IMPLEMENTING, State.REVIEWING, State.RESOLVING,
    State.LOCAL_FIXING, State.CI_FIXING, State.VERIFYING, State.REVERIFYING,
}
_VERIFY_ACTIONS = {
    "commit": "提交变更", "verify": "执行全量验证", "ui_evidence": "采集 UI 证据", "gates": "执行门禁",
}
_ACTIONS = {
    State.DESIGN_FROZEN: {"setup": "准备工作区"},
    State.WORKSPACE_READY: {"setup": "准备工作区"},
    State.VERIFYING: _VERIFY_ACTIONS,
    State.REVERIFYING: {**_VERIFY_ACTIONS, "push": "推送复验结果", "comments": "处理审查评论"},
    State.PR_OPENING: {"pr": "建 PR", "push": "推送分支"},
    State.REVIEWING: {"pre_review": "审查前检查"},
    State.CI_WAITING: {"ci_pending": "等待远端 CI"},
    State.MERGING: {"merge": "合入终检与合入", "rebase": "变基"},
}
_QUEUE = {
    "lease": "已取得调度租约，等待启动", "WAITING_DEPENDENCY": "等待依赖",
    "REPO_BUSY": "等待同仓任务", "CONCURRENCY_GROUP_BUSY": "等待并发组",
    "CONCURRENCY_LIMIT": "等待并发额度", "BRANCH_CONFLICT": "分支冲突",
    "WORKTREE_CONFLICT": "工作区冲突", "REPO_CONFIG_CONFLICT": "仓库配置冲突",
    "AMBIGUOUS_RUN_ID": "任务标识冲突",
}


def _ui_phase(st: RunState) -> str | None:
    cp = st.ui_checkpoint or {}
    if cp.get("run_id") != st.run_id or "origin" not in cp or cp["origin"] != st.reverify_origin:
        return None
    if cp.get("stage") == st.state.value and not cp.get("closed"):
        return cp.get("phase")
    return None


def _expected(st: RunState) -> str:
    if st.state == State.WORKSPACE_READY:
        return "准备规划"
    if st.state == State.VERIFYING:
        if st.verify_substep != VerifySubstep.CAPTURE_AND_CHECK_UI:
            return {
                VerifySubstep.COMMIT_AND_VERIFY: "提交与全量验证",
                VerifySubstep.GATES: "执行门禁",
            }.get(st.verify_substep, "审计与 Wiki")
        label = "采集与检查 UI"
    elif st.state == State.REVERIFYING:
        label = {
            ReverifyOrigin.MERGING_REBASE: "变基后复验",
            ReverifyOrigin.RESOLVING: "审查整改后复验",
            ReverifyOrigin.CI_FIXING: "CI 修复后复验",
        }.get(st.reverify_origin, "全量复验")
    else:
        return STAGE_LABELS[st.state]
    ui = {
        "scope_audit": "范围补审", "ready": "视觉检查", "reviewing": "视觉检查",
        "reserved": "采集 UI 证据", "captured": "校验 UI 证据", "reviewed": "处理视觉结果",
    }.get(_ui_phase(st))
    return f"{label} · {ui}" if ui else label


def _matches(st: RunState) -> bool:
    ref = st.active_agent or st.pending_dispatch
    if not ref or st.state not in _AGENT_STAGES or not st.dispatch_matches(st.state):
        return False
    if st.state == State.REVERIFYING or (
        st.state == State.VERIFYING and st.verify_substep == VerifySubstep.CAPTURE_AND_CHECK_UI
    ):
        if not _ui_phase(st):
            return False
        key = "scope_sequence" if _ui_phase(st) == "scope_audit" else "sequence"
        return ref.round_num > 0 and ref.round_num == (st.ui_checkpoint or {}).get(key)
    number = 1 + sum(
        1 for edge in st.history if isinstance(edge, dict) and edge.get("from") == st.state.value
        and (st.state != State.VERIFYING or edge.get("to") != st.state.value)
    )
    if ref.round_num == number:
        return True
    # Only an uninterrupted chain of same-stage resumptions can reuse a dispatch.
    edges = [e for e in st.history if isinstance(e, dict)]
    while 0 < ref.round_num < number:
        if edges and edges[-1].get("event") == "activate_queued_resume":
            activate = edges.pop()
            while (edges and edges[-1].get("event") == "enqueue_run"
                   and edges[-1].get("from") == edges[-1].get("to") == "QUEUED"):
                edges.pop()
            park = edges.pop() if edges else {}
            if (activate.get("to") != st.state.value or activate.get("from") != "QUEUED"
                    or park.get("event") != "park_resumed_in_queue" or park.get("to") != "QUEUED"
                    or park.get("from") != "ESCALATED" or park.get("resume_target_state") != st.state.value):
                return False
        if len(edges) < 2:
            return False
        resume, pause = edges.pop(), edges.pop()
        if (resume.get("from") != "ESCALATED" or resume.get("event") != "resume"
                or resume.get("to") != st.state.value or resume.get("reverify")
                or pause.get("from") != st.state.value or pause.get("to") != "ESCALATED"
                or pause.get("event") != "escalate"):
            return False
        code = str(pause.get("code", ""))
        if not code.startswith("PASEO_") and code not in {
            "WORKER_CRASHED", "WORKER_DEAD", "RUNTIME_ERROR", "RUNNER_UNAVAILABLE",
        }:
            return False
        number -= 1
    return ref.round_num == number


def _factory_action(st: RunState, action: str) -> str | None:
    if st.state == State.VERIFYING:
        needed = {
            "commit": VerifySubstep.COMMIT_AND_VERIFY, "verify": VerifySubstep.COMMIT_AND_VERIFY,
            "ui_evidence": VerifySubstep.CAPTURE_AND_CHECK_UI, "gates": VerifySubstep.GATES,
        }
        if not st.verify_substep or needed.get(action) != st.verify_substep:
            return None
    if st.state == State.REVERIFYING and _ui_phase(st) in {"scope_audit", "reviewing"}:
        return None
    return _ACTIONS.get(st.state, {}).get(action)


def describe_execution(st: RunState, obs: Observation) -> ExecutionView:
    """Only L4 can supply liveness, freshness and identity agreement."""
    stage, active, pending = st.state, st.active_agent, st.pending_dispatch

    def view(actor: str, action: str, confidence: str = "confirmed") -> ExecutionView:
        return ExecutionView(actor, action, confidence, observed_at=obs.observed_at)

    if stage in (State.MERGED, State.ABORTED):
        return view("terminal", "已合入" if stage == State.MERGED else "已中止")
    if stage in PAUSED_STATES:
        human = stage == State.WAITING_HUMAN
        reason = st.escalation.reason or st.escalation.code if st.escalation else st.last_error_summary
        label = "等待人工确认" if human else "已熔断"
        return view("human" if human else "stopped", label + (f"：{display_text(reason, 120)}" if reason else ""))
    if (active and pending) or (pending and pending.receipt_conflict):
        return view("unknown", "派发记录冲突", "unknown")
    live = obs.worker == "alive" and obs.consistent and obs.fresh
    if stage == State.QUEUED:
        if live and st.phase_wait and obs.action == st.phase_wait.kind and obs.action in WAIT_LABELS:
            return view("resource", f"等待{WAIT_LABELS[obs.action]}")
        if live and obs.action == "setup":
            return view("factory", "正在准备工作区")
        if obs.fresh and obs.consistent and obs.queue_reason:
            return view("queue", _QUEUE.get(obs.queue_reason, "排队"))
        if st.queue_block_reason:
            return view("queue", _QUEUE.get(st.queue_block_reason, "排队"), "last_seen")
        return view("queue", "排队")
    if stage == State.DESIGNING:
        return view("human", "前台设计")
    expected = _expected(st)
    unknown = view("unknown", f"预期：{expected}", "unknown")
    wait = st.phase_wait
    if wait and wait.kind in WAIT_LABELS:
        label = WAIT_LABELS[wait.kind]
        if live and obs.action == wait.kind:
            return view("resource", f"等待{label}")
        return view("unknown", f"上次等待{label}", "last_seen")
    if (active or pending) and not _matches(st):
        return unknown
    if not live:
        if obs.consistent and obs.observed_at and obs.action:
            return view("unknown", f"上次观测：{expected}", "last_seen")
        return unknown
    action = obs.action or ""
    if pending:
        if pending.receipt_agent_id or action == "awaiting_receipt":
            return view("agent", f"{expected}启动回执待核", "awaiting_receipt")
        if action == "starting":
            return view("agent", f"正在启动{expected}代理", "starting")
    if active:
        if action != "agent" or not active.agent_id.strip():
            return unknown
        status = (obs.agent_status or "").lower()
        if status in {"initializing", "queued", "starting", "pending"}:
            return view("agent", f"{expected}代理初始化中", "starting")
        if status in {"running", "in_progress", "active", "busy"}:
            name = (obs.agent_name or "").strip() or f"阶段定位 · {expected} r{active.round_num}"
            return ExecutionView("agent", f"正在{expected}", "confirmed", active.agent_id,
                                 display_text(name, 100), obs.observed_at)
        if status in {"idle", "completed", "closed", "done", "stopped", "success",
                      "error", "failed", "crashed", "killed", "ended"}:
            return view("unknown", f"{expected}代理已结束", "last_seen")
        return unknown
    if stage in _AGENT_STAGES and action in {"prepare", "provider_lock"}:
        label = "等待提供方锁" if action == "provider_lock" else f"准备派发{expected}"
        return view("factory", label, "preparing")
    if pending:
        return unknown
    if label := _factory_action(st, action):
        return view("ci" if action == "ci_pending" else "factory", f"正在{label}")
    return unknown
