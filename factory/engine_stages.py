"""L4 deterministic stage handlers: workspace, verify(3 substeps), PR, reverify, CI, merge."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from factory import git_ops, machine
from factory.engine_helpers import (
    StageContext,
    base_branch_for,
    commit_and_verify,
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
from factory.engine_merge import (
    _execute_merging_under_lock as _execute_merging_under_lock,
)
from factory.engine_merge import (
    _validate_pr_merge_snapshot as _validate_pr_merge_snapshot,
)
from factory.engine_merge import (
    handle_merging,
)
from factory.engine_ui import begin_cycle, check_cycle_identity, check_ui
from factory.models import CIStatus, PRSnapshot, RunState
from factory.scm.base import SCMError
from factory.states import ReverifyOrigin, State, VerifySubstep
from factory.ui_delivery import (
    needs_ui_update,
    prepare_design_diagrams_section,
    prepare_ui_section,
    replace_ui_section,
    verify_pr_body_after_publish,
)

_PR_HEAD_SYNC_DELAYS: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0, 3.0, 4.0)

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
        return machine.escalate(
            state, "DESIGN_NOT_FROZEN", "Cannot prepare workspace before design is frozen", []
        )
    existing = (
        Path(state.worktree_path)
        if state.worktree_path and not state.created_worktree_by_factory
        else None
    )
    base = base_branch_for(state, ctx.repo_cfg)

    def record_ownership(workspace: git_ops.WorkspaceResult) -> None:
        # Setup can block or be interrupted. Keep the stage retryable until it succeeds.
        state.worktree_path = str(workspace.worktree_path)
        state.branch = workspace.branch
        state.created_worktree_by_factory = workspace.created_by_factory
        ctx.save_state(state)

    try:
        ws = git_ops.prepare_worktree(
            Path(ctx.repo_cfg.root),
            ctx.intake.run_id,
            state.branch or slugify_run_id(ctx.intake.run_id),
            base,
            existing_worktree=existing,
            sync_skills_script=ctx.sync_skills_script,
            workspace_setup=ctx.repo_cfg.workspace_setup,
            log_dir=ctx.store.logs_dir,
            on_worktree=record_ownership,
        )
    except git_ops.GitError as exc:
        return machine.escalate(
            state, "WORKSPACE_SETUP_FAILED", str(exc), [str(ctx.store.logs_dir)]
        )
    return machine.on_workspace_ready(
        state,
        worktree_path=str(ws.worktree_path),
        branch=ws.branch,
        created_worktree_by_factory=ws.created_by_factory,
        base_branch=base,
        initial_tree_fp=git_ops.working_tree_fingerprint(ws.worktree_path),
        intake=ctx.intake,
    )


def handle_verifying(ctx: StageContext, state: RunState) -> RunState:
    wt, base = wt_path(state), base_branch_for(state, ctx.repo_cfg)
    substep = state.verify_substep or VerifySubstep.COMMIT_AND_VERIFY
    rnum = (
        sum(
            1
            for e in state.history
            if e.get("from") == State.VERIFYING.value and e.get("to") != State.VERIFYING.value
        )
        + 1
    )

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
            state,
            substep=substep,
            passed=ok,
            repo_cfg=ctx.repo_cfg,
            failure_summary=None if ok else err,
            commit_message=commit_msg if ok else None,
            fallback_title=ctx.intake.title,
            head_sha=git_ops.current_head_sha(wt) if ok else None,
            tree_sha=git_ops.current_head_tree(wt) if ok else None,
            tree_fp=git_ops.working_tree_fingerprint(wt),
            ui_evidence_required=begin_cycle(ctx, state, commit_msg) if ok else False,
            evidence_paths=logs,
            escalation_code=esc_code,
        )

    if substep == VerifySubstep.CAPTURE_AND_CHECK_UI:
        approved = check_ui(ctx, state)
        if isinstance(approved, RunState):
            return approved
        return machine.on_verifying_step_done(
            state,
            substep=substep,
            passed=True,
            repo_cfg=ctx.repo_cfg,
            tree_fp=git_ops.working_tree_fingerprint(wt),
            evidence_paths=[approved["review_ref"]],
        )

    ok, err, logs, esc_code = _run_gates_and_redlines(ctx, wt, base, state, f"verify-r{rnum}")
    return machine.on_verifying_step_done(
        state,
        substep=substep,
        passed=ok,
        repo_cfg=ctx.repo_cfg,
        failure_summary=err or None,
        tree_fp=git_ops.working_tree_fingerprint(wt),
        evidence_paths=logs,
        escalation_code=esc_code,
    )


def _publish_ui(
    ctx: StageContext,
    state: RunState,
    base: str,
    branch: str,
    title: str,
    section: str,
    *,
    ui_attachments: Sequence[Path] = (),
    design_section: str = "",
    design_attachments: Sequence[Path] = (),
) -> PRSnapshot:
    wt = wt_path(state)
    head = (state.ui_checkpoint or {}).get("head_sha") or git_ops.current_head_sha(wt)
    existing = ctx.scm.find_open_pr(wt, branch)
    expected = state.pr_number or state.pending_ui_pr_number
    if (state.state == State.REVERIFYING or expected is not None) and (
        existing is None or existing.number != expected
    ):
        raise SCMError("无法定位原 PR", code="PR_QUERY_FAILED")
    expected_num = existing.number if existing else None

    def check(pr: PRSnapshot, *, require_head: bool = True) -> None:
        if (
            pr.state != "OPEN"
            or pr.head_branch != branch
            or (require_head and pr.head_sha != head)
            or (expected_num is not None and pr.number != expected_num)
            or git_ops.current_head_sha(wt) != head
        ):
            raise SCMError("PR 或工作区版本与验收版本不符", code="PR_UPDATE_FAILED")

        if pr.base_branch.removeprefix("origin/") != base.removeprefix("origin/"):
            raise SCMError("PR 目标分支不符", code="PR_BASE_MISMATCH")

    if existing:
        for delay in (*_PR_HEAD_SYNC_DELAYS, None):
            if existing is None or (expected is not None and existing.number != expected):
                raise SCMError("无法定位原 PR", code="PR_QUERY_FAILED")
            check(existing, require_head=False)
            if existing.head_sha == head:
                break
            if delay is None:
                raise SCMError(
                    f"PR 或工作区版本与验收版本不符 (pr.head_sha={existing.head_sha[:12]}, head={head[:12]})",
                    code="PR_UPDATE_FAILED",
                )
            ctx.sleep_fn(delay)
            existing = ctx.scm.find_open_pr(wt, branch)
        assert existing is not None
        if state.state == State.PR_OPENING and expected is None:
            state.pending_ui_pr_number = existing.number
            ctx.save_state(state)
        if not needs_ui_update(state, section):
            return existing
        body = replace_ui_section(existing.body, section)
        if state.state == State.REVERIFYING and body == existing.body:
            return existing
        used_attachments = tuple(ui_attachments)
        updated = ctx.scm.create_or_update_pr(
            wt,
            base,
            branch,
            title,
            body,
            expected_pr=existing,
            attachments=used_attachments,
        )
    else:
        body = render_pr_body(ctx.intake, state, section, design_section=design_section)
        used_attachments = (*design_attachments, *ui_attachments)
        if design_attachments:
            try:
                updated = ctx.scm.create_or_update_pr(
                    wt,
                    base,
                    branch,
                    title,
                    body,
                    create_only=True,
                    attachments=used_attachments,
                )
            except SCMError as exc:
                if ctx.scm.find_open_pr(wt, branch) is not None:
                    raise
                ctx.store.write_log(
                    "pr-attachments.log",
                    f"Design diagram attachment failed, degrading to PR without design diagrams: {exc.code}: {exc}\n",
                )
                body = render_pr_body(ctx.intake, state, section)
                used_attachments = tuple(ui_attachments)
                updated = ctx.scm.create_or_update_pr(
                    wt,
                    base,
                    branch,
                    title,
                    body,
                    create_only=True,
                    attachments=used_attachments,
                )
        else:
            updated = ctx.scm.create_or_update_pr(
                wt,
                base,
                branch,
                title,
                body,
                create_only=True,
                attachments=used_attachments,
            )
    check(updated)
    if existing is None:
        state.pending_ui_pr_number = updated.number
        ctx.save_state(state)
    prev_body = existing.body if existing is not None else None
    if not verify_pr_body_after_publish(
        updated.body, body, used_attachments, previous_body=prev_body
    ):
        raise SCMError("PR 正文与更新回执不符", code="PR_UPDATE_FAILED")
    return updated


def handle_pr_opening(ctx: StageContext, state: RunState) -> RunState:
    wt, base, branch = (
        wt_path(state),
        base_branch_for(state, ctx.repo_cfg),
        state.branch or slugify_run_id(ctx.intake.run_id),
    )
    ui_res = prepare_ui_section(ctx, state)
    if isinstance(ui_res, RunState):
        return ui_res
    section, ui_attachments = ui_res
    design_section, design_attachments = prepare_design_diagrams_section(ctx.store, ctx.intake)
    try:
        git_ops.push_branch(wt, branch, force_with_lease=False)
    except git_ops.GitError as exc:
        return machine.escalate(state, "GIT_PUSH_FAILED", str(exc), [])
    title = state.commit_message or machine.validate_commit_message(
        None, ctx.repo_cfg.name, ctx.intake.title
    )
    try:
        if (
            state.pending_ui_pr_number
            or (state.ui_checkpoint or {}).get("required")
            or needs_ui_update(state, section)
        ):
            pr = _publish_ui(
                ctx,
                state,
                base,
                branch,
                title,
                section,
                ui_attachments=ui_attachments,
                design_section=design_section,
                design_attachments=design_attachments,
            )
        elif design_attachments:
            body_with_design = render_pr_body(
                ctx.intake, state, section, design_section=design_section
            )
            try:
                pr = ctx.scm.create_or_update_pr(
                    wt,
                    base,
                    branch,
                    title,
                    body_with_design,
                    attachments=design_attachments,
                )
            except SCMError as exc:
                ctx.store.write_log(
                    "pr-attachments.log",
                    f"Design diagram attachment failed, degrading to PR without design diagrams: {exc.code}: {exc}\n",
                )
                pr = ctx.scm.create_or_update_pr(
                    wt, base, branch, title, render_pr_body(ctx.intake, state, section)
                )
        else:
            pr = ctx.scm.create_or_update_pr(
                wt, base, branch, title, render_pr_body(ctx.intake, state, section)
            )
    except SCMError as exc:
        return machine.escalate(state, exc.code, str(exc), [])
    if state.ui_checkpoint:
        state.ui_checkpoint["published"] = bool(section)
    return machine.on_pr_opened(
        state,
        pr_number=pr.number,
        pr_url=pr.url,
        head_sha=git_ops.current_head_sha(wt),
    )


def handle_reverifying(ctx: StageContext, state: RunState) -> RunState:
    wt, base, branch = (
        wt_path(state),
        base_branch_for(state, ctx.repo_cfg),
        state.branch or slugify_run_id(ctx.intake.run_id),
    )
    tag = f"reverify-r{stage_attempt_num(state, State.REVERIFYING)}"

    def _fail(msg: str, paths: list[str] | None = None, code: str | None = None) -> RunState:
        return machine.on_reverify_done(
            state,
            passed=False,
            repo_cfg=ctx.repo_cfg,
            failure_summary=msg,
            tree_fp=git_ops.working_tree_fingerprint(wt),
            evidence_paths=paths,
            escalation_code=code,
        )

    cp = state.ui_checkpoint
    if cp and cp.get("stage") == State.REVERIFYING.value and not cp.get("closed"):
        try:
            check_cycle_identity(state, cp)
            commit_msg, ui_req = cp["commit_message"], cp["required"]
        except (git_ops.GitError, KeyError, OSError, TypeError, ValueError):
            return _fail("复验检查点、版本或印章不符，请 --reverify", code="INVALID_STAGE_OUTPUT")
    else:
        if state.active_agent or state.pending_dispatch:
            return _fail("缺少视觉会话检查点", code="INVALID_STAGE_OUTPUT")
        ok, commit_msg, err, logs, esc_code = commit_and_verify(
            ctx, wt, base, state, f"{tag}-verify.log"
        )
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

    ui_res = prepare_ui_section(ctx, state)
    if isinstance(ui_res, RunState):
        return ui_res
    section, ui_attachments = ui_res
    try:
        git_ops.push_branch(
            wt, branch, force_with_lease=(state.reverify_origin == ReverifyOrigin.MERGING_REBASE)
        )
    except git_ops.GitError as exc:
        return _fail(str(exc), code="GIT_PUSH_FAILED")

    if needs_ui_update(state, section):
        try:
            _publish_ui(
                ctx, state, base, branch, commit_msg, section, ui_attachments=ui_attachments
            )
        except SCMError as exc:
            return _fail(str(exc), code=exc.code)

    if state.ui_checkpoint:
        state.ui_checkpoint["published"] = bool(section)
    if state.csr_post_push_resolve and state.reverify_origin == ReverifyOrigin.RESOLVING:
        rc_ok, rc_err, rc_log = run_csr_resolve_comments(
            ctx, wt, state.csr_post_push_resolve, tag, state=state
        )
        if not rc_ok:
            return _fail(rc_err, [rc_log] if rc_log else [], "CSR_RESOLVE_COMMENTS_FAILED")

    return machine.on_reverify_done(
        state,
        passed=True,
        repo_cfg=ctx.repo_cfg,
        head_sha=git_ops.current_head_sha(wt),
        tree_sha=git_ops.current_head_tree(wt),
        tree_fp=git_ops.working_tree_fingerprint(wt),
        evidence_paths=gate_logs,
    )


def handle_ci_waiting(ctx: StageContext, state: RunState) -> RunState:
    wt = wt_path(state)
    if state.pr_number is None or not state.head_sha:
        return machine.escalate(
            state, "CI_STATE_INVALID", "CI_WAITING missing pr_number or head_sha", []
        )
    deadline, attempt = (
        ctx.clock_fn() + ctx.repo_cfg.budgets.ci_timeout_sec,
        stage_attempt_num(state, State.CI_WAITING),
    )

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
                state,
                ci_status=ci,
                repo_cfg=ctx.repo_cfg,
                tree_fp=git_ops.working_tree_fingerprint(wt),
                evidence_paths=evidence,
            )
        if ctx.clock_fn() >= deadline:
            return machine.on_ci_result(
                state,
                repo_cfg=ctx.repo_cfg,
                ci_status=CIStatus(
                    head_sha=state.head_sha,
                    state="TIMED_OUT",
                    summary=f"CI timed out after {ctx.repo_cfg.budgets.ci_timeout_sec}s: {ci.summary}",
                ),
            )
        ctx.sleep_fn(ctx.repo_cfg.budgets.ci_poll_interval_sec)
