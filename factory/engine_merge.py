"""L4 deterministic stage handlers: merge gates and cleanup."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from typing import Any

from factory import git_ops, machine
from factory import review_budget as rb
from factory.engine_cleanup import run_cleanup_step
from factory.engine_helpers import (
    StageContext,
    base_branch_for,
    git_stdout,
    pr_has_conflicts,
    stage_attempt_num,
    wt_path,
)
from factory.engine_helpers import run_gates_and_redlines as _run_gates_and_redlines
from factory.models import RepoConfig, RunState
from factory.post_merge import run_post_merge_wrapup
from factory.repo_identity import (
    fetch_and_check_base_included,
    rebase_review_diff,
    resolve_repo_identity,
)
from factory.scm.base import SCMError
from factory.states import State
from factory.store import RunStore


def _validate_pr_merge_snapshot(
    pr: Any, *, local_head: str, expected_base: str, state: RunState, check_conflict: bool = True
) -> RunState | None:
    if pr.head_sha != local_head:
        return machine.escalate(
            state,
            "MERGE_GATE_SHA_MISMATCH",
            f"HEAD mismatch: local={local_head}, pr={pr.head_sha}",
            [],
        )
    if pr.state.strip().upper() != "OPEN":
        return machine.escalate(
            state, "MERGE_GATE_PR_NOT_OPEN", f"PR #{pr.number} state is {pr.state!r}", []
        )
    if pr.is_draft:
        return machine.escalate(
            state, "MERGE_GATE_PR_DRAFT", f"PR #{pr.number} is still a draft", []
        )
    if pr.base_branch.strip().removeprefix("origin/") != expected_base:
        return machine.escalate(
            state,
            "MERGE_GATE_BASE_MISMATCH",
            f"PR #{pr.number} base branch {pr.base_branch!r} != verified base {expected_base!r}",
            [],
        )
    if check_conflict and pr_has_conflicts(pr):
        return machine.escalate(
            state,
            "MERGE_CONFLICT",
            f"PR #{pr.number} has merge conflicts",
            [],
        )
    return None


def rebase_pr(
    store: RunStore,
    repo_cfg: RepoConfig,
    state: RunState,
    wt: Path,
    base: str,
    tag: str,
    *,
    base_sha: str | None = None,
) -> RunState:
    pre = None
    if base_sha and state.head_sha and rb.can_preserve_review(state):
        pre = rebase_review_diff(wt, base_sha, state.head_sha, before=True)
    try:
        rebased_ok, detail = git_ops.rebase_onto_base(wt, base)
    except git_ops.GitError as exc:
        log_p = store.write_log(f"{tag}-rebase-failed.log", str(exc))
        return machine.escalate(state, "MERGE_REBASE_FAILED", str(exc), [str(log_p)])
    if not rebased_ok:
        if state.budgets.local_fix_rounds < rb.effective_budget_limit(
            state, repo_cfg, "local_fix_rounds", "max_local_fix_rounds"
        ):
            try:
                target_sha, conflicted = git_ops.prepare_conflict_worktree(wt, base)
            except git_ops.GitError as exc:
                log_p = store.write_log(f"{tag}-rebase-failed.log", str(exc))
                return machine.escalate(state, "MERGE_REBASE_FAILED", str(exc), [str(log_p)])
            if not conflicted:
                if not git_ops.changed_files_from_base(wt, base):
                    msg = f"Rebase onto {base!r} left no net changes relative to base branch"
                    log_p = store.write_log(f"{tag}-rebase-conflict.log", msg)
                    return machine.escalate(
                        state, "PRE_VERIFY_REBASE_NO_CHANGES", msg, [str(log_p)]
                    )
                return machine.on_merge_behind_rebased(
                    state,
                    repo_cfg=repo_cfg,
                    head_sha=target_sha,
                    tree_fp=git_ops.working_tree_fingerprint(wt),
                    conflict=False,
                )
            files_desc = ", ".join(conflicted)
            detail = f"{detail}\nPrepared worktree on target base {base} ({target_sha[:12]}); resolve conflict markers in {files_desc} without running git commit/rebase."
        log_p = store.write_log(f"{tag}-rebase-conflict.log", detail)
        return machine.on_merge_behind_rebased(
            state,
            repo_cfg=repo_cfg,
            tree_fp=git_ops.working_tree_fingerprint(wt),
            conflict=True,
            failure_summary=detail,
            evidence_paths=[str(log_p)],
        )
    head_after = git_ops.current_head_sha(wt)
    preserve = bool(
        pre and base_sha and rebase_review_diff(wt, base_sha, head_after, before=False) == pre
    )
    return machine.on_merge_behind_rebased(
        state,
        repo_cfg=repo_cfg,
        head_sha=head_after,
        preserve_review=preserve,
        tree_fp=git_ops.working_tree_fingerprint(wt),
        conflict=False,
    )


def _execute_merging_under_lock(
    ctx: StageContext, wt: Path, base: str, state: RunState
) -> RunState:
    assert state.pr_number is not None
    try:
        pr = ctx.scm.get_pr_status(wt, state.pr_number)
    except SCMError as exc:
        return machine.escalate(state, exc.code, str(exc), [])

    # Gate 1: clean worktree & HEAD == PR head_sha
    rc_st, porcelain = git_stdout(wt, "status", "--porcelain")
    if rc_st != 0 or porcelain:
        return machine.escalate(
            state, "MERGE_GATE_DIRTY_WORKTREE", "Worktree is not clean before merge", []
        )
    local_head, local_tree = git_ops.current_head_sha(wt), git_ops.current_head_tree(wt)
    if local_head != pr.head_sha or (state.head_sha and local_head != state.head_sha):
        return machine.escalate(
            state,
            "MERGE_GATE_SHA_MISMATCH",
            f"HEAD mismatch: local={local_head}, pr={pr.head_sha}",
            [],
        )

    # Gate 2: latest CSR review matches current head_sha & merge_allowed
    if not state.last_review_merge_allowed or state.last_review_head_sha != local_head:
        return machine.escalate(
            state, "MERGE_GATE_REVIEW_STALE", f"CSR review not approved for {local_head}", []
        )

    # Gate 3: local verify SHA/tree match & verify-pass-tree stamp valid when present
    if state.last_verified_head_sha != local_head or state.last_verified_tree_sha != local_tree:
        return machine.escalate(
            state, "MERGE_GATE_VERIFY_STALE", f"Verified refs mismatch for {local_head}", []
        )
    rc_sp, raw_sp = git_stdout(wt, "rev-parse", "--git-path", "verify-pass-tree")
    stamp = (
        (Path(raw_sp) if Path(raw_sp).is_absolute() else (wt / raw_sp).resolve())
        if rc_sp == 0 and raw_sp
        else None
    )
    if stamp is not None and stamp.is_file():
        stamp_ok, stamp_msg = git_ops.check_verify_stamp(wt)
        if not stamp_ok:
            return machine.escalate(state, "MERGE_GATE_STAMP_INVALID", stamp_msg, [str(stamp)])

    # Gates 4 & 5: gate scripts & redlines
    tag = f"merge-gate-r{stage_attempt_num(state, State.MERGING)}"
    ok, err, logs, esc_code = _run_gates_and_redlines(ctx, wt, base, state, tag)
    if not ok:
        return machine.escalate(state, esc_code or "MERGE_GATE_CHECKS_FAILED", err, logs)

    # Gate 6: OPEN, non-draft, matching base_branch, fresh base ancestry, non-conflicting, CI SUCCESS
    expected_base = base.strip().removeprefix("origin/")
    if (
        err_st := _validate_pr_merge_snapshot(
            pr,
            local_head=local_head,
            expected_base=expected_base,
            state=state,
            check_conflict=False,
        )
    ) is not None:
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
            if (
                err_st := _validate_pr_merge_snapshot(
                    pr,
                    local_head=local_head,
                    expected_base=expected_base,
                    state=state,
                    check_conflict=False,
                )
            ) is not None:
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
        return rebase_pr(ctx.store, ctx.repo_cfg, state, wt, base, tag, base_sha=base_sha)

    if (
        err_st := _validate_pr_merge_snapshot(
            pr, local_head=local_head, expected_base=expected_base, state=state, check_conflict=True
        )
    ) is not None:
        return err_st

    try:
        ci = ctx.scm.get_ci_status(wt, state.pr_number, local_head)
    except SCMError as exc:
        return machine.escalate(state, exc.code, str(exc), [])
    ci_state = ci.state.strip().upper()
    if ci_state == "PENDING":
        return machine.on_merge_ci_pending(state, summary=ci.summary)
    if ci_state != "SUCCESS":
        return machine.escalate(
            state, "MERGE_GATE_CI_NOT_GREEN", f"CI state is {ci.state!r}: {ci.summary}", []
        )

    try:
        merge_sha = ctx.scm.merge_pr(
            wt,
            state.pr_number,
            ctx.intake.overrides.merge_method or ctx.repo_cfg.merge_method,
            ctx.repo_cfg.delete_branch_on_merge,
            expected_head_sha=local_head,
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
    repo_id, err = resolve_repo_identity(wt)
    if repo_id is None:
        return machine.escalate(
            state,
            "MERGE_LOCK_IDENTITY_UNRESOLVED",
            err or f"Unable to resolve canonical repo identity for {wt}",
            [],
        )
    lock_cm = (
        ctx.phase_locks.acquire_merge_lock(
            repo_id,
            run_id=state.run_id,
            repo_name=state.repo_name,
            base_branch=base,
            clock_fn=ctx.clock_fn,
            sleep_fn=ctx.sleep_fn,
        )
        if ctx.phase_locks is not None
        else nullcontext()
    )
    with lock_cm:
        result = _execute_merging_under_lock(ctx, wt, base, state)
    if result.state != State.MERGED:
        return result
    return run_post_merge_wrapup(
        ctx.store, ctx.repo_cfg, result, ctx.runner, cleanup_fn=run_cleanup_step
    )
