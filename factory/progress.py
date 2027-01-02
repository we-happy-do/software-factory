"""Pure projection of recorded delivery progress and effective budgets."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from factory.models import RepoConfig, RunState
from factory.review_budget import BUDGET_KEYS, effective_budget_limit
from factory.states import PAUSED_STATES, ReverifyOrigin, State, can_transition


@dataclass(frozen=True)
class ProgressView:
    summary: str
    rows: tuple[tuple[str, str], ...]
    quotas: tuple[tuple[str, int, int], ...]


_BUDGET_LABELS = ("开发返工", "审查返工", "本地修复", "CI 修复")
STAGE_LABELS = {
    State.INTAKE: "需求受理",
    State.DESIGNING: "设计",
    State.DESIGN_FROZEN: "准备工作区",
    State.QUEUED: "排队",
    State.WORKSPACE_READY: "准备工作区",
    State.IMPLEMENTING: "开发",
    State.VERIFYING: "初验",
    State.PR_OPENING: "建 PR",
    State.REVIEWING: "审查",
    State.RESOLVING: "审查整改",
    State.LOCAL_FIXING: "本地修复",
    State.REVERIFYING: "全量复验",
    State.CI_WAITING: "远端 CI",
    State.CI_FIXING: "CI 修复",
    State.MERGING: "合入终检",
    State.MERGED: "最终合入",
    State.ABORTED: "交付",
}
# Stages already traversed are only added by their recorded completion edge.
_COMPLETED_EDGES = {
    ("freeze_design", State.DESIGNING, State.DESIGN_FROZEN): ("设计", "✅ 已冻结"),
    ("workspace_ready", State.DESIGN_FROZEN, State.WORKSPACE_READY): ("准备工作区", "✅ 已准备"),
    ("workspace_ready", State.QUEUED, State.WORKSPACE_READY): ("准备工作区", "✅ 已准备"),
    ("verifying_passed", State.VERIFYING, State.PR_OPENING): ("初验", "✅ 通过"),
    ("resolve_applied", State.RESOLVING, State.REVERIFYING): ("审查整改", "✅ 已修改"),
    ("resolve_dismissed_only", State.RESOLVING, State.REVIEWING): ("审查整改", "✅ 已驳回"),
    ("local_fix_done", State.LOCAL_FIXING, State.REVERIFYING): ("本地修复", "✅ 已完成"),
    ("ci_fix_done", State.CI_FIXING, State.REVERIFYING): ("CI 修复", "✅ 已完成"),
    ("ci_fix_done", State.CI_FIXING, State.CI_WAITING): ("CI 修复", "✅ 已完成"),
    ("merge_behind_rebased", State.MERGING, State.REVERIFYING): ("变基", "✅ 已完成"),
    ("merge_behind_rebased", State.REVIEWING, State.REVERIFYING): ("变基", "✅ 已完成"),
}
_FAILURE_EDGES = {
    ("verifying_failed", State.VERIFYING, State.IMPLEMENTING): "初验失败",
    ("reverify_failed_to_local_fix", State.REVERIFYING, State.LOCAL_FIXING): "复验失败",
    ("reverify_failed_to_ci_fix", State.REVERIFYING, State.CI_FIXING): "复验失败",
}
_MERGE_REVERIFY_CODES = {"MERGE_CONFLICT", "BUDGET_EXHAUSTED", "MERGE_REBASE_FAILED"}
_INVALIDATING_MERGE_CODES = _MERGE_REVERIFY_CODES | {"MERGE_GATE_SHA_MISMATCH"}


_PROGRESS_STATES = {
    State.IMPLEMENTING, State.VERIFYING, State.REVIEWING,
    State.RESOLVING, State.LOCAL_FIXING, State.REVERIFYING, State.CI_WAITING,
    State.CI_FIXING, State.MERGING,
}
_PR_OPENED_EDGE = ("pr_opened", State.PR_OPENING, State.REVIEWING)
_PROGRESS_EDGES = {
    ("fast_track_implementing", State.WORKSPACE_READY, State.IMPLEMENTING),
    ("implementing_done", State.IMPLEMENTING, State.VERIFYING),
    ("verifying_failed", State.VERIFYING, State.IMPLEMENTING),
    _PR_OPENED_EDGE,
    ("review_passed", State.REVIEWING, State.CI_WAITING),
    ("review_failed", State.REVIEWING, State.RESOLVING),
    ("resolve_applied", State.RESOLVING, State.REVERIFYING),
    ("resolve_dismissed_only", State.RESOLVING, State.REVIEWING),
    ("local_fix_done", State.LOCAL_FIXING, State.REVERIFYING),
    ("reverify_passed", State.REVERIFYING, State.REVIEWING),
    ("reverify_passed", State.REVERIFYING, State.CI_WAITING),
    ("reverify_failed_to_local_fix", State.REVERIFYING, State.LOCAL_FIXING),
    ("reverify_failed_to_ci_fix", State.REVERIFYING, State.CI_FIXING),
    ("ci_passed", State.CI_WAITING, State.MERGING),
    ("ci_failed", State.CI_WAITING, State.CI_FIXING),
    ("ci_fix_done", State.CI_FIXING, State.REVERIFYING),
    ("ci_fix_done", State.CI_FIXING, State.CI_WAITING),
    ("merge_behind_rebased", State.MERGING, State.REVERIFYING),
    ("merge_conflict_to_local_fix", State.MERGING, State.LOCAL_FIXING),
    ("merge_ci_pending", State.MERGING, State.CI_WAITING),
}
_FINAL_EVENTS = {
    ("waiting_human", State.WAITING_HUMAN): "WAITING_HUMAN",
    ("escalate", State.ESCALATED): "ESCALATED",
    ("merged", State.MERGED): "MERGED",
}


def select_event(st: RunState, cfg: RepoConfig) -> str | None:
    """Select one notification for a newly persisted transition."""
    if not st.history or not isinstance(entry := st.history[-1], dict):
        return None
    event, src, dst = edge = (entry.get("event"), entry.get("from"), entry.get("to"))
    if not all(isinstance(value, str) for value in edge):
        return None
    if dst != st.state or src == dst or not can_transition(src, dst):
        return None

    subscribed = cfg.paseo_notify_events
    if final := _FINAL_EVENTS.get((event, dst)):
        return final if final in subscribed else None
    if edge == _PR_OPENED_EDGE and "PR_OPENED" in subscribed:
        return "PR_OPENED"

    resumed = (event == "resume" and src in PAUSED_STATES) or (
        event == "activate_queued_resume" and src == State.QUEUED
    )
    if resumed and (st.active_agent or st.pending_dispatch):
        return None
    enabled = "PROGRESS" in subscribed or ("HEARTBEAT" in subscribed and cfg.heartbeat_interval_sec > 0)
    if enabled and (edge in _PROGRESS_EDGES or (resumed and dst in _PROGRESS_STATES)):
        return "PROGRESS"
    return None


def _review_label(round_number: int) -> str:
    names = ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十")
    number = names[round_number - 1] if round_number <= len(names) else str(round_number)
    return f"第{number}轮审查"


@dataclass
class _Timeline:
    rows: list[tuple[str, str]] = field(default_factory=list)
    review_results: int = 0
    dev_retry: bool = False
    reverify_label: str = "全量复验"
    review_opened: bool = False
    paused_from_merge: bool = False
    paused_for_conflict: bool = False
    review_approval: int | None = None
    ci_approval: int | None = None

    def invalidate_approvals(self, reason: str, *, ci_only: bool = False) -> None:
        approvals = (self.ci_approval,) if ci_only else (self.review_approval, self.ci_approval)
        for index in approvals:
            if index is not None:
                label, result = self.rows[index]
                self.rows[index] = (label, f"{result}（{reason}，已失效）")
        self.ci_approval = None
        if not ci_only:
            self.review_approval = None

    def review_label(self) -> str:
        if self.review_opened or self.review_results:
            return _review_label(self.review_results + 1)
        return "审查"

    def record(self, entry: dict[str, Any], *, current_escalation: bool) -> None:
        event, src, dst = edge = (entry.get("event"), entry.get("from"), entry.get("to"))
        if dst in {State.WAITING_HUMAN, State.ESCALATED} and event in {"waiting_human", "escalate"}:
            self.paused_from_merge = src == State.MERGING
            self.paused_for_conflict = entry.get("code") == "MERGE_CONFLICT"
        if src == State.REVERIFYING and dst in {State.LOCAL_FIXING, State.REVIEWING, State.ESCALATED, State.WAITING_HUMAN}:
            self.invalidate_approvals("复验后需重新审查")
        if edge in _COMPLETED_EDGES:
            self.rows.append(_COMPLETED_EDGES[edge])
        if edge in _FAILURE_EDGES:
            label = "初验" if src == State.VERIFYING else self.reverify_label
            self.rows.append((label, f"❌ {_FAILURE_EDGES[edge]}"))
        if edge == ("verifying_failed", State.VERIFYING, State.IMPLEMENTING):
            self.dev_retry = True
        elif edge == ("implementing_done", State.IMPLEMENTING, State.VERIFYING):
            label = "开发返工" if self.dev_retry else "开发"
            self.rows.append((label, "✅ 已完成"))
            self.dev_retry = False
        elif edge == ("pr_opened", State.PR_OPENING, State.REVIEWING):
            self.rows.append(("建 PR", "✅ 已创建"))
            self.review_opened = True
        elif edge == ("review_failed", State.REVIEWING, State.RESOLVING):
            self.review_results += 1
            count = entry.get("blocking_count")
            detail = f"，{count} 个阻塞项" if type(count) is int and count >= 0 else ""
            self.rows.append((_review_label(self.review_results), f"❌ 未通过{detail}，进入整改"))
        elif edge == ("escalate", State.REVIEWING, State.ESCALATED):
            # Only these stops follow a blocked CSR result. Preflight failures
            # leave the round open, and _current renders a still-active stop.
            code = entry.get("code")
            if not current_escalation and code in ("BUDGET_EXHAUSTED", "NO_PROGRESS"):
                self.review_results += 1
                self.rows.append((_review_label(self.review_results), f"❌ 未通过，已熔断（{code}）"))
        elif edge == ("review_passed", State.REVIEWING, State.CI_WAITING):
            self.review_results += 1
            score = entry.get("score")
            detail = f"，评分 {score}" if type(score) in (int, float) else ""
            self.review_approval = len(self.rows)
            self.rows.append((_review_label(self.review_results), f"✅ 通过{detail}"))
        elif edge == ("resolve_dismissed_only", State.RESOLVING, State.REVIEWING):
            self.review_opened = True
        elif edge == ("ci_failed", State.CI_WAITING, State.CI_FIXING):
            self.rows.append(("远端 CI", "❌ 未通过"))
        elif edge == ("ci_passed", State.CI_WAITING, State.MERGING):
            self.ci_approval = len(self.rows)
            self.rows.append(("远端 CI", "✅ 通过"))
        elif edge == ("reverify_passed", State.REVERIFYING, State.CI_WAITING):
            self.rows.append((self.reverify_label, "✅ 通过（沿用已通过审查）"))
            self.reverify_label = "全量复验"
        elif edge == ("reverify_passed", State.REVERIFYING, State.REVIEWING):
            self.rows.append((self.reverify_label, "✅ 通过"))
            self.reverify_label = "全量复验"
            self.review_opened = True
        elif event == "merge_behind_rebased" and edge in _COMPLETED_EDGES:
            self.reverify_label = "变基后复验"
            self.invalidate_approvals("基线已变更，原合入资格不再有效", ci_only=entry.get("review_preserved") is True)
        elif event == "merge_conflict_to_local_fix" and src in {State.MERGING, State.REVIEWING} and dst == State.LOCAL_FIXING:
            self.rows.append(("变基", "❌ 存在冲突，进入本地修复"))
            self.invalidate_approvals("变基冲突，原合入资格不再有效")
        elif edge == ("merge_ci_pending", State.MERGING, State.CI_WAITING):
            self.invalidate_approvals("合入终检时 CI 仍在运行", ci_only=True)
        elif (
            event in {"resolve_applied", "local_fix_done", "ci_fix_done"}
            and dst == State.REVERIFYING
            and edge in _COMPLETED_EDGES
        ):
            self.reverify_label = "全量复验"
            self.invalidate_approvals("代码已修改")
        elif event == "resume" and dst == State.REVERIFYING and entry.get("reverify"):
            if self.paused_from_merge or self.paused_for_conflict:
                self.reverify_label = "变基后复验"
            self.invalidate_approvals("恢复后需复验")
        elif event == "resume" and dst == State.CI_WAITING and entry.get("accept_review"):
            self.review_approval = len(self.rows)
            self.rows.append(("人工接受审查", "✅ 已放行，进入 CI"))
        elif edge == ("escalate", State.MERGING, State.ESCALATED):
            if entry.get("code") in _INVALIDATING_MERGE_CODES:
                self.invalidate_approvals("合入终检受阻，原合入资格不再有效")
            elif entry.get("code") == "MERGE_GATE_CI_NOT_GREEN":
                self.invalidate_approvals("合入终检时 CI 未通过", ci_only=True)


def _stage_label(stage: State | None, timeline: _Timeline, st: RunState) -> str:
    if stage == State.REVIEWING:
        return timeline.review_label()
    if stage == State.REVERIFYING:
        if st.reverify_origin == ReverifyOrigin.MERGING_REBASE:
            return "变基后复验"
        return "全量复验"
    if stage == State.IMPLEMENTING and timeline.dev_retry:
        return "开发返工"
    return STAGE_LABELS.get(stage, "交付")


def _remaining(stage: State | None, *, pr_exists: bool) -> tuple[str, ...]:
    early = ("设计", "准备工作区", "开发", "初验", "建 PR", "审查", "远端 CI", "最终合入")
    if stage == State.QUEUED:
        return early[1:]
    if stage in {State.INTAKE, State.DESIGNING, State.DESIGN_FROZEN, State.WORKSPACE_READY,
                 State.IMPLEMENTING, State.VERIFYING, State.PR_OPENING}:
        start = {
            State.INTAKE: 0, State.DESIGNING: 1, State.DESIGN_FROZEN: 2, State.WORKSPACE_READY: 2,
            State.IMPLEMENTING: 3, State.VERIFYING: 4, State.PR_OPENING: 5,
        }[stage]
        return early[start:]
    if stage in {State.RESOLVING, State.REVERIFYING, State.LOCAL_FIXING, State.CI_FIXING}:
        review = ("重新审查", "远端 CI", "最终合入")
        if stage in {State.LOCAL_FIXING, State.CI_FIXING}:
            return ("全量复验", *review)
        if stage == State.RESOLVING:
            return review
        return review if pr_exists else ("审查", "远端 CI", "最终合入")
    if stage == State.REVIEWING:
        return ("远端 CI", "最终合入")
    if stage in {State.CI_WAITING, State.MERGING}:
        return ("最终合入",)
    return ()


def _current(st: RunState, timeline: _Timeline, confidence: str) -> tuple[str, str, str, State | None]:
    state = st.state
    stage = state
    if state in {State.WAITING_HUMAN, State.ESCALATED}:
        stage = st.escalation.paused_from_state if st.escalation else None
        if stage == State.QUEUED:
            stage = st.resume_target_state or stage
        label = _stage_label(stage, timeline, st)
        detail = "⏸ 暂停，等待人工决定" if state == State.WAITING_HUMAN else "❌ 已熔断"
        if st.escalation and st.escalation.code:
            detail += f"（{display_text(st.escalation.code, 48)}）"
        if stage == State.MERGING and st.escalation and st.escalation.code in _MERGE_REVERIFY_CODES:
            stage = State.REVERIFYING
        return label, detail, f"{label} · {detail}", stage
    if state == State.MERGED:
        return "最终合入", "✅ 已合入", "已合入", None
    if state == State.ABORTED:
        return "交付", "已中止", "已中止", None
    if state == State.QUEUED:
        stage = st.resume_target_state or state
        label = _stage_label(stage, timeline, st)
        detail = "⏳ 排队等待" if stage == state else "⏳ 排队等待恢复"
        return label, detail, f"{label} · {detail}", stage
    label = _stage_label(stage, timeline, st)
    detail = {"confirmed": "🔄 进行中", "last_seen": "🔄 当时进入"}.get(confidence, "🔄 已进入")
    summary = f"{label} · {detail}"
    if timeline.rows and st.history:
        edge = st.history[-1]
        if isinstance(edge, dict) and edge.get("to") == stage and edge.get("event") in {
            "implementing_done", "verifying_failed", "verifying_passed",
            "pr_opened", "review_failed", "review_passed", "resolve_applied",
            "resolve_dismissed_only", "local_fix_done", "ci_failed", "ci_fix_done",
            "reverify_passed", "reverify_failed_to_local_fix", "reverify_failed_to_ci_fix",
            "ci_passed", "merge_behind_rebased",
        }:
            previous_label, result = timeline.rows[-1]
            summary = f"{previous_label} · {result}，{summary}"
    return label, detail, summary, stage


def build_progress(st: RunState, cfg: RepoConfig, *, confidence: str = "confirmed") -> ProgressView:
    """Read the stored run snapshot without modifying it or consulting external state."""
    timeline = _Timeline()
    for i, entry in enumerate(st.history):
        if isinstance(entry, dict):
            timeline.record(entry, current_escalation=st.state == State.ESCALATED and i == len(st.history) - 1)

    label, detail, summary, stage = _current(st, timeline, confidence)
    timeline.rows.append((label, detail))
    if st.state == State.ESCALATED and stage == State.REVERIFYING and label == "合入终检":
        timeline.rows.append(("变基后复验", "⏳ 待完成"))
    elif (
        stage == State.MERGING and st.state == State.ESCALATED
        and st.escalation and st.escalation.code == "MERGE_GATE_CI_NOT_GREEN"
    ):
        timeline.rows.append(("远端 CI", "⏳ 待重新确认"))
    remaining = _remaining(stage, pr_exists=st.pr_number is not None)
    if stage == State.REVERIFYING and st.review_carryover_head_sha:
        remaining = ("远端 CI", "最终合入")
    timeline.rows.extend((step, "⏳ 待完成") for step in remaining)
    quotas = tuple(
        (label, getattr(st.budgets, key), effective_budget_limit(st, cfg, key, "max_" + key))
        for label, key in zip(_BUDGET_LABELS, BUDGET_KEYS, strict=True)
    )
    return ProgressView(summary, tuple(timeline.rows), quotas)


def display_text(value: str, limit: int) -> str:
    """Keep untrusted fields on one line and neutralize Markdown controls."""
    cleaned = "".join(" " if unicodedata.category(c) in {"Cc", "Cf", "Cs"} else c for c in value)
    text = " ".join(cleaned.split()).translate(str.maketrans("|[]`<>\\:*~@&", "｜［］｀＜＞＼：＊～＠＆"))
    text = re.sub(r"(?i)www\.", "www．", text)
    # Neutralize opening emphasis delimiters without damaging trailing underscores in paths.
    text = re.sub(r"(?<!\w)_+(?=[^\s_])", lambda m: "＿" * len(m[0]), text)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def render_progress_tables(view: ProgressView, *, max_chars: int) -> str:
    """Fold complete older rounds. Never cut a table or hide the latest result."""
    header = "| 环节 | 当前进展 |\n| --- | --- |\n"
    quota = "\n| 轮次额度 | 已用 / 有效上限 |\n| --- | --- |\n" + "\n".join(
        f"| {label} | {used} / {limit} |" for label, used, limit in view.quotas
    )
    lines = [f"| {display_text(label, 60)} | {display_text(detail, 100)} |\n"
             for label, detail in view.rows]
    remaining = max_chars - len(header) - len(quota)
    if sum(map(len, lines)) <= remaining:
        return header + "".join(lines) + quota

    current = len(lines) - 1
    while current > 0 and view.rows[current][1] == "⏳ 待完成":
        current -= 1
    reviews = [i for i, (label, _) in enumerate(view.rows[:current])
               if label.startswith("第") and label.endswith("轮审查")]
    # Retain the latest review with its remediation and the current/future rows.
    keep = reviews[-1] if reviews else max(0, current - 1)
    boundaries = set(reviews)
    length = 0
    for i in range(len(lines) - 1, 0, -1):
        length += len(lines[i])
        if length > remaining:
            break
        if i > keep or (reviews and i > reviews[0] and i not in boundaries):
            continue
        span = f"前 {i} 项"
        if i in boundaries and i > reviews[0]:
            span = f"第 1–{reviews.index(i)} 轮及此前步骤"
        folded = f"| {span} | 已折叠，详见运行记录 |\n"
        if length + len(folded) <= remaining:
            return header + folded + "".join(lines[i:]) + quota
    # One review may itself contain many local retries. Keep the review result
    # and final transition on opposite sides of a nested retry summary.
    if reviews and current - keep > 2:
        older = f"| 前 {len(reviews) - 1} 轮及此前步骤 | 已折叠 |\n" if len(reviews) > 1 else ""
        retries = f"| 轮内 {current - keep - 2} 项 | 已折叠，详见运行记录 |\n"
        compact = older + lines[keep] + retries + "".join(lines[current - 1:])
        if len(compact) <= remaining:
            return header + compact + quota
    raise ValueError("Insufficient room for mandatory progress rows")
