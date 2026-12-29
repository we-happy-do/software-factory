"""L4 deterministic stage handlers: workspace, verify(4 substeps), PR, reverify, CI, merge."""

from __future__ import annotations

import contextlib
import fnmatch
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from factory import git_ops, machine
from factory.cmd_runner import load_safe_env_template, run_logged_command
from factory.models import CIStatus, IntakeSpec, RepoConfig, RunState, StageResult, UploadedAsset
from factory.repo_registry import ConfigError
from factory.runner.base import AgentRunner
from factory.scm.base import SCMAdapter, SCMError
from factory.states import ReverifyOrigin, State, VerifySubstep
from factory.store import RunStore

_SLUG_RE = re.compile(r"[^a-z0-9._/-]+")
_GATE_KEYS: tuple[str, ...] = ("wiki_index_check", "pr_docs_check")
_PASS_STATUSES: frozenset[str] = frozenset({"passed", "completed", "ok"})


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


def stage_attempt_num(state: RunState, stage: State) -> int:
    """Deterministic 1-based attempt count for `stage` (stable across crash recovery)."""
    return sum(1 for entry in state.history if entry.get("from") == stage.value) + 1


def _wt(state: RunState) -> Path:
    if not state.worktree_path:
        raise RuntimeError(f"State {state.state.value} requires worktree_path")
    return Path(state.worktree_path)


def _base(state: RunState, cfg: RepoConfig) -> str:
    return state.base_branch or cfg.base_branch


def _slug(run_id: str) -> str:
    return _SLUG_RE.sub("-", run_id.strip().lower()).strip("-/") or "run"


def _matches_glob(rel_path: str, pattern: str) -> bool:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm, pat = norm.lstrip("/"), pattern.replace("\\", "/").strip()
    if not pat:
        return False
    return fnmatch.fnmatchcase(norm, pat) or ("**/" in pat and fnmatch.fnmatchcase(norm, pat.replace("**/", ""))) or (pat.endswith("/**") and norm.startswith(pat[:-2]))


def _ui_required(wt: Path, base: str, intake: IntakeSpec, cfg: RepoConfig) -> bool:
    if cfg.ui_evidence is None or not cfg.commands.get("ui_evidence"):
        return False
    if intake.ui_touched:
        return True
    if not cfg.ui_evidence.path_globs:
        return False
    changed = git_ops.changed_files_from_base(wt, base)
    return any(_matches_glob(p, g) for p in changed for g in cfg.ui_evidence.path_globs)


def _collect_pngs(wt: Path, cfg: RepoConfig) -> list[Path]:
    if cfg.ui_evidence is None:
        return []
    out_dir = wt / cfg.ui_evidence.output_dir
    return sorted(p for p in out_dir.rglob("*.png") if p.is_file()) if out_dir.is_dir() else []


def _scan_redlines_err(wt: Path, base: str, cfg: RepoConfig, state: RunState) -> str | None:
    hits = git_ops.scan_redlines(
        wt, base, ratchet_paths=cfg.ratchet_paths, forbidden_globs=cfg.forbidden_path_globs,
        allowed_ratchet_fingerprint=state.allowed_ratchet_fingerprint,
    )
    if not hits:
        return None
    return "Redline violation: " + "; ".join(f"{v.kind}({', '.join(v.paths)}; fp={v.fingerprint[:12]})" for v in hits)


def _run_cmd(ctx: StageContext, wt: Path, key: str, log_name: str) -> tuple[bool, str, str | None]:
    cmd = ctx.repo_cfg.commands.get(key)
    if not cmd:
        return True, "", None
    try:
        tpl = ctx.repo_cfg.command_env_template_files
        env = load_safe_env_template(wt, tpl, ctx.repo_cfg.forbidden_path_globs) if tpl else {}
    except (ConfigError, FileNotFoundError) as exc:
        return False, f"Failed loading env template before {key}: {exc}", None
    res = run_logged_command(
        list(cmd), wt, ctx.store.logs_dir / log_name, env_overrides=env, timeout_sec=ctx.repo_cfg.runner.stage_timeout_sec
    )
    return (True, "", str(res.log_path)) if res.returncode == 0 else (
        False, f"{key} failed (rc={res.returncode}):\n{res.tail}", str(res.log_path)
    )


def _run_gates_and_redlines(
    ctx: StageContext, wt: Path, base: str, state: RunState, tag: str
) -> tuple[bool, str, list[str], str | None]:
    logs: list[str] = []
    for key in _GATE_KEYS:
        ok, err, log_p = _run_cmd(ctx, wt, key, f"{tag}-{key}.log")
        if log_p:
            logs.append(log_p)
        if not ok:
            return False, err, logs, None
    redline_err = _scan_redlines_err(wt, base, ctx.repo_cfg, state)
    return (False, redline_err, logs, "REDLINE_VIOLATION") if redline_err else (True, "", logs, None)


def _commit_and_verify(
    ctx: StageContext, wt: Path, base: str, state: RunState, log_name: str
) -> tuple[bool, str, str, list[str], str | None]:
    redline_err = _scan_redlines_err(wt, base, ctx.repo_cfg, state)
    if redline_err:
        return False, "", redline_err, [], "REDLINE_VIOLATION"
    commit_msg = machine.validate_commit_message(state.commit_message, ctx.repo_cfg.name, ctx.intake.title)
    try:
        git_ops.commit_changes(wt, base, commit_msg)
    except git_ops.GitError as exc:
        return False, commit_msg, str(exc), [], None
    ok, err, log_p = _run_cmd(ctx, wt, "verify", log_name)
    return ok, commit_msg, err, ([log_p] if log_p else []), None


def _render_pr_body(intake: IntakeSpec, state: RunState, assets: list[UploadedAsset]) -> str:
    criteria = "\n".join(f"- {item}" for item in intake.acceptance_criteria) or "- 见冻结设计文档"
    lines = [
        "## Summary", intake.summary or intake.title, "",
        "## Acceptance Criteria", criteria, "",
        "## Factory Metadata",
        f"- Run ID: `{intake.run_id}`", f"- Risk Tier: `{intake.risk_tier}`", f"- Branch: `{state.branch or ''}`",
    ]
    if assets:
        lines.extend(["", "## UI 视觉验证证据", ""])
        for asset in assets:
            lines.extend([f"### `{asset.filename}`", f'<img src="{asset.raw_url}" alt="{asset.filename}" />', ""])
    return "\n".join(lines).rstrip() + "\n"


def _upload_ui_assets(
    ctx: StageContext, state: RunState, pngs: list[Path]
) -> tuple[str, list[UploadedAsset]] | tuple[str, str]:
    desc = f"{ctx.repo_cfg.name} UI evidence ({ctx.intake.run_id})"
    try:
        gid, assets = ctx.scm.upload_evidence(pngs, gist_id=state.ui_evidence_gist_id, description=desc)
    except SCMError as exc:
        partial_gid = getattr(exc, "gist_id", None)
        if isinstance(partial_gid, str) and partial_gid.strip():
            state.ui_evidence_gist_id = partial_gid.strip()
            ctx.save_state(state)
        return exc.code, str(exc)
    state.ui_evidence_gist_id = gid
    ctx.save_state(state)
    return gid, assets


def _git_stdout(wt: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True, check=False)
    return proc.returncode, proc.stdout.strip()


def _run_csr_resolve_comments(
    ctx: StageContext, wt: Path, payload: dict[str, Any], tag: str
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
    res = run_logged_command(
        cmd, wt, ctx.store.logs_dir / f"{tag}-csr-resolve-comments.log",
        env_overrides={"PYTHONPATH": py_path}, timeout_sec=120,
    )
    return (True, "", str(res.log_path)) if res.returncode == 0 else (
        False, f"CSR resolve-comments failed (rc={res.returncode}):\n{res.tail}", str(res.log_path)
    )


def handle_workspace_ready(ctx: StageContext, state: RunState) -> RunState:
    if not ctx.intake.design.frozen:
        return machine.escalate(state, "DESIGN_NOT_FROZEN", "Cannot prepare workspace before design is frozen", [])
    existing = Path(state.worktree_path) if state.worktree_path and not state.created_worktree_by_factory else None
    base = _base(state, ctx.repo_cfg)
    try:
        ws = git_ops.prepare_worktree(
            Path(ctx.repo_cfg.root), ctx.intake.run_id, state.branch or _slug(ctx.intake.run_id), base,
            existing_worktree=existing, sync_skills_script=ctx.sync_skills_script,
            workspace_setup=ctx.repo_cfg.workspace_setup, log_dir=ctx.store.logs_dir,
        )
    except git_ops.GitError as exc:
        return machine.escalate(state, "WORKSPACE_SETUP_FAILED", str(exc), [str(ctx.store.logs_dir)])
    return machine.on_workspace_ready(
        state, worktree_path=str(ws.worktree_path), branch=ws.branch,
        created_worktree_by_factory=ws.created_by_factory, base_branch=base,
        initial_tree_fp=git_ops.working_tree_fingerprint(ws.worktree_path), intake=ctx.intake,
    )


def handle_verifying(ctx: StageContext, state: RunState) -> RunState:
    wt, base = _wt(state), _base(state, ctx.repo_cfg)
    substep = state.verify_substep or VerifySubstep.AUDIT_AND_WIKI
    rnum = sum(1 for e in state.history if e.get("from") == State.VERIFYING.value and e.get("to") != State.VERIFYING.value) + 1

    def _run_verify_agent(default_err: str, extra_paths: list[str], **dispatch_kw: Any) -> RunState:
        res = ctx.dispatch_agent(
            state, State.VERIFYING, substep, rnum,
            validator=lambda raw, _: StageResult.from_dict(raw), **dispatch_kw,
        )
        if isinstance(res, RunState):
            return res
        parsed, res_path = res
        norm = parsed.status.strip().lower()
        if norm == "needs_human":
            return machine.on_verifying_step_done(
                state, substep=substep, passed=False, repo_cfg=ctx.repo_cfg,
                needs_human_reason=parsed.needs_human_reason or parsed.summary or f"VERIFYING({substep.value}) requested human decision",
                evidence_paths=[str(res_path), *extra_paths],
            )
        passed = norm in _PASS_STATUSES
        fail_msg = None if passed else ("; ".join(parsed.defects) or parsed.summary or default_err)
        return machine.on_verifying_step_done(
            state, substep=substep, passed=passed, repo_cfg=ctx.repo_cfg, failure_summary=fail_msg,
            commit_message=parsed.commit_message if substep == VerifySubstep.AUDIT_AND_WIKI else None,
            fallback_title=ctx.intake.title, tree_fp=git_ops.working_tree_fingerprint(wt),
            evidence_paths=[str(res_path), *extra_paths],
        )

    if substep == VerifySubstep.AUDIT_AND_WIKI:
        return _run_verify_agent("audit-and-wiki failed", [], human_decision=state.pending_human_decision)

    if substep == VerifySubstep.COMMIT_AND_VERIFY:
        ok, commit_msg, err, logs, esc_code = _commit_and_verify(ctx, wt, base, state, f"verify-r{rnum}.log")
        return machine.on_verifying_step_done(
            state, substep=substep, passed=ok, repo_cfg=ctx.repo_cfg,
            failure_summary=None if ok else err, commit_message=commit_msg if ok else None,
            fallback_title=ctx.intake.title, head_sha=git_ops.current_head_sha(wt) if ok else None,
            tree_sha=git_ops.current_head_tree(wt) if ok else None, tree_fp=git_ops.working_tree_fingerprint(wt),
            ui_evidence_required=_ui_required(wt, base, ctx.intake, ctx.repo_cfg) if ok else False,
            evidence_paths=logs, escalation_code=esc_code,
        )

    if substep == VerifySubstep.CAPTURE_AND_CHECK_UI:
        ok, err, log_p = _run_cmd(ctx, wt, "ui_evidence", f"ui-evidence-r{rnum}.log")
        pngs = _collect_pngs(wt, ctx.repo_cfg) if ok else []
        if not ok or not pngs:
            return machine.on_verifying_step_done(
                state, substep=substep, passed=False, repo_cfg=ctx.repo_cfg,
                failure_summary=err if not ok else "ui_evidence produced zero PNG screenshots",
                tree_fp=git_ops.working_tree_fingerprint(wt), evidence_paths=[log_p] if log_p else [],
            )
        shot_note = "待检查截图路径：\n" + "\n".join(f"- {p}" for p in pngs)
        return _run_verify_agent("Visual UI check failed", [str(p) for p in pngs], human_decision=state.pending_human_decision, extra_prompt_note=shot_note)

    ok, err, logs, esc_code = _run_gates_and_redlines(ctx, wt, base, state, f"verify-r{rnum}")
    return machine.on_verifying_step_done(
        state, substep=substep, passed=ok, repo_cfg=ctx.repo_cfg, failure_summary=err or None,
        tree_fp=git_ops.working_tree_fingerprint(wt), evidence_paths=logs, escalation_code=esc_code,
    )


def handle_pr_opening(ctx: StageContext, state: RunState) -> RunState:
    wt, base, branch = _wt(state), _base(state, ctx.repo_cfg), state.branch or _slug(ctx.intake.run_id)
    assets: list[UploadedAsset] = []
    if _ui_required(wt, base, ctx.intake, ctx.repo_cfg) and ctx.repo_cfg.ui_evidence and ctx.repo_cfg.ui_evidence.embed_in_pr_body:
        pngs = _collect_pngs(wt, ctx.repo_cfg)
        if pngs:
            up = _upload_ui_assets(ctx, state, pngs)
            if isinstance(up[1], str):
                return machine.escalate(state, up[0], up[1], [str(p) for p in pngs])
            assets = up[1]
    try:
        git_ops.push_branch(wt, branch, force_with_lease=False)
    except git_ops.GitError as exc:
        return machine.escalate(state, "GIT_PUSH_FAILED", str(exc), [])
    title = state.commit_message or machine.validate_commit_message(None, ctx.repo_cfg.name, ctx.intake.title)
    try:
        pr = ctx.scm.create_or_update_pr(wt, base, branch, title, _render_pr_body(ctx.intake, state, assets))
    except SCMError as exc:
        return machine.escalate(state, exc.code, str(exc), [])
    return machine.on_pr_opened(
        state, pr_number=pr.number, pr_url=pr.url, head_sha=git_ops.current_head_sha(wt),
        ui_evidence_gist_id=state.ui_evidence_gist_id,
    )


def handle_reverifying(ctx: StageContext, state: RunState) -> RunState:
    wt, base, branch = _wt(state), _base(state, ctx.repo_cfg), state.branch or _slug(ctx.intake.run_id)
    tag = f"reverify-r{stage_attempt_num(state, State.REVERIFYING)}"

    def _fail(msg: str, paths: list[str] | None = None, code: str | None = None) -> RunState:
        return machine.on_reverify_done(
            state, passed=False, repo_cfg=ctx.repo_cfg, failure_summary=msg,
            tree_fp=git_ops.working_tree_fingerprint(wt), evidence_paths=paths, escalation_code=code,
        )

    ok, commit_msg, err, logs, esc_code = _commit_and_verify(ctx, wt, base, state, f"{tag}-verify.log")
    if not ok:
        return _fail(err, logs, esc_code)

    ui_req, pngs = _ui_required(wt, base, ctx.intake, ctx.repo_cfg), []
    if ui_req:
        ui_ok, ui_err, ui_log = _run_cmd(ctx, wt, "ui_evidence", f"{tag}-ui-evidence.log")
        pngs = _collect_pngs(wt, ctx.repo_cfg) if ui_ok else []
        if not ui_ok or not pngs:
            return _fail(ui_err if not ui_ok else "ui_evidence produced zero PNG screenshots", [ui_log] if ui_log else [])

    gates_ok, gates_err, gate_logs, gates_code = _run_gates_and_redlines(ctx, wt, base, state, tag)
    if not gates_ok:
        return _fail(gates_err, gate_logs, gates_code)

    assets: list[UploadedAsset] = []
    if ui_req and pngs and ctx.repo_cfg.ui_evidence and ctx.repo_cfg.ui_evidence.embed_in_pr_body:
        up = _upload_ui_assets(ctx, state, pngs)
        if isinstance(up[1], str):
            return _fail(up[1], [str(p) for p in pngs], up[0])
        assets = up[1]

    try:
        git_ops.push_branch(wt, branch, force_with_lease=(state.reverify_origin == ReverifyOrigin.MERGING_REBASE))
    except git_ops.GitError as exc:
        return _fail(str(exc), code="GIT_PUSH_FAILED")

    if assets:
        try:
            ctx.scm.create_or_update_pr(wt, base, branch, commit_msg, _render_pr_body(ctx.intake, state, assets))
        except SCMError as exc:
            return _fail(str(exc), code=exc.code)

    if state.csr_post_push_resolve and state.reverify_origin == ReverifyOrigin.RESOLVING:
        rc_ok, rc_err, rc_log = _run_csr_resolve_comments(ctx, wt, state.csr_post_push_resolve, tag)
        if not rc_ok:
            return _fail(rc_err, [rc_log] if rc_log else [], "CSR_RESOLVE_COMMENTS_FAILED")

    return machine.on_reverify_done(
        state, passed=True, repo_cfg=ctx.repo_cfg, head_sha=git_ops.current_head_sha(wt),
        tree_sha=git_ops.current_head_tree(wt), tree_fp=git_ops.working_tree_fingerprint(wt), evidence_paths=gate_logs,
    )


def handle_ci_waiting(ctx: StageContext, state: RunState) -> RunState:
    wt = _wt(state)
    if state.pr_number is None or not state.head_sha:
        return machine.escalate(state, "CI_STATE_INVALID", "CI_WAITING missing pr_number or head_sha", [])
    deadline, attempt = ctx.clock_fn() + ctx.repo_cfg.budgets.ci_timeout_sec, stage_attempt_num(state, State.CI_WAITING)

    while True:
        try:
            ci = ctx.scm.get_ci_status(wt, state.pr_number, state.head_sha)
        except SCMError as exc:
            return machine.escalate(state, exc.code, str(exc), [])
        ci_state = ci.state.strip().upper()
        if ci_state != "PENDING":
            evidence: list[str] = []
            if ci_state in {"FAILURE", "ERROR"} and ci.failed_checks:
                lines = [ci.summary]
                for item in ci.failed_checks:
                    lines.append(f"--- {item.get('name', 'check')} ({item.get('status', '')}) ---")
                    if item.get("log_tail"):
                        lines.append(str(item["log_tail"]))
                detail = "\n".join(lines)
                evidence.append(str(ctx.store.write_log(f"ci-failure-r{attempt}.log", detail)))
                ci = replace(ci, summary=detail)
            return machine.on_ci_result(
                state, ci_status=ci, repo_cfg=ctx.repo_cfg,
                tree_fp=git_ops.working_tree_fingerprint(wt), evidence_paths=evidence,
            )
        if ctx.clock_fn() >= deadline:
            return machine.on_ci_result(
                state, repo_cfg=ctx.repo_cfg,
                ci_status=CIStatus(head_sha=state.head_sha, state="TIMED_OUT", summary=f"CI timed out after {ctx.repo_cfg.budgets.ci_timeout_sec}s: {ci.summary}"),
            )
        ctx.sleep_fn(ctx.repo_cfg.budgets.ci_poll_interval_sec)


def handle_merging(ctx: StageContext, state: RunState) -> RunState:
    wt, base = _wt(state), _base(state, ctx.repo_cfg)
    if state.pr_number is None:
        return machine.escalate(state, "MERGE_GATE_MISSING_PR", "MERGING missing pr_number", [])
    try:
        pr = ctx.scm.get_pr_status(wt, state.pr_number)
    except SCMError as exc:
        return machine.escalate(state, exc.code, str(exc), [])

    # Gate 1: clean worktree & HEAD == PR head_sha
    rc_st, porcelain = _git_stdout(wt, "status", "--porcelain")
    if rc_st != 0 or porcelain:
        return machine.escalate(state, "MERGE_GATE_DIRTY_WORKTREE", "Worktree is not clean before merge", [])
    local_head, local_tree = git_ops.current_head_sha(wt), git_ops.current_head_tree(wt)
    if local_head != pr.head_sha or (state.head_sha and local_head != state.head_sha):
        return machine.escalate(state, "MERGE_GATE_SHA_MISMATCH", f"HEAD mismatch: local={local_head}, pr={pr.head_sha}", [])

    # Gate 2: latest CSR review matches current head_sha & merge_allowed
    if not state.last_review_merge_allowed or state.last_review_head_sha != local_head:
        return machine.escalate(state, "MERGE_GATE_REVIEW_STALE", f"CSR review not approved for {local_head}", [])

    # Gate 3: local verify SHA/tree match & verify-pass-tree stamp valid when present
    if state.last_verified_head_sha != local_head or state.last_verified_tree_sha != local_tree:
        return machine.escalate(state, "MERGE_GATE_VERIFY_STALE", f"Verified refs mismatch for {local_head}", [])
    rc_sp, raw_sp = _git_stdout(wt, "rev-parse", "--git-path", "verify-pass-tree")
    stamp = (Path(raw_sp) if Path(raw_sp).is_absolute() else (wt / raw_sp).resolve()) if rc_sp == 0 and raw_sp else None
    if stamp is not None and stamp.is_file():
        stamp_ok, stamp_msg = git_ops.check_verify_stamp(wt)
        if not stamp_ok:
            return machine.escalate(state, "MERGE_GATE_STAMP_INVALID", stamp_msg, [str(stamp)])

    # Gates 4 & 5: gate scripts & redlines
    tag = f"merge-gate-r{stage_attempt_num(state, State.MERGING)}"
    ok, err, logs, esc_code = _run_gates_and_redlines(ctx, wt, base, state, tag)
    if not ok:
        return machine.escalate(state, esc_code or "MERGE_GATE_CHECKS_FAILED", err, logs)

    # Gate 6: OPEN, non-draft, matching base_branch, non-conflicting, BEHIND auto-rebase, CI SUCCESS
    pr_state, mergeable, merge_st = pr.state.strip().upper(), pr.mergeable.strip().upper(), pr.merge_state_status.strip().upper()
    if pr_state != "OPEN":
        return machine.escalate(state, "MERGE_GATE_PR_NOT_OPEN", f"PR #{pr.number} state is {pr.state!r}", [])
    if pr.is_draft:
        return machine.escalate(state, "MERGE_GATE_PR_DRAFT", f"PR #{pr.number} is still a draft", [])
    expected_base = base.strip().removeprefix("origin/")
    if pr.base_branch.strip().removeprefix("origin/") != expected_base:
        return machine.escalate(state, "MERGE_GATE_BASE_MISMATCH", f"PR #{pr.number} base branch {pr.base_branch!r} != verified base {expected_base!r}", [])
    if mergeable == "CONFLICTING" or merge_st == "DIRTY":
        return machine.escalate(state, "MERGE_CONFLICT", f"PR #{pr.number} has merge conflicts", [])
    if merge_st == "BEHIND":
        max_rebases = ctx.repo_cfg.budgets.max_rebase_rounds + state.extra_budgets.rebase_rounds
        if state.budgets.rebase_rounds >= max_rebases:
            return machine.on_merge_behind_rebased(state, repo_cfg=ctx.repo_cfg, conflict=False)
        try:
            rebased_ok, detail = git_ops.rebase_onto_base(wt, base)
        except git_ops.GitError as exc:
            rebased_ok, detail = False, str(exc)
        if not rebased_ok:
            log_p = ctx.store.write_log(f"{tag}-rebase-conflict.log", detail)
            return machine.on_merge_behind_rebased(state, repo_cfg=ctx.repo_cfg, conflict=True, evidence_paths=[str(log_p)])
        return machine.on_merge_behind_rebased(
            state, repo_cfg=ctx.repo_cfg, head_sha=git_ops.current_head_sha(wt),
            tree_fp=git_ops.working_tree_fingerprint(wt), conflict=False,
        )

    try:
        ci = ctx.scm.get_ci_status(wt, state.pr_number, local_head)
    except SCMError as exc:
        return machine.escalate(state, exc.code, str(exc), [])
    if ci.state.strip().upper() != "SUCCESS":
        return machine.escalate(state, "MERGE_GATE_CI_NOT_GREEN", f"CI state is {ci.state!r}: {ci.summary}", [])

    try:
        merge_sha = ctx.scm.merge_pr(
            wt, state.pr_number, ctx.intake.overrides.merge_method or ctx.repo_cfg.merge_method,
            ctx.repo_cfg.delete_branch_on_merge, expected_head_sha=local_head,
        )
    except SCMError as exc:
        return machine.escalate(state, exc.code, str(exc), [])

    merged = machine.on_merged(state, merge_commit_sha=merge_sha)
    ctx.save_state(merged)
    try:
        git_ops.cleanup_worktree(Path(ctx.repo_cfg.root), wt, created_by_factory=state.created_worktree_by_factory)
    except (git_ops.GitError, OSError) as exc:
        with contextlib.suppress(OSError):
            ctx.store.write_log("cleanup-after-merge.log", f"Best-effort worktree cleanup failed: {exc}\n")
    if ctx.repo_cfg.delete_branch_on_merge and state.branch:
        with contextlib.suppress(git_ops.GitError, OSError):
            git_ops.delete_merged_branch(Path(ctx.repo_cfg.root), state.branch)
    return merged
