"""L4 delivery/escalation report rendering and best-effort notifications."""

from __future__ import annotations

import contextlib
import shlex
from datetime import datetime, timezone
from pathlib import Path

from factory.models import IntakeSpec, RepoConfig, RunState
from factory.notify import send_desktop_notification
from factory.runner.base import AgentRunner, RunnerError
from factory.states import PAUSED_STATES, State
from factory.store import RunStore

PASEO_NOTIFY_MAX_CHARS: int = 1500

_GUARDRAIL_FOOTER: str = (
    "操作纪律（只读汇报）：请仅以只读方式阅读上述报告并向用户简洁汇报当前进展与建议，"
    "等待用户明确决策；严禁未经用户确认自动执行 `factory.cli resume`、`factory.cli abort` 或修改目标仓代码。"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_report(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def render_delivery_report(intake: IntakeSpec, state: RunState) -> str:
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
        "## 状态迁移轨迹",
        *[
            f"{i}. `{e.get('from')}` -> `{e.get('to')}` ({e.get('event')})"
            for i, e in enumerate(state.history, 1)
        ],
    ]
    return "\n".join(lines) + "\n"


def render_escalation_report(intake: IntakeSpec, state: RunState, run_dir: Path) -> str:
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
    ]
    return "\n".join(lines) + "\n"


def render_paseo_callback_message(
    event: str,
    intake: IntakeSpec,
    state: RunState,
    run_dir: Path,
    *,
    report_path: Path | None = None,
) -> str:
    """Render a bounded `[factory-notify]` callback preserving header, paths, and guardrail footer."""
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

    detail_lines: list[str] = [f"Title: {intake.title}"]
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

    prefix = "\n".join(fixed_prefix_lines)
    suffix = _GUARDRAIL_FOOTER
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
) -> bool:
    """Best-effort asynchronous callback to the originating Paseo session; never raises."""
    caller_id = (state.caller_agent_id or "").strip()
    if not caller_id:
        return False
    if event not in repo_cfg.paseo_notify_events:
        return False
    sender = getattr(runner, "send_message", None)
    if not callable(sender):
        return False

    message = render_paseo_callback_message(
        event, intake, state, store.run_dir, report_path=report_path
    )
    try:
        sender(caller_id, message, behavior="queue")
        return True
    except (RunnerError, OSError) as exc:
        log_line = (
            f"[{_utc_now_iso()}] event={event} caller_agent_id={caller_id} "
            f"error={type(exc).__name__}: {exc}\n"
        )
        with contextlib.suppress(OSError):
            store.logs_dir.mkdir(parents=True, exist_ok=True)
            with (store.logs_dir / "notify.log").open("a", encoding="utf-8") as fh:
                fh.write(log_line)
        return False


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
            render_delivery_report(intake, state),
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
            render_escalation_report(intake, state, store.run_dir),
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
