"""L4 shared deterministic stage helpers extracted from factory.engine_stages."""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from factory import git_ops, machine, ui_store
from factory import review_budget as rb
from factory.cmd_runner import (
    CommandResult,
    clean_subprocess_env,
    load_safe_env_template,
    run_logged_command,
)
from factory.engine_concurrency import (
    hold_operation,
    record_auto_rebase,
    record_baseline_reverify,
    record_conflict_escalation,
    run_pre_verify_merge_wait,
)
from factory.execution_probe import ExecutionProbe, operation
from factory.models import IntakeSpec, RepoConfig, RunState
from factory.phase_locks import PhaseLockManager
from factory.repo_registry import ConfigError
from factory.runner.base import AgentRunner
from factory.scm.base import SCMAdapter, SCMError
from factory.states import ReverifyOrigin, State, VerifySubstep
from factory.store import RunStore

_SLUG_RE = re.compile(r"[^a-z0-9._/-]+")
_CRED_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@]+@")
_HTTP_CRED_URL_RE = re.compile(r"^https?://[^/\s@]+@", re.IGNORECASE)
_REMOTE_HELPER_PREFIX_RE = re.compile(r"([a-zA-Z0-9+._-]+)::\s*")
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_GATE_KEYS: tuple[str, ...] = ("wiki_index_check", "pr_docs_check")
_PR_SHA_SYNC_MAX_ATTEMPTS = 4
_PR_SHA_SYNC_RETRY_DELAY_SEC = 2.0


@dataclass
class StageContext:
    """Dependency bundle injected from FactoryEngine into L4 stage handlers."""

    store: RunStore
    repo_cfg: RepoConfig
    intake: IntakeSpec
    runner: AgentRunner
    scm: SCMAdapter
    sleep_fn: Callable[[float], None]
    clock_fn: Callable[[], float]
    sync_skills_script: Path | None
    dispatch_agent: Callable[..., tuple[Any, Path] | RunState]
    save_state: Callable[[RunState], None]
    phase_locks: PhaseLockManager | None = None
    probe: ExecutionProbe | None = None


def write_scope_input(store: RunStore, state: RunState, stem: str, repairing: bool, intake: IntakeSpec) -> str:
    candidate = None if repairing else state.ui_scope
    name = f"{stem}-input.json"
    ui_store.write_json(store.run_dir, f"prompts/{name}",
                        dict(acceptance_criteria=intake.acceptance_criteria,
                             ui_scope_baseline=state.ui_scope_baseline, ui_scope=candidate))
    return str((store.prompts_dir / name).absolute())


def dispatch_round(state: RunState, stage: State, substep: VerifySubstep | None, fallback: int) -> int:
    active, pending = state.active_agent, state.pending_dispatch
    if active and (active.state, active.substep) == (stage, substep) and 0 < active.round_num <= fallback:
        return active.round_num
    if pending and (pending.stage, pending.substep) == (stage, substep):
        return pending.round_num
    return fallback


def stage_attempt_num(state: RunState, stage: State) -> int:
    """Deterministic 1-based attempt count for `stage` (stable across crash recovery)."""
    fallback = sum(1 for entry in state.history if entry.get("from") == stage.value) + 1
    return dispatch_round(state, stage, None, fallback)


def wt_path(state: RunState) -> Path:
    if not state.worktree_path:
        raise RuntimeError(f"State {state.state.value} requires worktree_path")
    return Path(state.worktree_path)


def base_branch_for(state: RunState, cfg: RepoConfig) -> str:
    return state.base_branch or cfg.base_branch


def slugify_run_id(run_id: str) -> str:
    return _SLUG_RE.sub("-", run_id.strip().lower()).strip("-/") or "run"


def matches_glob(rel_path: str, pattern: str) -> bool:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm, pat = norm.lstrip("/"), pattern.replace("\\", "/").strip()
    if not pat:
        return False
    return (
        fnmatch.fnmatchcase(norm, pat)
        or ("**/" in pat and fnmatch.fnmatchcase(norm, pat.replace("**/", "")))
        or (pat.endswith("/**") and norm.startswith(pat[:-2]))
    )


def ui_required(wt: Path, base: str, intake: IntakeSpec, cfg: RepoConfig) -> bool:
    if intake.ui_touched:
        return True
    if cfg.ui_evidence is None or not cfg.ui_evidence.path_globs:
        return False
    changed = git_ops.changed_files_from_base(wt, base)
    return any(matches_glob(p, g) for p in changed for g in cfg.ui_evidence.path_globs)


def ui_capability_error(cfg: RepoConfig) -> str | None:
    ui = cfg.ui_evidence
    if ui is None or type(ui.protocol_version) is not int or ui.protocol_version != 1:
        return "请将 UI 采集命令迁移至定向协议，并声明 ui_evidence.protocol_version=1"
    argv = cfg.commands.get("ui_evidence")
    if not isinstance(argv, list) or not argv or not all(
        isinstance(arg, str) and arg.strip() and "\x00" not in arg for arg in argv
    ):
        return "请为定向协议 v1 配置有效的非空 commands.ui_evidence 参数列表"
    if ui.embed_in_pr_body and ui.upload_strategy != "gist_git":
        return "UI 嵌入仅支持 ui_evidence.upload_strategy=gist_git"
    return None


def ui_publishable(cfg: RepoConfig) -> bool:
    ui = cfg.ui_evidence
    return ui is not None and ui.embed_in_pr_body is True and ui_capability_error(cfg) is None


def scan_redlines_err(wt: Path, base: str, cfg: RepoConfig, state: RunState) -> str | None:
    hits = git_ops.scan_redlines(
        wt, base, ratchet_paths=cfg.ratchet_paths, forbidden_globs=cfg.forbidden_path_globs,
        allowed_ratchet_fingerprint=state.allowed_ratchet_fingerprint,
    )
    if not hits:
        return None
    return "Redline violation: " + "; ".join(f"{v.kind}({', '.join(v.paths)}; fp={v.fingerprint[:12]})" for v in hits)


def _observed_command(
    ctx: StageContext, state: RunState | None, action: str, *args: Any, **kwargs: Any,
) -> CommandResult:
    probe = getattr(ctx, "probe", None)
    if not probe or state is None:
        return run_logged_command(*args, **kwargs)
    merge_gate = state.state == State.MERGING and action == "gates"
    if merge_gate:
        action = "merge"
    try:
        return run_logged_command(*args, **kwargs, on_started=lambda pid: probe.record(state, action, pid=pid))
    finally:
        if merge_gate:
            # The surrounding merge inspection continues through base refresh and CI.
            probe.record(state, "merge")
        else:
            probe.clear()


def run_cmd(
    ctx: StageContext, wt: Path, key: str, log_name: str, *,
    state: RunState | None = None, guard_fds: tuple[int, ...] = (), env_overrides: dict[str, str] | None = None,
) -> tuple[bool, str, str | None]:
    cmd = ctx.repo_cfg.commands.get(key)
    if not cmd:
        return True, "", None
    try:
        tpl = ctx.repo_cfg.command_env_template_files
        env = load_safe_env_template(wt, tpl, ctx.repo_cfg.forbidden_path_globs) if tpl else {}
    except (ConfigError, FileNotFoundError) as exc:
        return False, f"Failed loading env template before {key}: {exc}", None
    env.update(env_overrides or {})
    action = "gates" if key in _GATE_KEYS else key
    res = _observed_command(
        ctx, state, action, list(cmd), wt, ctx.store.logs_dir / log_name, env_overrides=env,
        timeout_sec=ctx.repo_cfg.runner.stage_timeout_sec, guard_fds=guard_fds,
    )
    return (True, "", str(res.log_path)) if res.returncode == 0 else (
        False, f"{key} failed (rc={res.returncode}):\n{res.tail}", str(res.log_path)
    )


def run_gates_and_redlines(
    ctx: StageContext, wt: Path, base: str, state: RunState, tag: str
) -> tuple[bool, str, list[str], str | None]:
    logs: list[str] = []
    for key in _GATE_KEYS:
        ok, err, log_p = run_cmd(ctx, wt, key, f"{tag}-{key}.log", state=state)
        if log_p:
            logs.append(log_p)
        if not ok:
            return False, err, logs, None
    redline_err = scan_redlines_err(wt, base, ctx.repo_cfg, state)
    return (False, redline_err, logs, "REDLINE_VIOLATION") if redline_err else (True, "", logs, None)


def _redact_url_credentials(text: str) -> str:
    return _CRED_URL_RE.sub(r"\1***@", text)


def _has_embedded_http_credentials(url: str) -> bool:
    candidate = url.strip()
    # A shorthand like https::user::token@host is ambiguous: user:: looks
    # like another helper. Keep the HTTP context across all nested prefixes.
    http_helper = False
    offset = 0
    while match := _REMOTE_HELPER_PREFIX_RE.match(candidate, offset):
        http_helper |= match.group(1).lower() in {"http", "https"}
        offset = match.end()
    candidate = candidate[offset:]
    if http_helper and not _URL_SCHEME_RE.match(candidate):
        candidate = "https:" + candidate if candidate.startswith("//") else "https://" + candidate
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return bool(_HTTP_CRED_URL_RE.match(candidate))
    return parsed.scheme.lower() in {"http", "https"} and (
        parsed.username is not None or parsed.password is not None or "@" in parsed.netloc
    )


def _remote_branch_exists(wt: Path, branch: str) -> bool:
    """Return True if any `origin` push target publishes `refs/heads/<branch>`; raise GitError on failure."""
    env = clean_subprocess_env(overrides={"GIT_TERMINAL_PROMPT": "0"}, cwd=wt)
    remote = subprocess.run(
        ["git", "-C", str(wt), "remote", "get-url", "--push", "--all", "origin"],
        capture_output=True, text=True, env=env, check=False, timeout=30,
    )
    if remote.returncode != 0:
        return False
    targets = list(dict.fromkeys(ln.strip() for ln in remote.stdout.splitlines() if ln.strip()))
    if not targets:
        return False
    ref = f"refs/heads/{branch}"
    for idx, target in enumerate(targets, 1):
        if _has_embedded_http_credentials(target):
            raise git_ops.GitError(
                f"origin push target #{idx} embeds HTTP(S) credentials in URL; "
                "use a Git credential helper instead"
            )
        try:
            resolved = subprocess.run(
                ["git", "-C", str(wt), "ls-remote", "--get-url", target],
                capture_output=True, text=True, env=env, check=False, timeout=30,
            )
        except subprocess.TimeoutExpired as exc:
            raise git_ops.GitError(
                f"git ls-remote --get-url for origin push target #{idx} timed out after 30s"
            ) from exc
        if resolved.returncode != 0 or resolved.stdout.strip() != target:
            raise git_ops.GitError(
                f"origin push target #{idx} could not be resolved consistently by git ls-remote --get-url"
            )
        try:
            proc = subprocess.run(
                ["git", "-C", str(wt), "ls-remote", "--heads", target, ref],
                capture_output=True, text=True, env=env, check=False, timeout=60,
            )
        except subprocess.TimeoutExpired as exc:
            raise git_ops.GitError(
                f"git ls-remote --heads origin push target #{idx} {ref} timed out after 60s"
            ) from exc
        if proc.returncode != 0:
            detail = _redact_url_credentials((proc.stderr or proc.stdout).strip())
            raise git_ops.GitError(
                f"git ls-remote --heads origin push target #{idx} {ref} failed (rc={proc.returncode}): {detail}"
            )
        if any(len(parts := ln.split()) >= 2 and parts[-1] == ref for ln in proc.stdout.splitlines()):
            return True
    return False


def commit_and_verify(
    ctx: StageContext,
    wt: Path,
    base: str,
    state: RunState,
    log_name: str,
    *,
    rebase_before_verify: bool = False,
    rebase_log_name: str | None = None,
) -> tuple[bool, str, str, list[str], str | None]:
    markers = git_ops.check_conflict_markers(wt)
    if markers:
        return False, "", f"Unresolved conflict markers remain in: {', '.join(markers)}", [], None
    redline_err = scan_redlines_err(wt, base, ctx.repo_cfg, state)
    if redline_err:
        return False, "", redline_err, [], "REDLINE_VIOLATION"
    commit_msg = machine.validate_commit_message(state.commit_message, ctx.repo_cfg.name, ctx.intake.title)
    try:
        with operation(ctx.probe, state, "commit"):
            git_ops.commit_changes(wt, base, commit_msg)
    except git_ops.GitError as exc:
        return False, commit_msg, str(exc), [], None
    published = False
    rlog = rebase_log_name or f"pre-verify-rebase-{log_name}"
    branch = ""
    if rebase_before_verify:
        branch = (state.branch or "").strip()
        if not branch:
            rc_br, cur_br = git_stdout(wt, "rev-parse", "--abbrev-ref", "HEAD")
            branch = cur_br if rc_br == 0 and cur_br and cur_br != "HEAD" else ""
        if branch:
            try:
                published = _remote_branch_exists(wt, branch)
            except git_ops.GitError as exc:
                log_p = ctx.store.write_log(rlog, str(exc))
                return False, commit_msg, str(exc), [str(log_p)], "PRE_VERIFY_REBASE_FAILED"
        if not published:
            run_pre_verify_merge_wait(ctx, wt, base, state)
    guard = hold_operation(ctx, wt, state, "verify") if ctx.repo_cfg.commands.get("verify") else nullcontext(())
    with guard as fds:
        if rebase_before_verify:
            if published:
                ctx.store.write_log(
                    rlog, f"Skipped pre-verify rebase: remote branch origin/{branch} already exists\n"
                )
            else:
                head_before = git_ops.current_head_sha(wt)
                try:
                    rebased_ok, detail = git_ops.rebase_onto_base(wt, base)
                except git_ops.GitError as exc:
                    log_p = ctx.store.write_log(rlog, str(exc))
                    return False, commit_msg, str(exc), [str(log_p)], "PRE_VERIFY_REBASE_FAILED"
                if not rebased_ok:
                    record_conflict_escalation(state, key=f"pre_verify:{head_before}:{base}")
                    if state.budgets.dev_fix_rounds < rb.effective_budget_limit(state, ctx.repo_cfg, "dev_fix_rounds", "max_dev_fix_rounds"):
                        try:
                            target_sha, conflicted = git_ops.prepare_conflict_worktree(wt, base)
                        except git_ops.GitError as exc:
                            log_p = ctx.store.write_log(rlog, str(exc))
                            return False, commit_msg, str(exc), [str(log_p)], "PRE_VERIFY_REBASE_FAILED"
                        files_desc = ", ".join(conflicted) if conflicted else "conflicted files"
                        detail = f"{detail}\nPrepared worktree on target base {base} ({target_sha[:12]}); resolve conflict markers in {files_desc} without running git commit/rebase."
                    log_p = ctx.store.write_log(rlog, detail)
                    return False, commit_msg, detail, [str(log_p)], None
                head_after = git_ops.current_head_sha(wt)
                record_auto_rebase(state, old_sha=head_before, new_sha=head_after, kind="pre_verify")
                try:
                    changed = git_ops.changed_files_from_base(wt, base)
                except git_ops.GitError as exc:
                    log_p = ctx.store.write_log(rlog, str(exc))
                    return False, commit_msg, str(exc), [str(log_p)], "PRE_VERIFY_REBASE_FAILED"
                if not changed:
                    msg = f"Rebase onto {base!r} left no net changes relative to base branch"
                    log_p = ctx.store.write_log(rlog, msg)
                    return False, commit_msg, msg, [str(log_p)], "PRE_VERIFY_REBASE_NO_CHANGES"
        elif state.reverify_origin == ReverifyOrigin.MERGING_REBASE:
            try:
                included, target_ref = git_ops.is_base_ancestor(wt, base)
            except git_ops.GitError as exc:
                log_p = ctx.store.write_log(rlog, str(exc))
                return False, commit_msg, str(exc), [str(log_p)], "MERGE_REBASE_FAILED"
            if not included:
                msg = f"HEAD does not include target base {target_ref}; rebase onto {base} before reverifying"
                log_p = ctx.store.write_log(rlog, msg)
                return False, commit_msg, msg, [str(log_p)], "MERGE_REBASE_FAILED"
            if not git_ops.changed_files_from_base(wt, base):
                msg = f"Rebase onto {base!r} left no net changes relative to base branch"
                log_p = ctx.store.write_log(rlog, msg)
                return False, commit_msg, msg, [str(log_p)], "PRE_VERIFY_REBASE_NO_CHANGES"
            record_baseline_reverify(state, head_sha=git_ops.current_head_sha(wt))
        ok, err, log_p = run_cmd(ctx, wt, "verify", log_name, state=state, guard_fds=fds)
        return ok, commit_msg, err, ([log_p] if log_p else []), None


def render_pr_body(intake: IntakeSpec, state: RunState, section: str) -> str:
    criteria = "\n".join(f"- {item}" for item in intake.acceptance_criteria) or "- 见冻结设计文档"
    lines = [
        "## Summary", intake.summary or intake.title, "",
        "## Acceptance Criteria", criteria, "",
        "## Factory Metadata",
        f"- Run ID: `{intake.run_id}`", f"- Risk Tier: `{intake.risk_tier}`", f"- Branch: `{state.branch or ''}`",
    ]
    if section:
        lines.extend(["", section])
    return "\n".join(lines).rstrip() + "\n"


def git_stdout(wt: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True, check=False)
    return proc.returncode, proc.stdout.strip()


def run_csr_resolve_comments(
    ctx: StageContext, wt: Path, payload: dict[str, Any], tag: str, *, state: RunState | None = None
) -> tuple[bool, str, str | None]:
    comments = payload.get("comments") or payload.get("comments_path")
    decisions = payload.get("decisions") or payload.get("decisions_path") or payload.get("triage_path")
    resolutions = payload.get("resolutions") or payload.get("resolutions_path")
    if not (isinstance(comments, str) and isinstance(decisions, str) and isinstance(resolutions, str)):
        return False, f"Invalid csr_post_push_resolve payload keys: {sorted(payload)}", None
    cmd = [
        sys.executable, "-m", "core.cli", "resolve-comments", "--comments", comments,
        "--decisions", decisions, "--resolutions", resolutions, "--repo-root", str(wt),
    ]
    for flag, key in (("--provider", "provider"), ("--out", "out")):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            cmd.extend([flag, val.strip()])
    csr_home = str(Path(ctx.repo_cfg.csr_home).expanduser().resolve())
    prev_py = os.environ.get("PYTHONPATH", "")
    py_path = f"{csr_home}{os.pathsep}{prev_py}" if prev_py else csr_home
    res = _observed_command(
        ctx, state, "comments", cmd, wt, ctx.store.logs_dir / f"{tag}-csr-resolve-comments.log",
        env_overrides={"PYTHONPATH": py_path}, timeout_sec=ctx.repo_cfg.runner.stage_timeout_sec,
    )
    return (True, "", str(res.log_path)) if res.returncode == 0 else (
        False, f"CSR resolve-comments failed (rc={res.returncode}):\n{res.tail}", str(res.log_path)
    )


def check_pr_before_review(
    scm: SCMAdapter,
    wt: Path,
    state: RunState,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_attempts: int = _PR_SHA_SYNC_MAX_ATTEMPTS,
    retry_delay_sec: float = _PR_SHA_SYNC_RETRY_DELAY_SEC,
) -> RunState | None:
    """Read-only PR state/SHA/conflict guard before launching a fresh CSR review agent."""
    if state.pr_number is None:
        return None
    expected_sha = (state.head_sha or "").strip()
    attempts = max(1, max_attempts)
    pr = None
    for attempt in range(attempts):
        try:
            pr = scm.get_pr_status(wt, state.pr_number)
        except SCMError as exc:
            return machine.escalate(state, exc.code, str(exc), [])
        pr_state = pr.state.strip().upper()
        if pr_state != "OPEN":
            return machine.escalate(
                state,
                "REVIEW_GATE_PR_NOT_OPEN",
                f"PR #{pr.number} state is {pr.state!r}",
                [],
            )
        if not expected_sha or pr.head_sha.strip() == expected_sha:
            break
        if attempt + 1 < attempts:
            sleep_fn(retry_delay_sec)
    else:
        assert pr is not None
        return machine.escalate(
            state,
            "REVIEW_GATE_SHA_MISMATCH",
            f"PR #{pr.number} head_sha {pr.head_sha!r} != expected state.head_sha {expected_sha!r} "
            f"after {attempts} attempts",
            [],
        )
    assert pr is not None
    mergeable = pr.mergeable.strip().upper()
    merge_st = pr.merge_state_status.strip().upper()
    if mergeable == "CONFLICTING" or merge_st == "DIRTY":
        return machine.escalate(
            state,
            "MERGE_CONFLICT",
            f"PR #{pr.number} has merge conflicts before REVIEWING "
            f"(mergeable={pr.mergeable!r}, merge_state_status={pr.merge_state_status!r})",
            [],
            suggested_actions=[
                f"Resolve conflicts against {state.base_branch} in worktree {wt}."
            ],
        )
    return None
