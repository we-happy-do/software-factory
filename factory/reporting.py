"""L4 delivery/escalation report rendering and best-effort notifications."""

from __future__ import annotations

import contextlib
import copy
import shlex
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory.models import AgentStatus, IntakeSpec, RepoConfig, RunState
from factory.notify import send_desktop_notification
from factory.review_budget import (
    build_review_budget_summary,
    extract_conflict_compensation_events,
)
from factory.runner.base import AgentRunner, RunnerError
from factory.states import PAUSED_STATES, State, VerifySubstep
from factory.store import RunStore

PASEO_NOTIFY_MAX_CHARS: int = 1500

_GUARDRAIL_FOOTER: str = (
    "操作纪律（只读汇报）：请仅以只读方式阅读上述报告并向用户简洁汇报当前进展与建议，"
    "等待用户明确决策；严禁未经用户确认自动执行 `factory.cli resume`、`factory.cli abort` 或修改目标仓代码。"
)

_HEARTBEAT_GUARDRAIL_FOOTER: str = (
    "操作纪律（只读心跳）：本心跳仅表示后台内核仍在等待当前阶段完成，不代表已产生新进展，也无需人工决策；"
    "请仅向用户简洁汇报当前等待状态，严禁自动执行 `factory.cli resume`、`factory.cli abort` 或修改目标仓代码。"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_wait_elapsed(elapsed_sec: float | int) -> str:
    total = max(0, int(elapsed_sec))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        minutes, seconds = divmod(total, 60)
        return f"{minutes}m{seconds:02d}s ({total}s)"
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours}h{minutes:02d}m{seconds:02d}s ({total}s)"


def _append_notify_error(store: RunStore, event: str, caller_id: str, exc: Exception) -> None:
    log_line = (
        f"[{_utc_now_iso()}] event={event} caller_agent_id={caller_id} "
        f"error={type(exc).__name__}: {exc}\n"
    )
    with contextlib.suppress(OSError):
        store.logs_dir.mkdir(parents=True, exist_ok=True)
        with (store.logs_dir / "notify.log").open("a", encoding="utf-8") as fh:
            fh.write(log_line)


def write_report(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _render_concurrency_metrics_lines(state: RunState) -> list[str]:
    m = state.concurrency_metrics.to_public_dict()
    return [
        "## 并发与返工统计",
        f"- `queued_wait_sec`: {m['queued_wait_sec']}s",
        f"- `pre_verify_merge_wait_sec`: {m['pre_verify_merge_wait_sec']}s"
        f" (waited={m['pre_verify_merge_waited']}, reason={m['pre_verify_merge_wait_reason'] or 'none'})",
        f"- `group_lock_wait_sec`: {m['group_lock_wait_sec']}s",
        f"- `verify_slot_wait_sec`: {m['verify_slot_wait_sec']}s",
        f"- `merge_lock_wait_sec`: {m['merge_lock_wait_sec']}s",
        f"- `auto_rebase_count`: {m['auto_rebase_count']}",
        f"- `baseline_reverify_count`: {m['baseline_reverify_count']}",
        f"- `baseline_rereview_count`: {m['baseline_rereview_count']}",
        f"- `conflict_escalation_count`: {m['conflict_escalation_count']}",
    ]


def _render_review_budget_lines(state: RunState, repo_cfg: RepoConfig | None) -> list[str]:
    rb = build_review_budget_summary(state, repo_cfg)
    pending = rb["pending_compensation"]
    pending_str = (
        f"PR #{pending['pr_number']} ({pending['source']}, invalidated={pending['invalidated_head_sha']})"
        if isinstance(pending, dict)
        else "none"
    )
    lines = [
        "## 检视额度明细",
        f"- `base_limit`: {rb['base_limit']}",
        f"- `used`: {rb['used']}",
        f"- `manual_extra`: {rb['manual_extra']}",
        f"- `conflict_compensated`: {rb['conflict_compensated']} / `compensation_cap`: {rb['compensation_cap']}",
        f"- `effective_limit`: {rb['effective_limit']} | `remaining`: {rb['remaining']}",
        f"- `pending_compensation`: {pending_str}",
    ]
    for ev in extract_conflict_compensation_events(state.history):
        granted = ev["review_budget_compensated"]
        reason = ev.get("review_budget_compensation_reason") or "merging_conflict"
        old_sha = ev.get("invalidated_review_head_sha") or ""
        new_sha = ev.get("new_head_sha") or ""
        if granted:
            lines.append(f"- 冲突补偿记录: `+{granted}` ({reason}, `{old_sha}` -> `{new_sha}`)")
        else:
            skip = ev.get("review_budget_compensation_skipped_reason") or "skipped"
            lines.append(f"- 冲突补偿记录: `+0` (skipped={skip}, {reason}, `{old_sha}` -> `{new_sha}`)")
    return lines


def _format_history_line(idx: int, entry: dict[str, Any]) -> str:
    base = f"{idx}. `{entry.get('from')}` -> `{entry.get('to')}` ({entry.get('event')})"
    if "review_budget_compensated" not in entry:
        return base
    granted = int(entry["review_budget_compensated"])
    reason = entry.get("review_budget_compensation_reason") or "merging_conflict"
    old_sha = entry.get("invalidated_review_head_sha") or ""
    new_sha = entry.get("new_head_sha") or ""
    if granted:
        return f"{base} [conflict_compensation=+{granted}, reason={reason}, {old_sha}->{new_sha}]"
    skip = entry.get("review_budget_compensation_skipped_reason") or "skipped"
    return f"{base} [conflict_compensation=+0, skipped={skip}, reason={reason}, {old_sha}->{new_sha}]"


def render_delivery_report(
    intake: IntakeSpec, state: RunState, *, repo_cfg: RepoConfig | None = None
) -> str:
    merge_sha = next(
        (
            str(e["merge_commit_sha"])
            for e in reversed(state.history)
            if e.get("event") == "merged" and e.get("merge_commit_sha")
        ),
        "",
    )
    lines = [
        f"# 交付报告 — {intake.title}",
        "",
        f"- **Run ID**: `{state.run_id}`",
        f"- **Repo**: `{state.repo_name}` (`{state.base_branch}`)",
        f"- **Branch**: `{state.branch or ''}`",
        f"- **PR**: `#{state.pr_number}` ({state.pr_url or ''})",
        f"- **HEAD SHA**: `{state.head_sha or ''}`",
        f"- **Merge Commit SHA**: `{merge_sha}`",
        f"- **UI Evidence Gist**: `{state.ui_evidence_gist_id or 'none'}`",
        "",
        "## 预算消耗统计",
        f"- `dev_fix_rounds`: {state.budgets.dev_fix_rounds}",
        f"- `review_rounds`: {state.budgets.review_rounds}",
        f"- `local_fix_rounds`: {state.budgets.local_fix_rounds}",
        f"- `ci_fix_rounds`: {state.budgets.ci_fix_rounds}",
        f"- `rebase_rounds`: {state.budgets.rebase_rounds}",
        "",
        *_render_review_budget_lines(state, repo_cfg),
        "",
        "## 状态迁移轨迹",
        *[_format_history_line(i, e) for i, e in enumerate(state.history, 1)],
        "",
        *_render_concurrency_metrics_lines(state),
    ]
    return "\n".join(lines) + "\n"


def render_escalation_report(
    intake: IntakeSpec, state: RunState, run_dir: Path, *, repo_cfg: RepoConfig | None = None
) -> str:
    esc = state.escalation
    code = esc.code if esc else "UNKNOWN"
    reason = esc.reason if esc else (state.last_error_summary or "未提供原因")
    paused_from = esc.paused_from_state.value if esc else state.state.value
    evidence = esc.evidence_paths if esc else []
    actions = esc.suggested_actions if esc else []
    quoted_run_dir = shlex.quote(str(run_dir))
    rendered_actions = list(actions)
    if code == "MERGE_CONFLICT":
        rendered_actions.append(
            f"`python3 -m factory.cli resume --run {quoted_run_dir} --reverify --detach`"
        )
    elif not rendered_actions:
        rendered_actions.append(
            f"`python3 -m factory.cli resume --run {quoted_run_dir} --detach`"
        )
    lines = [
        f"# 挂起 / 熔断报告 — {intake.title}",
        "",
        f"- **Run ID**: `{state.run_id}` | **Repo**: `{state.repo_name}`",
        f"- **当前状态**: `{state.state.value}` | **暂停来源阶段**: `{paused_from}`",
        f"- **原因代码**: `{code}`",
        f"- **详细说明**: {reason}",
        "",
        "## 证据与日志路径",
        *([f"- `{p}`" for p in evidence] or ["- （无附加文件）"]),
        "",
        "## 建议恢复操作",
        *[f"- {act}" for act in rendered_actions],
        "",
        *_render_review_budget_lines(state, repo_cfg),
        "",
        *_render_concurrency_metrics_lines(state),
    ]
    return "\n".join(lines) + "\n"


def render_paseo_callback_message(
    event: str,
    intake: IntakeSpec,
    state: RunState,
    run_dir: Path,
    *,
    report_path: Path | None = None,
    stage: State | str | None = None,
    substep: VerifySubstep | str | None = None,
    round_num: int | None = None,
    wait_elapsed_sec: float | int | None = None,
) -> str:
    """Render a bounded `[factory-notify]` callback preserving header, paths, and guardrail footer."""
    if event == "HEARTBEAT":
        if stage is None:
            stage_str = state.state.value
        elif isinstance(stage, State):
            stage_str = stage.value
        else:
            stage_str = str(stage)
        if substep is None:
            substep_str: str | None = None
        elif isinstance(substep, VerifySubstep):
            substep_str = substep.value
        else:
            substep_str = str(substep).strip() or None
        stage_line = f"Stage: {stage_str}/{substep_str}" if substep_str else f"Stage: {stage_str}"
        fixed_prefix_lines = [
            f"[factory-notify] HEARTBEAT | repo={state.repo_name} | run_id={state.run_id}",
            stage_line,
        ]
        if round_num is not None:
            fixed_prefix_lines.append(f"Round: {round_num}")
        if wait_elapsed_sec is not None:
            fixed_prefix_lines.append(
                f"本次等待耗时（单调时钟）: {_format_wait_elapsed(wait_elapsed_sec)}"
            )
        fixed_prefix_lines.append(f"Run Dir: {run_dir}")
        if state.pr_url:
            if state.pr_number is not None:
                fixed_prefix_lines.append(f"PR: #{state.pr_number} ({state.pr_url})")
            else:
                fixed_prefix_lines.append(f"PR: {state.pr_url}")
        detail_lines: list[str] = [f"Title: {intake.title}"]
        suffix = _HEARTBEAT_GUARDRAIL_FOOTER
    else:
        fixed_prefix_lines = [
            f"[factory-notify] {event} | repo={state.repo_name} | run_id={state.run_id}",
            f"State: {state.state.value}",
            f"Run Dir: {run_dir}",
        ]
        if state.pr_url:
            if state.pr_number is not None:
                fixed_prefix_lines.append(f"PR: #{state.pr_number} ({state.pr_url})")
            else:
                fixed_prefix_lines.append(f"PR: {state.pr_url}")
        if report_path is not None:
            fixed_prefix_lines.append(f"Report: {report_path}")

        detail_lines = [f"Title: {intake.title}"]
        if event in {"WAITING_HUMAN", "ESCALATED"} or state.escalation is not None:
            esc = state.escalation
            if esc is not None:
                detail_lines.append(f"Code: {esc.code}")
                detail_lines.append(f"Reason: {esc.reason}")
                if esc.evidence_paths:
                    detail_lines.append("Evidence: " + ", ".join(esc.evidence_paths))
            elif state.last_error_summary:
                detail_lines.append(f"Summary: {state.last_error_summary}")
        elif event == "MERGED":
            if state.branch:
                detail_lines.append(f"Branch: {state.branch}")
            merge_sha = next(
                (
                    str(e["merge_commit_sha"])
                    for e in reversed(state.history)
                    if e.get("event") == "merged" and e.get("merge_commit_sha")
                ),
                "",
            )
            if merge_sha:
                detail_lines.append(f"Merge Commit: {merge_sha}")
        elif event == "PR_OPENED":
            if state.branch:
                detail_lines.append(f"Branch: {state.branch}")
            if state.head_sha:
                detail_lines.append(f"HEAD: {state.head_sha}")
        suffix = _GUARDRAIL_FOOTER

    prefix = "\n".join(fixed_prefix_lines)
    details = "\n".join(detail_lines)

    # Layout: "{prefix}\n{details}\n\n{suffix}" -> separator overhead is 3 chars.
    budget = PASEO_NOTIFY_MAX_CHARS - len(prefix) - len(suffix) - 3
    if details and budget >= len(details):
        return f"{prefix}\n{details}\n\n{suffix}"
    if details and budget >= 4:
        truncated = details[: budget - 3].rstrip() + "..."
        return f"{prefix}\n{truncated}\n\n{suffix}"
    if len(prefix) + len(suffix) + 2 <= PASEO_NOTIFY_MAX_CHARS:
        return f"{prefix}\n\n{suffix}"

    # Extreme fallback when fixed prefix itself exceeds remaining budget: preserve header and footer.
    prefix_budget = PASEO_NOTIFY_MAX_CHARS - len(suffix) - 2
    if prefix_budget >= 4:
        return f"{prefix[: prefix_budget - 3].rstrip()}...\n\n{suffix}"
    return suffix[:PASEO_NOTIFY_MAX_CHARS]


def notify_paseo_caller(
    event: str,
    *,
    store: RunStore,
    repo_cfg: RepoConfig,
    intake: IntakeSpec,
    state: RunState,
    runner: AgentRunner,
    report_path: Path | None = None,
    stage: State | str | None = None,
    substep: VerifySubstep | str | None = None,
    round_num: int | None = None,
    wait_elapsed_sec: float | int | None = None,
) -> bool:
    """Best-effort asynchronous callback to the originating Paseo session; never raises."""
    caller_id = (state.caller_agent_id or "").strip()
    if not caller_id:
        return False
    if event == "HEARTBEAT" and repo_cfg.heartbeat_interval_sec <= 0:
        return False
    if event not in repo_cfg.paseo_notify_events:
        return False
    sender = getattr(runner, "send_message", None)
    if not callable(sender):
        return False

    message = render_paseo_callback_message(
        event,
        intake,
        state,
        store.run_dir,
        report_path=report_path,
        stage=stage,
        substep=substep,
        round_num=round_num,
        wait_elapsed_sec=wait_elapsed_sec,
    )
    try:
        sender(caller_id, message, behavior="queue")
        return True
    except (RunnerError, OSError) as exc:
        _append_notify_error(store, event, caller_id, exc)
        return False


def wait_for_agent_with_heartbeat(
    *,
    agent_id: str,
    timeout_sec: int,
    store: RunStore,
    repo_cfg: RepoConfig,
    intake: IntakeSpec,
    state: RunState,
    runner: AgentRunner,
    stage: State,
    substep: VerifySubstep | None,
    round_num: int,
    clock_fn: Callable[[], float] = time.monotonic,
    wait_fn: Callable[[threading.Event, float], bool] | None = None,
) -> AgentStatus:
    """Wait on a stage agent once while emitting cancellable, rate-limited Paseo heartbeats."""
    interval_sec = repo_cfg.heartbeat_interval_sec
    caller_id = (state.caller_agent_id or "").strip()
    if (
        interval_sec <= 0
        or "HEARTBEAT" not in repo_cfg.paseo_notify_events
        or not caller_id
        or not callable(getattr(runner, "send_message", None))
    ):
        return runner.wait(agent_id, timeout_sec)

    state_snapshot = copy.deepcopy(state)
    cfg_snapshot = copy.deepcopy(repo_cfg)
    intake_snapshot = copy.deepcopy(intake)
    wait_started_at = clock_fn()
    stop_event = threading.Event()
    effective_wait = wait_fn if wait_fn is not None else (lambda ev, sec: ev.wait(sec))

    def _heartbeat_loop() -> None:
        next_tick = wait_started_at + interval_sec
        while not stop_event.is_set():
            delay = next_tick - clock_fn()
            if delay > 0 and (effective_wait(stop_event, delay) or stop_event.is_set()):
                break
            if stop_event.is_set():
                break
            now = clock_fn()
            if now < next_tick:
                continue
            elapsed = max(0.0, now - wait_started_at)
            try:
                notify_paseo_caller(
                    "HEARTBEAT",
                    store=store,
                    repo_cfg=cfg_snapshot,
                    intake=intake_snapshot,
                    state=state_snapshot,
                    runner=runner,
                    stage=stage,
                    substep=substep,
                    round_num=round_num,
                    wait_elapsed_sec=elapsed,
                )
            except Exception as exc:
                _append_notify_error(store, "HEARTBEAT", caller_id, exc)
            if stop_event.is_set():
                break
            after_send = clock_fn()
            steps = int((after_send - wait_started_at) // interval_sec) + 1
            next_tick = wait_started_at + steps * interval_sec

    thread = threading.Thread(
        target=_heartbeat_loop,
        name=f"factory-heartbeat-{state_snapshot.run_id}",
        daemon=True,
    )
    thread.start()
    try:
        return runner.wait(agent_id, timeout_sec)
    finally:
        stop_event.set()


def finalize_run_reports_and_notify(
    store: RunStore,
    repo_cfg: RepoConfig,
    intake: IntakeSpec,
    state: RunState,
    runner: AgentRunner,
) -> None:
    """Write delivery/escalation reports and dispatch desktop + Paseo callbacks."""
    if state.state == State.MERGED:
        report_path = write_report(
            store.run_dir / "delivery-report.md",
            render_delivery_report(intake, state, repo_cfg=repo_cfg),
        )
        send_desktop_notification(
            f"[factory:{repo_cfg.name}] 已合入 PR #{state.pr_number}",
            f"{intake.title} ({state.run_id})",
            enabled=repo_cfg.desktop_notify,
        )
        notify_paseo_caller(
            "MERGED",
            store=store,
            repo_cfg=repo_cfg,
            intake=intake,
            state=state,
            runner=runner,
            report_path=report_path,
        )
    elif state.state in PAUSED_STATES:
        report_path = write_report(
            store.run_dir / "escalation-report.md",
            render_escalation_report(intake, state, store.run_dir, repo_cfg=repo_cfg),
        )
        esc = state.escalation
        detail = f"{esc.code}: {esc.reason}" if esc else (state.last_error_summary or state.state.value)
        send_desktop_notification(
            f"[factory:{repo_cfg.name}] {state.state.value}",
            detail,
            enabled=repo_cfg.desktop_notify,
        )
        notify_paseo_caller(
            state.state.value,
            store=store,
            repo_cfg=repo_cfg,
            intake=intake,
            state=state,
            runner=runner,
            report_path=report_path,
        )
