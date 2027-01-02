"""L2 pure deterministic state machine for software-factory (zero IO / zero subprocess)."""

from __future__ import annotations

import copy

from factory import review_budget as rb
from factory import states
from factory.context_pack import validate_design_doc
from factory.machine_core import (
    _NEXT_SUBSTEP,
    _RESUME_NOTE_HINT,
    _SUCCESS_STATUSES,
    _apply_refs,
    _pause_for_human,
    _record,
    _require_state,
    _route_retry,
    _transition,
    escalate,
    validate_commit_message,
)
from factory.machine_post_pr import (
    on_aborted as on_aborted,
)
from factory.machine_post_pr import (
    on_ci_fix_done as on_ci_fix_done,
)
from factory.machine_post_pr import (
    on_ci_result as on_ci_result,
)
from factory.machine_post_pr import (
    on_local_fix_done as on_local_fix_done,
)
from factory.machine_post_pr import (
    on_merge_behind_rebased as on_merge_behind_rebased,
)
from factory.machine_post_pr import (
    on_merge_ci_pending as on_merge_ci_pending,
)
from factory.machine_post_pr import (
    on_merged as on_merged,
)
from factory.machine_post_pr import (
    on_pr_opened as on_pr_opened,
)
from factory.machine_post_pr import (
    on_resolve_done as on_resolve_done,
)
from factory.machine_post_pr import (
    on_reverify_done as on_reverify_done,
)
from factory.machine_post_pr import (
    on_review_done as on_review_done,
)
from factory.models import IntakeSpec, RepoConfig, RunState
from factory.states import PAUSED_STATES, ReverifyOrigin, State, VerifySubstep, assert_transition

__all__ = [
    "apply_resume",
    "begin_design",
    "escalate",
    "freeze_design",
    "on_aborted",
    "on_ci_fix_done",
    "on_ci_result",
    "on_implementing_done",
    "on_local_fix_done",
    "on_merge_behind_rebased",
    "on_merge_ci_pending",
    "on_merged",
    "on_pr_opened",
    "on_resolve_done",
    "on_reverify_done",
    "on_review_done",
    "on_verifying_step_done",
    "on_workspace_ready",
    "start_planning",
    "validate_commit_message",
]


def begin_design(state: RunState) -> RunState:
    """Transition INTAKE -> DESIGNING."""
    return _transition(state, State.DESIGNING, "begin_design", expected=State.INTAKE)


def freeze_design(
    state: RunState,
    intake: IntakeSpec,
    *,
    frozen_at: str,
    frozen_by: str = "human",
    design_text: str | None = None,
) -> RunState:
    """Freeze a non-empty approved design: DESIGNING -> DESIGN_FROZEN."""
    _require_state(state, State.DESIGNING, "freeze_design")
    intake.validate()
    if design_text is not None:
        validate_design_doc(design_text)
    if (
        not isinstance(frozen_at, str)
        or not frozen_at.strip()
        or not isinstance(frozen_by, str)
        or not frozen_by.strip()
    ):
        raise ValueError("frozen_at and frozen_by must be non-empty strings")
    nxt = _transition(
        state,
        State.DESIGN_FROZEN,
        "freeze_design",
        frozen_by=frozen_by.strip(),
        frozen_at=frozen_at.strip(),
    )
    nxt.updated_at = frozen_at.strip()
    return nxt


def on_workspace_ready(
    state: RunState,
    *,
    worktree_path: str,
    branch: str,
    created_worktree_by_factory: bool = True,
    base_branch: str | None = None,
    initial_tree_fp: str | None = None,
    intake: IntakeSpec | None = None,
) -> RunState:
    """Transition DESIGN_FROZEN or QUEUED (non-resume) -> WORKSPACE_READY once setup succeeds."""
    if state.state not in {State.DESIGN_FROZEN, State.QUEUED}:
        raise states.InvalidTransitionError(
            state.state,
            State.WORKSPACE_READY,
            "on_workspace_ready requires DESIGN_FROZEN or QUEUED",
        )
    if state.state == State.QUEUED and state.resume_target_state is not None:
        raise states.InvalidTransitionError(
            state.state, State.WORKSPACE_READY, "queued resume must use activate_queued_resume"
        )
    if intake is not None and not intake.design.frozen:
        raise ValueError("Cannot advance to WORKSPACE_READY while intake.design.frozen is False")
    if not worktree_path.strip() or not branch.strip():
        raise ValueError("worktree_path and branch must be non-empty")
    nxt = _transition(state, State.WORKSPACE_READY, "workspace_ready", branch=branch.strip())
    nxt.worktree_path, nxt.branch, nxt.created_worktree_by_factory = (
        worktree_path.strip(),
        branch.strip(),
        created_worktree_by_factory,
    )
    nxt.queued_at = nxt.queue_block_reason = None
    if base_branch and base_branch.strip():
        nxt.base_branch = base_branch.strip()
    if initial_tree_fp is not None:
        nxt.last_stage_tree_fp = initial_tree_fp
    return nxt


def start_planning(state: RunState) -> RunState:
    """Transition WORKSPACE_READY -> IMPLEMENTING directly (planning is delegated to Skills)."""
    return _transition(
        state, State.IMPLEMENTING, "fast_track_implementing", expected=State.WORKSPACE_READY
    )


def on_implementing_done(
    state: RunState,
    *,
    tree_fp: str,
    status: str = "completed",
    needs_human_reason: str | None = None,
    evidence_paths: list[str] | None = None,
    repo_cfg: RepoConfig | None = None,
    failure_summary: str | None = None,
    ui_touched: bool = False,
) -> RunState:
    """Advance IMPLEMENTING -> VERIFYING, retry within dev_fix_rounds, WAITING_HUMAN, or ESCALATED."""
    _require_state(state, State.IMPLEMENTING, "on_implementing_done")
    paths, norm = list(evidence_paths or []), status.strip().lower()
    if norm == "needs_human":
        return _pause_for_human(
            state,
            needs_human_reason or "IMPLEMENTING stage requested human decision",
            paths,
            _RESUME_NOTE_HINT,
        )
    if norm not in _SUCCESS_STATUSES:
        msg = failure_summary or f"IMPLEMENTING failed: {status!r}"
        if repo_cfg is not None:
            return _route_retry(
                state,
                repo_cfg,
                counter="dev_fix_rounds",
                max_attr="max_dev_fix_rounds",
                target=State.IMPLEMENTING,
                event="implementing_failed_retry",
                failure_summary=msg,
                tree_fp=tree_fp,
                evidence_paths=paths,
            )
        return escalate(state, "IMPLEMENTING_FAILED", msg, paths)
    if (
        state.budgets.dev_fix_rounds > 0
        and state.last_stage_tree_fp is not None
        and tree_fp == state.last_stage_tree_fp
    ):
        return escalate(state, "NO_PROGRESS", "IMPLEMENTING retry made no tree changes", paths)
    nxt = _transition(state, State.VERIFYING, "implementing_done")
    nxt.verify_substep = VerifySubstep.COMMIT_AND_VERIFY
    nxt.last_stage_tree_fp, nxt.last_error_summary, nxt.pending_human_decision = tree_fp, None, None
    return nxt


def on_verifying_step_done(
    state: RunState,
    *,
    substep: VerifySubstep,
    passed: bool,
    repo_cfg: RepoConfig,
    failure_summary: str | None = None,
    commit_message: str | None = None,
    fallback_title: str = "",
    head_sha: str | None = None,
    tree_sha: str | None = None,
    tree_fp: str | None = None,
    ui_evidence_required: bool = False,
    evidence_paths: list[str] | None = None,
    escalation_code: str | None = None,
    needs_human_reason: str | None = None,
) -> RunState:
    """Advance VERIFYING along its strict 3-substep sequence or route back to IMPLEMENTING."""
    _require_state(state, State.VERIFYING, "on_verifying_step_done")
    if state.verify_substep is not None and state.verify_substep != substep:
        raise ValueError(
            f"Verify substep mismatch: expected {state.verify_substep.value}, got {substep.value}"
        )
    paths = list(evidence_paths or [])
    if needs_human_reason is not None:
        return _pause_for_human(
            state,
            needs_human_reason or f"VERIFYING({substep.value}) requested human decision",
            paths,
            _RESUME_NOTE_HINT,
        )
    if not passed:
        if escalation_code:
            return escalate(
                state,
                escalation_code,
                failure_summary or f"VERIFYING({substep.value}) {escalation_code}",
                paths,
            )
        nxt = _route_retry(
            state,
            repo_cfg,
            counter="dev_fix_rounds",
            max_attr="max_dev_fix_rounds",
            target=State.IMPLEMENTING,
            event="verifying_failed",
            failure_summary=failure_summary or f"VERIFYING({substep.value}) failed",
            tree_fp=tree_fp,
            evidence_paths=paths,
            substep=substep.value,
        )
        if nxt.state == State.IMPLEMENTING:
            nxt.verify_substep = nxt.pending_human_decision = None
        return nxt

    nxt = copy.deepcopy(state)
    nxt.active_agent = None
    if substep == VerifySubstep.CAPTURE_AND_CHECK_UI:
        nxt.pending_human_decision = None
    if commit_message is not None:
        nxt.commit_message = validate_commit_message(
            commit_message, state.repo_name, fallback_title or state.repo_name
        )
    _apply_refs(nxt, head_sha=head_sha, tree_sha=tree_sha, tree_fp=tree_fp)

    next_sub = (
        (VerifySubstep.CAPTURE_AND_CHECK_UI if ui_evidence_required else VerifySubstep.GATES)
        if substep == VerifySubstep.COMMIT_AND_VERIFY
        else _NEXT_SUBSTEP[substep]
    )
    if next_sub is not None:
        nxt.verify_substep = next_sub
        return _record(
            nxt, state.state, State.VERIFYING, "verify_substep_done", substep=substep.value
        )

    assert_transition(state.state, State.PR_OPENING)
    nxt.state, nxt.verify_substep, nxt.last_error_summary, nxt.pending_human_decision = (
        State.PR_OPENING,
        None,
        None,
        None,
    )
    return _record(nxt, state.state, State.PR_OPENING, "verifying_passed")


def apply_resume(
    state: RunState,
    repo_cfg: RepoConfig,
    *,
    decision_note: str | None = None,
    decision_file: str | None = None,
    extra_rounds: int = 0,
    allow_ratchet_fp: str | None = None,
    reverify: bool = False,
    accept_review: bool = False,
) -> RunState:
    """Resume a WAITING_HUMAN or ESCALATED run according to Spec §6.6."""
    if state.state not in PAUSED_STATES:
        raise ValueError(f"Cannot resume run in non-paused state {state.state.value}")
    if extra_rounds < 0:
        raise ValueError(f"extra_rounds must be >= 0, got {extra_rounds}")
    if accept_review:
        accept_reason, sha, waived_fps = rb.validate_accept_review(
            state,
            decision_note=decision_note,
            decision_file=decision_file,
            extra_rounds=extra_rounds,
            reverify=reverify,
        )
        nxt = _transition(
            state,
            State.CI_WAITING,
            "resume",
            accept_review=True,
            accept_review_reason=accept_reason,
            head_sha=sha,
            waived_blocking_fps=waived_fps,
        )
        nxt.escalation = nxt.last_error_summary = nxt.csr_post_push_resolve = (
            nxt.pending_human_decision
        ) = None
        nxt.resume_target_state = nxt.queued_at = nxt.queue_block_reason = None
        nxt.last_review_merge_allowed = True
        return nxt
    if state.escalation is None and not reverify:
        raise ValueError("Paused run is missing escalation.paused_from_state")

    esc = state.escalation
    osc_resume = not reverify and rb.is_review_oscillation_pause(state)
    if reverify:
        if state.active_agent or state.pending_dispatch:
            raise ValueError("Cannot --reverify with an unfinished dispatch")
        missing_ws = not (
            state.worktree_path
            and state.worktree_path.strip()
            and state.branch
            and state.branch.strip()
        )
        src_state = (
            state.resume_target_state
            if (
                esc is not None
                and esc.paused_from_state == State.QUEUED
                and state.resume_target_state is not None
            )
            else (esc.paused_from_state if esc is not None else None)
        )
        if missing_ws or src_state in {
            State.INTAKE,
            State.DESIGNING,
            State.DESIGN_FROZEN,
            State.QUEUED,
            State.WORKSPACE_READY,
        }:
            raise ValueError(
                "Cannot resume with --reverify before workspace initialization completes (worktree_path and branch required)"
            )
        target = State.REVERIFYING if state.pr_number is not None else State.VERIFYING
    elif osc_resume:
        target = State.RESOLVING
    else:
        raw_target = esc.paused_from_state if esc else State.REVERIFYING
        if raw_target == State.QUEUED and state.resume_target_state is not None:
            raw_target = state.resume_target_state
        if raw_target is None:
            raise ValueError("Paused run is missing target resume state")
        target = raw_target
    if not state.dispatch_matches(target):
        raise ValueError("Resume conflicts with unfinished dispatch")
    granted_key, granted_rounds = None, 0
    if osc_resume:
        if extra_rounds > 0:
            granted_key, granted_rounds = "review_rounds", extra_rounds
        eff_limit = (
            rb.effective_budget_limit(state, repo_cfg, "review_rounds", "max_review_rounds")
            + granted_rounds
        )
        if state.budgets.review_rounds >= eff_limit:
            raise ValueError(
                f"review_rounds budget exhausted ({state.budgets.review_rounds}/{eff_limit}); pass --extra-rounds or --accept-review"
            )
    elif state.state == State.ESCALATED and esc is not None:
        if esc.code == "BUDGET_EXHAUSTED":
            granted_key, granted_rounds = (
                rb.infer_budget_key(state, esc, target=target),
                (extra_rounds if extra_rounds > 0 else 1),
            )
        elif extra_rounds > 0:
            granted_key, granted_rounds = (
                rb.infer_budget_key(state, esc, target=target),
                extra_rounds,
            )

    nxt = _transition(
        state,
        target,
        "resume",
        extra_budget_key=granted_key,
        extra_rounds=granted_rounds if granted_rounds > 0 else None,
        reverify=reverify or None,
        review_rounds=(state.budgets.review_rounds + 1) if osc_resume else None,
        blocking_details=rb.compact_blocking_details(state.last_review_blocking_details)
        if osc_resume
        else None,
    )
    nxt.escalation = None
    if reverify and nxt.ui_checkpoint:
        nxt.ui_checkpoint["closed"] = True
    if target != State.QUEUED:
        nxt.resume_target_state = nxt.queued_at = nxt.queue_block_reason = None
    if allow_ratchet_fp is not None:
        if not allow_ratchet_fp.strip():
            raise ValueError("allow_ratchet_fp must be non-empty when provided")
        nxt.allowed_ratchet_fingerprint = allow_ratchet_fp.strip()
    parts = [p for p in [decision_note.strip() if decision_note else ""] if p]
    if decision_file and decision_file.strip():
        parts.append(f"decision_file: {decision_file.strip()}")
    if parts:
        nxt.pending_human_decision = "\n".join(parts)
    if osc_resume:
        nxt.budgets.review_rounds, nxt.budgets.local_fix_rounds = state.budgets.review_rounds + 1, 0
    if target == State.REVERIFYING:
        if (
            reverify
            and esc is not None
            and (esc.paused_from_state == State.MERGING or esc.code == "MERGE_CONFLICT")
        ):
            nxt.reverify_origin = ReverifyOrigin.MERGING_REBASE
        else:
            nxt.reverify_origin = state.reverify_origin or ReverifyOrigin.RESOLVING
    elif target == State.VERIFYING:
        nxt.verify_substep = (
            VerifySubstep.COMMIT_AND_VERIFY
            if reverify
            else (nxt.verify_substep or VerifySubstep.COMMIT_AND_VERIFY)
        )
    if granted_key is not None and granted_rounds > 0:
        setattr(
            nxt.extra_budgets, granted_key, getattr(nxt.extra_budgets, granted_key) + granted_rounds
        )
    if state.state == State.ESCALATED and target == State.REVIEWING:
        nxt.last_review_head_sha, nxt.last_review_blocking_fps, nxt.last_review_blocking_details = (
            None,
            [],
            [],
        )
    return nxt
