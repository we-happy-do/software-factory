"""L2 post-PR state transitions (review, resolve, reverify, CI, merge, terminal)."""

from __future__ import annotations

import copy

from factory import models, states
from factory import review_budget as rb
from factory.machine_core import (
    _RESUME_EXTRA_HINT,
    _RESUME_NOTE_HINT,
    _SUCCESS_STATUSES,
    _apply_refs,
    _finish_fix,
    _pause_for_human,
    _require_state,
    _route_retry,
    _transition,
    escalate,
)
from factory.models import CIStatus, RepoConfig, RunState
from factory.states import ReverifyOrigin, State


def on_pr_opened(
    state: RunState,
    *,
    pr_number: int,
    pr_url: str,
    head_sha: str,
) -> RunState:
    _require_state(state, State.PR_OPENING, "on_pr_opened")
    if pr_number <= 0 or not pr_url.strip() or not head_sha.strip():
        raise ValueError("pr_number (>0), pr_url, and head_sha are required")
    nxt = _transition(state, State.REVIEWING, "pr_opened", pr_number=pr_number)
    nxt.pr_number, nxt.pr_url, nxt.head_sha = pr_number, pr_url.strip(), head_sha.strip()
    nxt.pending_ui_pr_number = None
    return nxt


def on_review_done(
    state: RunState,
    outcome: models.CSRReviewOutcome | None,
    repo_cfg: RepoConfig,
    *,
    evidence_paths: list[str] | None = None,
    needs_human_reason: str | None = None,
) -> RunState:
    """Advance REVIEWING -> CI_WAITING (pass), WAITING_HUMAN, or RESOLVING / ESCALATED (fail)."""
    _require_state(state, State.REVIEWING, "on_review_done")
    paths = list(evidence_paths or [])
    if needs_human_reason is not None or outcome is None:
        return _pause_for_human(
            state,
            needs_human_reason or "REVIEWING stage requested human decision",
            paths,
            _RESUME_NOTE_HINT,
        )
    sha = outcome.head_sha.strip()
    if state.head_sha and sha != state.head_sha.strip():
        raise ValueError(f"CSR review head_sha mismatch: state={state.head_sha!r}, outcome={sha!r}")
    if outcome.final_json_path and outcome.final_json_path not in paths:
        paths.append(outcome.final_json_path)

    fps, details = (
        sorted(set(outcome.open_blocking_fps)),
        (
            []
            if outcome.merge_allowed
            else (
                rb.normalize_blocking_details(
                    outcome.open_blocking_fps,
                    outcome.open_blocking_details,
                    expected_count=outcome.blocking_count,
                )
                or []
            )
        ),
    )
    if outcome.merge_allowed:
        # Passing review NEVER checks or increments review_rounds (post-CI/rebase re-review safe).
        nxt = _transition(state, State.CI_WAITING, "review_passed", score=outcome.score)
        rb.sync_review_snapshot(nxt, head_sha=sha, fps=fps, details=details, merge_allowed=True)
        nxt.last_error_summary = nxt.csr_post_push_resolve = nxt.pending_human_decision = None
        return nxt

    if (
        state.last_review_head_sha is not None
        and sha == state.last_review_head_sha
        and fps
        and fps == state.last_review_blocking_fps
    ):
        esc = escalate(
            state,
            "NO_PROGRESS",
            "Consecutive CSR reviews produced identical (head_sha, open_blocking_fps)",
            paths,
        )
        rb.sync_review_snapshot(esc, head_sha=sha, fps=fps, details=details, merge_allowed=False)
        return esc

    if (osc := rb.detect_review_oscillation(state, outcome)) is not None:
        paused = _pause_for_human(state, osc[0], paths, osc[1], review_oscillation=True)
        rb.sync_review_snapshot(paused, head_sha=sha, fps=fps, details=details, merge_allowed=False)
        return paused

    max_reviews = rb.effective_budget_limit(state, repo_cfg, "review_rounds", "max_review_rounds")
    if state.budgets.review_rounds >= max_reviews:
        esc = escalate(
            state,
            "BUDGET_EXHAUSTED",
            f"review_rounds budget exhausted ({state.budgets.review_rounds}/{max_reviews})",
            paths,
            suggested_actions=_RESUME_EXTRA_HINT,
        )
        rb.sync_review_snapshot(esc, head_sha=sha, fps=fps, details=details, merge_allowed=False)
        return esc

    nxt = _transition(
        state,
        State.RESOLVING,
        "review_failed",
        review_rounds=state.budgets.review_rounds + 1,
        blocking_count=outcome.blocking_count,
        blocking_details=rb.compact_blocking_details(details),
    )
    nxt.budgets.review_rounds, nxt.budgets.local_fix_rounds = state.budgets.review_rounds + 1, 0
    rb.sync_review_snapshot(nxt, head_sha=sha, fps=fps, details=details, merge_allowed=False)
    nxt.csr_post_push_resolve = nxt.pending_human_decision = None
    return nxt


def on_resolve_done(
    state: RunState,
    outcome: models.CSRResolveOutcome,
    tree_fp: str,
    repo_cfg: RepoConfig,
    *,
    evidence_paths: list[str] | None = None,
) -> RunState:
    """Advance RESOLVING -> REVERIFYING, REVIEWING (dismissed_only), WAITING_HUMAN, or ESCALATED."""
    _require_state(state, State.RESOLVING, "on_resolve_done")
    paths = list(evidence_paths or [])
    if outcome.triage_report_path and outcome.triage_report_path not in paths:
        paths.append(outcome.triage_report_path)

    status = outcome.status.strip().lower()
    if status == "needs_human":
        return _pause_for_human(
            state,
            outcome.summary or "CSR resolve requires human triage confirmation",
            paths,
            ["Run factory.cli resume --decision-file <path> or --note '<instruction>' --detach"],
        )
    if status == "no_actionable_changes":
        return escalate(
            state, "NO_PROGRESS", outcome.summary or "CSR resolve had no_actionable_changes", paths
        )
    if status == "dismissed_only":
        if outcome.modified_working_tree:
            raise ValueError("dismissed_only outcome cannot have modified_working_tree=True")
        nxt = _transition(state, State.REVIEWING, "resolve_dismissed_only")
        nxt.csr_post_push_resolve, nxt.pending_human_decision = outcome.csr_post_push_resolve, None
        return nxt
    if status == "resolved":
        if not outcome.modified_working_tree or (
            state.last_stage_tree_fp is not None and tree_fp == state.last_stage_tree_fp
        ):
            return escalate(
                state,
                "NO_PROGRESS",
                "RESOLVING(status=resolved) made no working-tree changes",
                paths,
            )
        nxt = _transition(state, State.REVERIFYING, "resolve_applied")
        nxt.reverify_origin, nxt.last_stage_tree_fp = ReverifyOrigin.RESOLVING, tree_fp
        nxt.csr_post_push_resolve, nxt.pending_human_decision, nxt.last_error_summary = (
            outcome.csr_post_push_resolve,
            None,
            None,
        )
        return nxt
    raise ValueError(f"Unsupported CSRResolveOutcome.status: {outcome.status!r}")


def on_local_fix_done(
    state: RunState,
    *,
    tree_fp: str,
    status: str = "completed",
    needs_human_reason: str | None = None,
    evidence_paths: list[str] | None = None,
) -> RunState:
    """Advance LOCAL_FIXING -> REVERIFYING, WAITING_HUMAN, or ESCALATED."""
    origin = (
        ReverifyOrigin.MERGING_REBASE
        if state.reverify_origin == ReverifyOrigin.MERGING_REBASE
        else ReverifyOrigin.RESOLVING
    )
    return _finish_fix(
        state,
        expected=State.LOCAL_FIXING,
        origin=origin,
        tree_fp=tree_fp,
        status=status,
        fail_code="LOCAL_FIX_FAILED",
        event="local_fix_done",
        needs_human_reason=needs_human_reason,
        evidence_paths=evidence_paths,
    )


def on_reverify_done(
    state: RunState,
    *,
    passed: bool,
    repo_cfg: RepoConfig,
    head_sha: str | None = None,
    tree_sha: str | None = None,
    tree_fp: str | None = None,
    failure_summary: str | None = None,
    evidence_paths: list[str] | None = None,
    escalation_code: str | None = None,
    needs_human_reason: str | None = None,
) -> RunState:
    """Re-enter review unless an unchanged rebase can carry approval into CI."""
    _require_state(state, State.REVERIFYING, "on_reverify_done")
    if state.reverify_origin is None:
        raise ValueError("REVERIFYING state is missing reverify_origin")
    paths = list(evidence_paths or [])
    if needs_human_reason is not None:
        return _pause_for_human(state, needs_human_reason, paths, _RESUME_NOTE_HINT)
    if passed:
        carry = rb.can_carry_review(state, head_sha)
        nxt = _transition(state, State.CI_WAITING if carry else State.REVIEWING, "reverify_passed")
        if nxt.ui_checkpoint:
            nxt.ui_checkpoint["closed"] = True
        if carry:
            nxt.history[-1].update(
                review_carried_over=True,
                review_source_head_sha=state.last_review_head_sha,
                head_sha=head_sha,
            )
            nxt.last_review_head_sha, nxt.last_review_merge_allowed = head_sha, True
        elif state.reverify_origin == ReverifyOrigin.MERGING_REBASE or (
            head_sha and head_sha.strip() != (nxt.last_review_head_sha or "").strip()
        ):
            nxt.last_review_merge_allowed = False
        nxt.reverify_origin = nxt.csr_post_push_resolve = nxt.last_error_summary = None
        _apply_refs(nxt, head_sha=head_sha, tree_sha=tree_sha, tree_fp=tree_fp)
        return nxt
    if escalation_code:
        return escalate(
            state, escalation_code, failure_summary or f"REVERIFYING {escalation_code}", paths
        )
    if state.reverify_origin in {ReverifyOrigin.MERGING_REBASE, ReverifyOrigin.RESOLVING}:
        from_rebase = state.reverify_origin == ReverifyOrigin.MERGING_REBASE
        nxt = _route_retry(
            state,
            repo_cfg,
            counter="local_fix_rounds",
            max_attr="max_local_fix_rounds",
            target=State.LOCAL_FIXING,
            event="reverify_failed_to_local_fix",
            failure_summary=failure_summary
            or f"REVERIFYING failed after {state.reverify_origin.value}",
            tree_fp=tree_fp,
            evidence_paths=paths,
        )
        if from_rebase and nxt.state == State.LOCAL_FIXING:
            nxt.reverify_origin = ReverifyOrigin.MERGING_REBASE
        return nxt
    return _route_retry(
        state,
        repo_cfg,
        counter="ci_fix_rounds",
        max_attr="max_ci_fix_rounds",
        target=State.CI_FIXING,
        event="reverify_failed_to_ci_fix",
        failure_summary=failure_summary or "REVERIFYING failed after CI_FIXING",
        tree_fp=tree_fp,
        evidence_paths=paths,
    )


def on_ci_result(
    state: RunState,
    *,
    ci_status: CIStatus,
    repo_cfg: RepoConfig,
    tree_fp: str | None = None,
    evidence_paths: list[str] | None = None,
) -> RunState:
    """Advance CI_WAITING -> MERGING (success), CI_WAITING (pending), or CI_FIXING / ESCALATED."""
    _require_state(state, State.CI_WAITING, "on_ci_result")
    if state.head_sha and ci_status.head_sha.strip() != state.head_sha.strip():
        raise ValueError(
            f"CIStatus head_sha mismatch: state={state.head_sha!r}, ci={ci_status.head_sha!r}"
        )
    paths, ci_state = list(evidence_paths or []), ci_status.state.strip().upper()
    if ci_state == "PENDING":
        return copy.deepcopy(state)
    if ci_state == "SUCCESS":
        nxt = _transition(state, State.MERGING, "ci_passed")
        nxt.last_error_summary = None
        return nxt
    if ci_state == "TIMED_OUT":
        return escalate(state, "CI_TIMEOUT", ci_status.summary or "CI checks timed out", paths)
    if ci_state in {"FAILURE", "ERROR"}:
        return _route_retry(
            state,
            repo_cfg,
            counter="ci_fix_rounds",
            max_attr="max_ci_fix_rounds",
            target=State.CI_FIXING,
            event="ci_failed",
            failure_summary=ci_status.summary or "Required CI checks failed",
            tree_fp=tree_fp,
            evidence_paths=paths,
        )
    raise ValueError(f"Unsupported CIStatus.state: {ci_status.state!r}")


def on_ci_fix_done(
    state: RunState,
    *,
    tree_fp: str,
    status: str = "completed",
    needs_human_reason: str | None = None,
    evidence_paths: list[str] | None = None,
    remote_ci_recovered: bool = False,
) -> RunState:
    """Advance CI_FIXING -> REVERIFYING(origin=CI_FIXING), CI_WAITING, WAITING_HUMAN, or ESCALATED."""
    if (
        remote_ci_recovered
        and status.strip().lower() in _SUCCESS_STATUSES
        and state.last_stage_tree_fp is not None
        and tree_fp == state.last_stage_tree_fp
    ):
        _require_state(state, State.CI_FIXING, "ci_fix_done")
        nxt = _transition(state, State.CI_WAITING, "ci_fix_done", remote_ci_recovered=True)
        nxt.last_stage_tree_fp = tree_fp
        nxt.last_error_summary = nxt.pending_human_decision = None
        return nxt
    return _finish_fix(
        state,
        expected=State.CI_FIXING,
        origin=ReverifyOrigin.CI_FIXING,
        tree_fp=tree_fp,
        status=status,
        fail_code="CI_FIX_FAILED",
        event="ci_fix_done",
        needs_human_reason=needs_human_reason,
        evidence_paths=evidence_paths,
    )


def on_merge_behind_rebased(
    state: RunState,
    *,
    repo_cfg: RepoConfig,
    head_sha: str | None = None,
    tree_fp: str | None = None,
    conflict: bool = False,
    preserve_review: bool = False,
    failure_summary: str | None = None,
    evidence_paths: list[str] | None = None,
) -> RunState:
    if state.state not in {State.MERGING, State.REVIEWING}:
        raise states.InvalidTransitionError(
            state.state,
            State.LOCAL_FIXING if conflict else State.REVERIFYING,
            "Rebase requires MERGING or REVIEWING",
        )
    paths = list(evidence_paths or [])
    if conflict:
        nxt = _route_retry(
            state,
            repo_cfg,
            counter="local_fix_rounds",
            max_attr="max_local_fix_rounds",
            target=State.LOCAL_FIXING,
            event="merge_conflict_to_local_fix",
            failure_summary=failure_summary or "Rebase onto base branch had conflicts",
            tree_fp=tree_fp,
            evidence_paths=paths,
        )
        if nxt.state == State.LOCAL_FIXING:
            nxt.reverify_origin, nxt.last_review_merge_allowed, nxt.csr_post_push_resolve = (
                ReverifyOrigin.MERGING_REBASE,
                False,
                None,
            )
        return nxt
    preserve = (
        preserve_review and bool(head_sha and head_sha.strip()) and rb.can_preserve_review(state)
    )
    nxt = _transition(
        state, State.REVERIFYING, "merge_behind_rebased", review_preserved=preserve or None
    )
    (
        nxt.reverify_origin,
        nxt.last_error_summary,
        nxt.last_review_merge_allowed,
        nxt.csr_post_push_resolve,
    ) = ReverifyOrigin.MERGING_REBASE, None, False, None
    nxt.head_sha, nxt.last_stage_tree_fp = (
        head_sha or state.head_sha,
        tree_fp or state.last_stage_tree_fp,
    )
    nxt.review_carryover_head_sha = head_sha if preserve else None
    return nxt


def on_merge_ci_pending(state: RunState, *, summary: str | None = None) -> RunState:
    nxt = _transition(state, State.CI_WAITING, "merge_ci_pending", expected=State.MERGING)
    nxt.last_error_summary = summary or None
    return nxt


def on_merged(state: RunState, *, merge_commit_sha: str | None = None) -> RunState:
    nxt = _transition(state, State.MERGED, "merged", merge_commit_sha=merge_commit_sha)
    nxt.escalation = None
    return nxt


def on_aborted(state: RunState, *, reason: str = "Aborted by user") -> RunState:
    return _transition(state, State.ABORTED, "aborted", reason=reason)
