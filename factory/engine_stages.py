"""L4 deterministic stage handlers: workspace, verify(4 substeps), PR, reverify, CI, merge."""

from __future__ import annotations

import contextlib
from dataclasses import replace
from pathlib import Path
from typing import Any

from factory import git_ops, machine
from factory.engine_concurrency import (
    hold_merge_lock,
    hold_operation,
    record_auto_rebase,
    record_conflict_escalation,
)
from factory.engine_helpers import (
    StageContext,
    base_branch_for,
    commit_and_verify,
    git_stdout,
    render_pr_body,
    run_csr_resolve_comments,
    slugify_run_id,
    stage_attempt_num,
    wt_path,
)
from factory.engine_helpers import (
    matches_glob as _matches_glob,
)
from factory.engine_helpers import (
    run_gates_and_redlines as _run_gates_and_redlines,
)
from factory.engine_ui_flow import begin_cycle, check_cycle_identity, check_ui
from factory.models import CIStatus, PRSnapshot, RunState, StageResult
from factory.repo_identity import fetch_and_check_base_included
from factory.scm.base import SCMError
from factory.states import ReverifyOrigin, State, VerifySubstep
from factory.ui_contract import require_scope
from factory.ui_delivery import needs_ui_update, prepare_ui_section, replace_ui_section

_PASS_STATUSES: frozenset[str] = frozenset({"passed", "completed", "ok"})

__all__ = [
    "StageContext",
    "_matches_glob",
    "_run_gates_and_redlines",
    "handle_ci_waiting",
    "handle_merging",
    "handle_pr_opening",
    "handle_reverifying",
    "handle_verifying",
    "handle_workspace_ready",
    "stage_attempt_num",
]


def handle_workspace_ready(ctx: StageContext, state: RunState) -> RunState:
    if not ctx.intake.design.frozen:
        return machine.escalate(state, "DESIGN_NOT_FROZEN", "Cannot prepare workspace before design is frozen", [])
    existing = Path(state.worktree_path) if state.worktree_path and not state.created_worktree_by_factory else None
    base = base_branch_for(state, ctx.repo_cfg)

    def record_ownership(workspace: git_ops.WorkspaceResult) -> None:
        # Setup can block or be interrupted. Keep the stage retryable until it succeeds.
        state.worktree_path = str(workspace.worktree_path)
        state.branch = workspace.branch
        state.created_worktree_by_factory = workspace.created_by_factory
        ctx.save_state(state)

    try:
        ws = git_ops.prepare_worktree(
            Path(ctx.repo_cfg.root), ctx.intake.run_id, state.branch or slugify_run_id(ctx.intake.run_id), base,
            existing_worktree=existing, sync_skills_script=ctx.sync_skills_script,
            workspace_setup=ctx.repo_cfg.workspace_setup, log_dir=ctx.store.logs_dir,
            on_worktree=record_ownership,
            setup_guard=lambda wt: hold_operation(ctx, wt, state, "workspace_setup"),
        )
    except git_ops.GitError as exc:
        return machine.escalate(state, "WORKSPACE_SETUP_FAILED", str(exc), [str(ctx.store.logs_dir)])
    return machine.on_workspace_ready(
        state, worktree_path=str(ws.worktree_path), branch=ws.branch,
        created_worktree_by_factory=ws.created_by_factory, base_branch=base,
        initial_tree_fp=git_ops.working_tree_fingerprint(ws.worktree_path), intake=ctx.intake,
    )


def handle_verifying(ctx: StageContext, state: RunState) -> RunState:
    wt, base = wt_path(state), base_branch_for(state, ctx.repo_cfg)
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
        audited = state
        if passed and substep == VerifySubstep.AUDIT_AND_WIKI:
            baseline = state.ui_scope_baseline
            # A missing or rejected candidate must never replace the last valid baseline.
            with contextlib.suppress(ValueError):
                baseline = require_scope(state.ui_scope, ctx.intake.acceptance_criteria, baseline)
            audited = replace(state, ui_scope=parsed.ui_scope, ui_scope_baseline=baseline)
        fail_msg = None if passed else ("; ".join(parsed.defects) or parsed.summary or default_err)
        return machine.on_verifying_step_done(
            audited, substep=substep, passed=passed, repo_cfg=ctx.repo_cfg, failure_summary=fail_msg,
            commit_message=parsed.commit_message if substep == VerifySubstep.AUDIT_AND_WIKI else None,
            fallback_title=ctx.intake.title, tree_fp=git_ops.working_tree_fingerprint(wt),
            evidence_paths=[str(res_path), *extra_paths],
        )

    if substep == VerifySubstep.AUDIT_AND_WIKI:
        return _run_verify_agent("audit-and-wiki failed", [], human_decision=state.pending_human_decision)

    if substep == VerifySubstep.COMMIT_AND_VERIFY:
        ok, commit_msg, err, logs, esc_code = commit_and_verify(
            ctx,
            wt,
            base,
            state,
            f"verify-r{rnum}.log",
            rebase_before_verify=True,
            rebase_log_name=f"pre-verify-rebase-r{rnum}.log",
        )
        return machine.on_verifying_step_done(
            state, substep=substep, passed=ok, repo_cfg=ctx.repo_cfg,
            failure_summary=None if ok else err, commit_message=commit_msg if ok else None,
            fallback_title=ctx.intake.title, head_sha=git_ops.current_head_sha(wt) if ok else None,
            tree_sha=git_ops.current_head_tree(wt) if ok else None, tree_fp=git_ops.working_tree_fingerprint(wt),
            ui_evidence_required=begin_cycle(ctx, state, commit_msg) if ok else False,
            evidence_paths=logs, escalation_code=esc_code,
        )

    if substep == VerifySubstep.CAPTURE_AND_CHECK_UI:
        approved = check_ui(ctx, state)
        if isinstance(approved, RunState):
            return approved
        return machine.on_verifying_step_done(
            state, substep=substep, passed=True, repo_cfg=ctx.repo_cfg,
            tree_fp=git_ops.working_tree_fingerprint(wt), evidence_paths=[approved["review_ref"]],
        )

    ok, err, logs, esc_code = _run_gates_and_redlines(ctx, wt, base, state, f"verify-r{rnum}")
    return machine.on_verifying_step_done(
        state, substep=substep, passed=ok, repo_cfg=ctx.repo_cfg, failure_summary=err or None,
        tree_fp=git_ops.working_tree_fingerprint(wt), evidence_paths=logs, escalation_code=esc_code,
    )


def _publish_ui(ctx: StageContext, state: RunState, base: str, branch: str, title: str, section: str) -> PRSnapshot:
    wt = wt_path(state)
    head = (state.ui_checkpoint or {}).get("head_sha") or git_ops.current_head_sha(wt)
    existing = ctx.scm.find_open_pr(wt, branch)
    expected = state.pr_number or state.pending_ui_pr_number
    if (state.state == State.REVERIFYING or expected is not None) and (
        existing is None or existing.number != expected
    ):
        raise SCMError("无法定位原 PR", code="PR_QUERY_FAILED")

    def check(pr: PRSnapshot) -> None:
        if (pr.state != "OPEN" or pr.head_branch != branch or pr.head_sha != head
                or (existing and pr.number != existing.number) or git_ops.current_head_sha(wt) != head):
            raise SCMError("PR 或工作区版本与验收版本不符", code="PR_UPDATE_FAILED")

        if pr.base_branch.removeprefix("origin/") != base.removeprefix("origin/"):
            raise SCMError("PR 目标分支不符", code="PR_BASE_MISMATCH")

    if existing:
        check(existing)
        if state.state == State.PR_OPENING and expected is None:
            state.pending_ui_pr_number = existing.number
            ctx.save_state(state)
        if not needs_ui_update(state, section):
            return existing
        body = replace_ui_section(existing.body, section)
        if state.state == State.REVERIFYING and body == existing.body:
            return existing
        updated = ctx.scm.create_or_update_pr(wt, base, branch, title, body, expected_pr=existing)
    else:
        body = render_pr_body(ctx.intake, state, section)
        updated = ctx.scm.create_or_update_pr(wt, base, branch, title, body, create_only=True)
    check(updated)
    if existing is None:
        state.pending_ui_pr_number = updated.number
        ctx.save_state(state)
    if updated.body != body:
        raise SCMError("PR 正文与更新回执不符", code="PR_UPDATE_FAILED")
    return updated


def handle_pr_opening(ctx: StageContext, state: RunState) -> RunState:
    wt, base, branch = wt_path(state), base_branch_for(state, ctx.repo_cfg), state.branch or slugify_run_id(ctx.intake.run_id)
    section = prepare_ui_section(ctx, state)
    if isinstance(section, RunState):
        return section
    try:
        git_ops.push_branch(wt, branch, force_with_lease=False)
    except git_ops.GitError as exc:
        return machine.escalate(state, "GIT_PUSH_FAILED", str(exc), [])
    title = state.commit_message or machine.validate_commit_message(None, ctx.repo_cfg.name, ctx.intake.title)
    try:
        if state.pending_ui_pr_number or (state.ui_checkpoint or {}).get("required") or needs_ui_update(state, section):
            pr = _publish_ui(ctx, state, base, branch, title, section)
        else:
            pr = ctx.scm.create_or_update_pr(wt, base, branch, title, render_pr_body(ctx.intake, state, section))
    except SCMError as exc:
        return machine.escalate(state, exc.code, str(exc), [])
    if state.ui_checkpoint:
        state.ui_checkpoint["published"] = bool(section)
    return machine.on_pr_opened(
        state, pr_number=pr.number, pr_url=pr.url, head_sha=git_ops.current_head_sha(wt),
        ui_evidence_gist_id=state.ui_evidence_gist_id,
    )


def handle_reverifying(ctx: StageContext, state: RunState) -> RunState:
    wt, base, branch = wt_path(state), base_branch_for(state, ctx.repo_cfg), state.branch or slugify_run_id(ctx.intake.run_id)
    tag = f"reverify-r{stage_attempt_num(state, State.REVERIFYING)}"

    def _fail(msg: str, paths: list[str] | None = None, code: str | None = None) -> RunState:
        return machine.on_reverify_done(
            state, passed=False, repo_cfg=ctx.repo_cfg, failure_summary=msg,
            tree_fp=git_ops.working_tree_fingerprint(wt), evidence_paths=paths, escalation_code=code,
        )

    cp = state.ui_checkpoint
    if cp and cp.get("stage") == State.REVERIFYING.value and not cp.get("closed"):
        try:
            check_cycle_identity(state, cp)
            commit_msg, ui_req = cp["commit_message"], cp["required"]
        except (git_ops.GitError, KeyError, OSError, TypeError, ValueError):
            return _fail("复验检查点、版本或印章不符，请 --reverify", code="INVALID_STAGE_OUTPUT")
    else:
        if state.active_agent:
            return _fail("缺少视觉会话检查点", code="INVALID_STAGE_OUTPUT")
        ok, commit_msg, err, logs, esc_code = commit_and_verify(ctx, wt, base, state, f"{tag}-verify.log")
        if not ok:
            return _fail(err, logs, esc_code)
        ui_req = begin_cycle(ctx, state, commit_msg)
        ctx.save_state(state)
    if ui_req:
        approved = check_ui(ctx, state)
        if isinstance(approved, RunState):
            return approved

    gates_ok, gates_err, gate_logs, gates_code = _run_gates_and_redlines(ctx, wt, base, state, tag)
    if not gates_ok:
        return _fail(gates_err, gate_logs, gates_code)

    section = prepare_ui_section(ctx, state)
    if isinstance(section, RunState):
        return section
    try:
        git_ops.push_branch(wt, branch, force_with_lease=(state.reverify_origin == ReverifyOrigin.MERGING_REBASE))
    except git_ops.GitError as exc:
        return _fail(str(exc), code="GIT_PUSH_FAILED")

    if needs_ui_update(state, section):
        try:
            _publish_ui(ctx, state, base, branch, commit_msg, section)
        except SCMError as exc:
            return _fail(str(exc), code=exc.code)

    if state.ui_checkpoint:
        state.ui_checkpoint["published"] = bool(section)
    if state.csr_post_push_resolve and state.reverify_origin == ReverifyOrigin.RESOLVING:
        rc_ok, rc_err, rc_log = run_csr_resolve_comments(ctx, wt, state.csr_post_push_resolve, tag)
        if not rc_ok:
            return _fail(rc_err, [rc_log] if rc_log else [], "CSR_RESOLVE_COMMENTS_FAILED")

    return machine.on_reverify_done(
        state, passed=True, repo_cfg=ctx.repo_cfg, head_sha=git_ops.current_head_sha(wt),
        tree_sha=git_ops.current_head_tree(wt), tree_fp=git_ops.working_tree_fingerprint(wt), evidence_paths=gate_logs,
    )


def handle_ci_waiting(ctx: StageContext, state: RunState) -> RunState:
    wt = wt_path(state)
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


def _validate_pr_merge_snapshot(
    pr: Any, *, local_head: str, expected_base: str, state: RunState
) -> RunState | None:
    if pr.head_sha != local_head:
        return machine.escalate(state, "MERGE_GATE_SHA_MISMATCH", f"HEAD mismatch: local={local_head}, pr={pr.head_sha}", [])
    if pr.state.strip().upper() != "OPEN":
        return machine.escalate(state, "MERGE_GATE_PR_NOT_OPEN", f"PR #{pr.number} state is {pr.state!r}", [])
    if pr.is_draft:
        return machine.escalate(state, "MERGE_GATE_PR_DRAFT", f"PR #{pr.number} is still a draft", [])
    if pr.base_branch.strip().removeprefix("origin/") != expected_base:
        return machine.escalate(
            state, "MERGE_GATE_BASE_MISMATCH",
            f"PR #{pr.number} base branch {pr.base_branch!r} != verified base {expected_base!r}", [],
        )
    mergeable, merge_st = pr.mergeable.strip().upper(), pr.merge_state_status.strip().upper()
    if mergeable == "CONFLICTING" or merge_st == "DIRTY":
        record_conflict_escalation(state, key=f"merging_pr:{pr.number}:{local_head}")
        return machine.escalate(
            state,
            "MERGE_CONFLICT",
            f"PR #{pr.number} has merge conflicts",
            [],
            conflict_source="merging_pr_conflict",
            conflict_head_sha=local_head,
        )
    return None


def _execute_merging_under_lock(ctx: StageContext, wt: Path, base: str, state: RunState) -> RunState:
    assert state.pr_number is not None
    try:
        pr = ctx.scm.get_pr_status(wt, state.pr_number)
    except SCMError as exc:
        return machine.escalate(state, exc.code, str(exc), [])

    # Gate 1: clean worktree & HEAD == PR head_sha
    rc_st, porcelain = git_stdout(wt, "status", "--porcelain")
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
    rc_sp, raw_sp = git_stdout(wt, "rev-parse", "--git-path", "verify-pass-tree")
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

    # Gate 6: OPEN, non-draft, matching base_branch, non-conflicting, fresh base ancestry, CI SUCCESS
    expected_base = base.strip().removeprefix("origin/")
    if (err_st := _validate_pr_merge_snapshot(pr, local_head=local_head, expected_base=expected_base, state=state)) is not None:
        return err_st
    merge_st = pr.merge_state_status.strip().upper()

    try:
        base_included, base_sha, _base_ref = fetch_and_check_base_included(wt, base)
    except RuntimeError as exc:
        return machine.escalate(state, "MERGE_GATE_BASE_CHECK_FAILED", str(exc), [])

    if base_included and merge_st == "BEHIND":
        for _ in range(2):
            ctx.sleep_fn(1.0)
            try:
                pr = ctx.scm.get_pr_status(wt, state.pr_number)
            except SCMError as exc:
                return machine.escalate(state, exc.code, str(exc), [])
            if (err_st := _validate_pr_merge_snapshot(pr, local_head=local_head, expected_base=expected_base, state=state)) is not None:
                return err_st
            merge_st = pr.merge_state_status.strip().upper()
            try:
                base_included, base_sha, _base_ref = fetch_and_check_base_included(wt, base)
            except RuntimeError as exc:
                return machine.escalate(state, "MERGE_GATE_BASE_CHECK_FAILED", str(exc), [])
            if not base_included or merge_st != "BEHIND":
                break
        if base_included and merge_st == "BEHIND":
            return machine.escalate(
                state,
                "MERGE_GATE_STALE_BEHIND",
                f"PR #{pr.number} still reports BEHIND after refresh although {base} ({base_sha[:12]}) is included",
                [],
            )

    if not base_included:
        max_rebases = ctx.repo_cfg.budgets.max_rebase_rounds + state.extra_budgets.rebase_rounds
        if state.budgets.rebase_rounds >= max_rebases:
            return machine.on_merge_behind_rebased(state, repo_cfg=ctx.repo_cfg, conflict=False)
        try:
            rebased_ok, detail = git_ops.rebase_onto_base(wt, base)
        except git_ops.GitError as exc:
            log_p = ctx.store.write_log(f"{tag}-rebase-failed.log", str(exc))
            return machine.escalate(state, "MERGE_REBASE_FAILED", str(exc), [str(log_p)])
        if not rebased_ok:
            record_conflict_escalation(state, key=f"merging_rebase:{local_head}:{base_sha}")
            log_p = ctx.store.write_log(f"{tag}-rebase-conflict.log", detail)
            return machine.on_merge_behind_rebased(state, repo_cfg=ctx.repo_cfg, conflict=True, evidence_paths=[str(log_p)])
        head_after = git_ops.current_head_sha(wt)
        record_auto_rebase(state, old_sha=local_head, new_sha=head_after, kind="merging_rebase")
        nxt = machine.on_merge_behind_rebased(
            state, repo_cfg=ctx.repo_cfg, head_sha=head_after,
            tree_fp=git_ops.working_tree_fingerprint(wt), conflict=False,
        )
        if nxt.state == State.REVERIFYING:
            nxt.concurrency_metrics.awaiting_baseline_rereview = True
        return nxt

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
    return merged


def handle_merging(ctx: StageContext, state: RunState) -> RunState:
    wt, base = wt_path(state), base_branch_for(state, ctx.repo_cfg)
    if state.pr_number is None:
        return machine.escalate(state, "MERGE_GATE_MISSING_PR", "MERGING missing pr_number", [])
    try:
        with hold_merge_lock(ctx, wt, base, state):
            result = _execute_merging_under_lock(ctx, wt, base, state)
    except ValueError as exc:
        return machine.escalate(state, "MERGE_LOCK_IDENTITY_UNRESOLVED", str(exc), [])
    if result.state != State.MERGED:
        return result
    try:
        git_ops.cleanup_worktree(Path(ctx.repo_cfg.root), wt, created_by_factory=state.created_worktree_by_factory)
    except (git_ops.GitError, OSError) as exc:
        with contextlib.suppress(OSError):
            ctx.store.write_log("cleanup-after-merge.log", f"Best-effort worktree cleanup failed: {exc}\n")
    if ctx.repo_cfg.delete_branch_on_merge and state.branch:
        with contextlib.suppress(git_ops.GitError, OSError):
            git_ops.delete_merged_branch(Path(ctx.repo_cfg.root), state.branch)
    return result
