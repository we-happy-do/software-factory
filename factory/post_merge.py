"""L4 generic post-merge wrap-up pipeline: cleanup, safe main-repo pull, and user commands."""

from __future__ import annotations

import contextlib
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

from factory.cmd_runner import run_logged_command
from factory.models import RepoConfig, RunState
from factory.queue_store import fast_forward_main_repo
from factory.runner.base import AgentRunner
from factory.states import State
from factory.store import RunStore

DEFAULT_POST_MERGE_CMD_TIMEOUT_SEC: int = 300

CleanupFn = Callable[[RunStore, RepoConfig, RunState, AgentRunner], tuple[RunState, bool]]


def _prev_steps_by_name(state: RunState) -> dict[str, dict[str, Any]]:
    pm = state.post_merge
    if not isinstance(pm, dict):
        return {}
    raw_steps = pm.get("steps")
    if not isinstance(raw_steps, list):
        return {}
    return {
        str(item["name"]): dict(item)
        for item in raw_steps
        if isinstance(item, dict) and item.get("name")
    }


def _is_cleanup_settled(state: RunState) -> bool:
    binding = state.paseo_workspace
    if binding is not None:
        return binding.archive_status == "done"
    retained = (
        state.created_worktree_by_factory
        and state.worktree_path is not None
        and bool(state.worktree_path)
        and Path(state.worktree_path).exists()
    )
    return not (retained or state.active_agent or state.pending_dispatch)


def _run_cleanup_wrapup(
    store: RunStore,
    repo_cfg: RepoConfig,
    state: RunState,
    runner: AgentRunner,
    *,
    retry_only: bool,
    prev_steps: dict[str, dict[str, Any]],
    cleanup_fn: CleanupFn | None,
) -> tuple[RunState, dict[str, Any]]:
    prev = prev_steps.get("cleanup")
    if (
        retry_only
        and prev is not None
        and prev.get("status") == "ok"
        and _is_cleanup_settled(state)
    ):
        return state, prev

    cleaned_ok = True
    if cleanup_fn is not None:
        state, cleaned_ok = cleanup_fn(store, repo_cfg, state, runner)

    ok = cleaned_ok and _is_cleanup_settled(state)
    cleanup_log = store.logs_dir / "paseo-cleanup.log"
    step: dict[str, Any] = {
        "name": "cleanup",
        "status": "ok" if ok else "failed",
        "detail": (
            "workspace & branch cleanup completed"
            if ok
            else (
                (
                    state.paseo_workspace.error
                    if state.paseo_workspace and state.paseo_workspace.error
                    else None
                )
                or "cleanup failed (see logs/paseo-cleanup.log)"
            )
        ),
    }
    if not ok or cleanup_log.is_file():
        step["log_path"] = str(cleanup_log)
    return state, step


def _run_pull_wrapup(
    store: RunStore,
    repo_cfg: RepoConfig,
    state: RunState,
    *,
    retry_only: bool,
    prev_steps: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    prev = prev_steps.get("pull")
    if retry_only and prev is not None and prev.get("status") == "ok":
        return prev

    if not repo_cfg.queue.auto_pull_on_merge:
        return {
            "name": "pull",
            "status": "skipped",
            "detail": "auto_pull_on_merge disabled",
        }

    pull_log = store.logs_dir / "post-merge-pull.log"
    base_branch = (state.base_branch or repo_cfg.base_branch).strip().removeprefix("origin/")
    ok, detail = fast_forward_main_repo(Path(repo_cfg.root), base_branch, log_path=pull_log)
    if ok:
        status = "ok"
    elif detail.startswith("skipped:"):
        status = "skipped"
    else:
        status = "failed"
    return {
        "name": "pull",
        "status": status,
        "detail": detail,
        "log_path": str(pull_log),
    }


def _last_non_empty_line(text: str, limit: int = 160) -> str:
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped if len(stripped) <= limit else stripped[: limit - 3] + "..."
    return ""


def _run_commands_wrapup(
    store: RunStore,
    repo_cfg: RepoConfig,
    *,
    pull_step: dict[str, Any],
    retry_only: bool,
    prev_steps: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    pull_blocked = repo_cfg.queue.auto_pull_on_merge and pull_step.get("status") != "ok"
    repo_root = Path(repo_cfg.root).expanduser().resolve()

    for idx, raw_cmd in enumerate(repo_cfg.post_merge_commands, start=1):
        name = f"cmd:{idx}"
        cmd = list(raw_cmd)
        cmd_desc = shlex.join(cmd)
        prev = prev_steps.get(name)
        if (
            retry_only
            and prev is not None
            and prev.get("status") == "ok"
            and prev.get("command") == cmd_desc
        ):
            steps.append(prev)
            continue

        if pull_blocked:
            steps.append(
                {
                    "name": name,
                    "status": "skipped",
                    "detail": "主干拉取未完成，已顺延跳过",
                    "command": cmd_desc,
                }
            )
            continue

        log_path = store.logs_dir / f"post-merge-cmd-{idx}.log"
        res = run_logged_command(
            cmd,
            cwd=repo_root,
            log_path=log_path,
            timeout_sec=DEFAULT_POST_MERGE_CMD_TIMEOUT_SEC,
        )
        if res.returncode == 0:
            steps.append(
                {
                    "name": name,
                    "status": "ok",
                    "detail": f"exit 0 ({res.duration_sec:.1f}s)",
                    "log_path": str(res.log_path),
                    "command": cmd_desc,
                }
            )
        else:
            if res.timed_out:
                detail = f"timed out after {DEFAULT_POST_MERGE_CMD_TIMEOUT_SEC}s"
            else:
                tail = _last_non_empty_line(res.tail)
                detail = f"exit {res.returncode}: {tail}" if tail else f"exit {res.returncode}"
            steps.append(
                {
                    "name": name,
                    "status": "failed",
                    "detail": detail,
                    "log_path": str(res.log_path),
                    "command": cmd_desc,
                }
            )
    return steps


def run_post_merge_wrapup(
    store: RunStore,
    repo_cfg: RepoConfig,
    state: RunState,
    runner: AgentRunner,
    *,
    retry_only: bool = False,
    cleanup_fn: CleanupFn | None = None,
) -> RunState:
    """Execute or idempotently retry post-merge cleanup, safe pull, and custom commands.

    Caller owns `worker.lock`. Never rolls back `MERGED` or raises on wrap-up faults.
    """
    if state.state != State.MERGED:
        return state

    prev_steps = _prev_steps_by_name(state) if retry_only else {}
    state, cleanup_step = _run_cleanup_wrapup(
        store,
        repo_cfg,
        state,
        runner,
        retry_only=retry_only,
        prev_steps=prev_steps,
        cleanup_fn=cleanup_fn,
    )
    pull_step = _run_pull_wrapup(
        store,
        repo_cfg,
        state,
        retry_only=retry_only,
        prev_steps=prev_steps,
    )
    cmd_steps = _run_commands_wrapup(
        store,
        repo_cfg,
        pull_step=pull_step,
        retry_only=retry_only,
        prev_steps=prev_steps,
    )
    steps = [cleanup_step, pull_step, *cmd_steps]
    overall = (
        "ok"
        if all(
            s.get("status") == "ok"
            or (
                s.get("name") == "pull"
                and s.get("status") == "skipped"
                and not repo_cfg.queue.auto_pull_on_merge
            )
            for s in steps
        )
        else "incomplete"
    )
    post_merge_data: dict[str, Any] = {"overall": overall, "steps": steps}
    if prompt := repo_cfg.post_merge_prompt.strip():
        post_merge_data["prompt"] = prompt
    state.post_merge = post_merge_data
    with contextlib.suppress(OSError):
        store.save_state(state)
    return state


def _extract_post_merge_prompt(pm: dict[str, Any]) -> str:
    raw = pm.get("prompt")
    return raw.strip() if isinstance(raw, str) else ""


def render_post_merge_lines(state: RunState) -> list[str]:
    pm = state.post_merge
    if not isinstance(pm, dict):
        return []
    steps = pm.get("steps") if isinstance(pm.get("steps"), list) else []
    prompt = _extract_post_merge_prompt(pm)
    if not steps and not prompt:
        return []
    lines = ["", "## 合入后收尾", f"- **总体状态**: `{pm.get('overall') or 'unknown'}`"]
    for item in steps:
        if not isinstance(item, dict):
            continue
        cmd, log_path = item.get("command"), item.get("log_path")
        label = f"`{item.get('name') or ''}` (`{cmd}`)" if cmd else f"`{item.get('name') or ''}`"
        suffix = f"（日志：`{log_path}`）" if log_path else ""
        lines.append(
            f"- {label}: `{item.get('status') or ''}` — {item.get('detail') or ''}{suffix}"
        )
    if prompt:
        lines.extend(["", "### 收尾提示词（交由前台核对）", prompt])
    return lines


def post_merge_notify_lines(state: RunState, compact: bool) -> list[str]:
    pm = state.post_merge
    if not isinstance(pm, dict):
        return []
    lines: list[str] = []
    if isinstance(steps := pm.get("steps"), list) and steps:
        if pm.get("overall") == "ok":
            lines.append("收尾：全部完成")
        else:
            bad = [
                f"{s.get('name')}: {s.get('status')}"
                for s in steps
                if isinstance(s, dict)
                and s.get("status") != "ok"
                and not (
                    s.get("name") == "pull" and s.get("detail") == "auto_pull_on_merge disabled"
                )
            ]
            summary = ", ".join(bad) or "unknown"
            if compact and len(summary) > 60:
                summary = summary[:57] + "..."
            lines.append(f"收尾：存在未完成项（{summary}），详见报告")
    if _extract_post_merge_prompt(pm):
        lines.append("收尾提示：已配置，请对照报告核对")
    return lines
