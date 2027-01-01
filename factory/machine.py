"""L2 pure deterministic state machine for software-factory (zero IO / zero subprocess)."""

from __future__ import annotations

import copy
import re
from typing import Any

from factory import models, states
from factory import review_budget as rb
from factory.context_pack import validate_design_doc
from factory.models import CIStatus, EscalationInfo, IntakeSpec, RepoConfig, RunState
from factory.states import PAUSED_STATES, ReverifyOrigin, State, VerifySubstep, assert_transition

_CONVENTIONAL_RE = re.compile(r"^(feat|fix|refactor|docs|test|chore|perf|ci|build|style)(?:\(([a-z0-9._/-]+)\))?!?: .+$")
_PROCESS_PREFIX_RE = re.compile(r"^(?:(?:wip|tmp|temp)(?=$|[:\s(-])|(?:fixup!|squash!|amend!)(?=$|\s))", re.I)
_MERGE_SUBJECT_RE = re.compile(r"^Merge\s+(?:branch|remote-tracking branch|pull request)\b", re.I)
_SCOPE_CLEAN_RE = re.compile(r"[^a-z0-9._/-]+")
_SUCCESS_STATUSES: frozenset[str] = frozenset({"completed", "ok", "passed"})
_RESUME_EXTRA_HINT = ["Run factory.cli resume --extra-rounds 1 --detach"]
_RESUME_NOTE_HINT = ["Run factory.cli resume --note '<instruction>' --detach"]
_NEXT_SUBSTEP: dict[VerifySubstep, VerifySubstep | None] = {VerifySubstep.CAPTURE_AND_CHECK_UI: VerifySubstep.GATES, VerifySubstep.GATES: None}


def _record(nxt: RunState, src: State, dst: State, event: str, **extra: Any) -> RunState:
    entry: dict[str, Any] = {"from": src.value, "to": dst.value, "event": event}
    entry.update({k: v for k, v in extra.items() if v is not None})
    nxt.history.append(entry)
    return nxt


def _require_state(state: RunState, expected: State, fn_name: str) -> None:
    if state.state != expected:
        raise states.InvalidTransitionError(state.state, expected, f"{fn_name} requires {expected.value}")


def _transition(state: RunState, dst: State, event: str, *, expected: State | None = None, keep_pending_compensation: bool = False, **extra: Any) -> RunState:
    if expected is not None:
        _require_state(state, expected, event)
    assert_transition(state.state, dst)
    nxt = copy.deepcopy(state)
    nxt.review_carryover_head_sha = None
    nxt.state = dst
    code = str(extra.get("code", ""))
    uncertain = state.pending_dispatch or code.startswith("PASEO_") or code in {"WORKER_CRASHED", "WORKER_DEAD", "RUNTIME_ERROR", "RUNNER_UNAVAILABLE"}
    if event != "resume" and not (dst == State.ESCALATED and uncertain):
        nxt.active_agent = None
    if nxt.ui_checkpoint and dst in {State.LOCAL_FIXING, State.CI_FIXING, State.IMPLEMENTING}:
        nxt.ui_checkpoint.update(closed=True, phase="closed")
    if not keep_pending_compensation:
        rb.clear_pending_conflict_compensation(nxt)
    return _record(nxt, state.state, dst, event, **extra)


def _apply_refs(nxt: RunState, *, head_sha: str | None = None, tree_sha: str | None = None, tree_fp: str | None = None) -> None:
    if head_sha is not None:
        nxt.head_sha = nxt.last_verified_head_sha = head_sha
    if tree_sha is not None:
        nxt.last_verified_tree_sha = tree_sha
    if tree_fp is not None:
        nxt.last_stage_tree_fp = tree_fp


def _pause_for_human(state: RunState, reason: str, evidence_paths: list[str], actions: list[str], **record_extra: Any) -> RunState:
    keep = state.state in {State.REVERIFYING, State.LOCAL_FIXING} and state.reverify_origin == ReverifyOrigin.MERGING_REBASE
    nxt = _transition(state, State.WAITING_HUMAN, "waiting_human", keep_pending_compensation=keep, reason=reason, **record_extra)
    nxt.escalation = EscalationInfo(code="NEEDS_HUMAN", reason=reason, paused_from_state=state.state, evidence_paths=list(evidence_paths), suggested_actions=list(actions))
    return nxt


def _route_retry(state: RunState, repo_cfg: RepoConfig, *, counter: str, max_attr: str, target: State, event: str, failure_summary: str, tree_fp: str | None = None, evidence_paths: list[str] | None = None, keep_pending_compensation: bool = False, **record_extra: Any) -> RunState:
    used, limit = int(getattr(state.budgets, counter)), rb.effective_budget_limit(state, repo_cfg, counter, max_attr)
    if used >= limit:
        return escalate(state, "BUDGET_EXHAUSTED", f"{counter} budget exhausted ({used}/{limit}): {failure_summary}", list(evidence_paths or []), suggested_actions=_RESUME_EXTRA_HINT)
    nxt = _transition(state, target, event, keep_pending_compensation=keep_pending_compensation, **{counter: used + 1, **record_extra})
    setattr(nxt.budgets, counter, used + 1)
    nxt.last_error_summary = failure_summary
    if tree_fp is not None:
        nxt.last_stage_tree_fp = tree_fp
    return nxt


def _finish_fix(state: RunState, *, expected: State, origin: ReverifyOrigin, tree_fp: str, status: str, fail_code: str, event: str, needs_human_reason: str | None, evidence_paths: list[str] | None) -> RunState:
    _require_state(state, expected, event)
    paths, norm = list(evidence_paths or []), status.strip().lower()
    if norm == "needs_human":
        return _pause_for_human(state, needs_human_reason or f"{expected.value} stage requested human decision", paths, _RESUME_NOTE_HINT)
    if norm not in _SUCCESS_STATUSES:
        return escalate(state, fail_code, f"{expected.value} failed: {status!r}", paths)
    if state.last_stage_tree_fp is not None and tree_fp == state.last_stage_tree_fp:
        return escalate(state, "NO_PROGRESS", f"{expected.value} made no working-tree changes", paths)
    nxt = _transition(state, State.REVERIFYING, event, keep_pending_compensation=(origin == ReverifyOrigin.MERGING_REBASE))
    nxt.reverify_origin, nxt.last_stage_tree_fp = origin, tree_fp
    nxt.last_error_summary = nxt.pending_human_decision = None
    return nxt


def validate_commit_message(msg: str | None, fallback_scope: str, fallback_title: str) -> str:
    """Return a valid single-line conventional commit subject, falling back deterministically."""
    if isinstance(msg, str):
        first = next((ln.strip() for ln in msg.splitlines() if ln.strip()), "")
        if first and not _PROCESS_PREFIX_RE.match(first) and not _MERGE_SUBJECT_RE.match(first) and _CONVENTIONAL_RE.match(first):
            return first[:120].rstrip()
    scope = _SCOPE_CLEAN_RE.sub("-", fallback_scope.strip().lower()).strip("-") or "factory"
    title = (" ".join(fallback_title.strip().split()) or "deliver change")[:96].rstrip()
    return f"feat({scope}): {title}"


def begin_design(state: RunState) -> RunState:
    """Transition INTAKE -> DESIGNING."""
    return _transition(state, State.DESIGNING, "begin_design", expected=State.INTAKE)


def freeze_design(state: RunState, intake: IntakeSpec, *, frozen_at: str, frozen_by: str = "human", design_text: str | None = None) -> RunState:
    """Freeze a non-empty approved design: DESIGNING -> DESIGN_FROZEN."""
    _require_state(state, State.DESIGNING, "freeze_design")
    intake.validate()
    if design_text is not None:
        validate_design_doc(design_text)
    if not isinstance(frozen_at, str) or not frozen_at.strip() or not isinstance(frozen_by, str) or not frozen_by.strip():
        raise ValueError("frozen_at and frozen_by must be non-empty strings")
    nxt = _transition(state, State.DESIGN_FROZEN, "freeze_design", frozen_by=frozen_by.strip(), frozen_at=frozen_at.strip())
    nxt.updated_at = frozen_at.strip()
    return nxt


def on_workspace_ready(state: RunState, *, worktree_path: str, branch: str, created_worktree_by_factory: bool = True, base_branch: str | None = None, initial_tree_fp: str | None = None, intake: IntakeSpec | None = None) -> RunState:
    """Transition DESIGN_FROZEN or QUEUED (non-resume) -> WORKSPACE_READY once setup succeeds."""
    if state.state not in {State.DESIGN_FROZEN, State.QUEUED}:
        raise states.InvalidTransitionError(state.state, State.WORKSPACE_READY, "on_workspace_ready requires DESIGN_FROZEN or QUEUED")
    if state.state == State.QUEUED and state.resume_target_state is not None:
        raise states.InvalidTransitionError(state.state, State.WORKSPACE_READY, "queued resume must use activate_queued_resume")
    if intake is not None and not intake.design.frozen:
        raise ValueError("Cannot advance to WORKSPACE_READY while intake.design.frozen is False")
    if not worktree_path.strip() or not branch.strip():
        raise ValueError("worktree_path and branch must be non-empty")
    nxt = _transition(state, State.WORKSPACE_READY, "workspace_ready", branch=branch.strip())
    nxt.worktree_path, nxt.branch, nxt.created_worktree_by_factory = worktree_path.strip(), branch.strip(), created_worktree_by_factory
    nxt.queued_at = nxt.queue_block_reason = None
    if base_branch and base_branch.strip():
        nxt.base_branch = base_branch.strip()
    if initial_tree_fp is not None:
        nxt.last_stage_tree_fp = initial_tree_fp
    return nxt


def start_planning(state: RunState) -> RunState:
    """Transition WORKSPACE_READY -> IMPLEMENTING directly (planning is delegated to Skills)."""
    return _transition(state, State.IMPLEMENTING, "fast_track_implementing", expected=State.WORKSPACE_READY)


def escalate(state: RunState, code: str, reason: str, evidence_paths: list[str], *, suggested_actions: list[str] | None = None, conflict_source: str | None = None, conflict_head_sha: str | None = None) -> RunState:
    """Transition any active state -> ESCALATED while recording paused_from_state."""
    armed = rb.arm_conflict_review_compensation(state, source=conflict_source or "merging_conflict", head_sha=conflict_head_sha) if (state.state == State.MERGING and code == "MERGE_CONFLICT") else None
    keep_pending = state.reverify_origin == ReverifyOrigin.MERGING_REBASE and (state.state in {State.REVERIFYING, State.LOCAL_FIXING} or (state.state == State.QUEUED and state.resume_target_state == State.REVERIFYING))
    extra: dict[str, Any] = {"code": code}
    if armed is not None:
        extra.update(conflict_compensation_armed=True, conflict_compensation_source=armed.source, invalidated_review_head_sha=armed.invalidated_head_sha)
    nxt = _transition(state, State.ESCALATED, "escalate", keep_pending_compensation=keep_pending, **extra)
    if not keep_pending:
        nxt.pending_conflict_review_compensation = armed
    nxt.escalation = EscalationInfo(code=code, reason=reason, paused_from_state=state.state, evidence_paths=list(evidence_paths), suggested_actions=list(suggested_actions or []))
    nxt.last_error_summary = reason
    return nxt


def on_implementing_done(state: RunState, *, tree_fp: str, status: str = "completed", needs_human_reason: str | None = None, evidence_paths: list[str] | None = None, repo_cfg: RepoConfig | None = None, failure_summary: str | None = None, ui_touched: bool = False) -> RunState:
    """Advance IMPLEMENTING -> VERIFYING, retry within dev_fix_rounds, WAITING_HUMAN, or ESCALATED."""
    _require_state(state, State.IMPLEMENTING, "on_implementing_done")
    paths, norm = list(evidence_paths or []), status.strip().lower()
    if norm == "needs_human":
        return _pause_for_human(state, needs_human_reason or "IMPLEMENTING stage requested human decision", paths, _RESUME_NOTE_HINT)
    if norm not in _SUCCESS_STATUSES:
        msg = failure_summary or f"IMPLEMENTING failed: {status!r}"
        if repo_cfg is not None:
            return _route_retry(state, repo_cfg, counter="dev_fix_rounds", max_attr="max_dev_fix_rounds", target=State.IMPLEMENTING, event="implementing_failed_retry", failure_summary=msg, tree_fp=tree_fp, evidence_paths=paths)
        return escalate(state, "IMPLEMENTING_FAILED", msg, paths)
    if state.budgets.dev_fix_rounds > 0 and state.last_stage_tree_fp is not None and tree_fp == state.last_stage_tree_fp:
        return escalate(state, "NO_PROGRESS", "IMPLEMENTING retry made no tree changes", paths)
    nxt = _transition(state, State.VERIFYING, "implementing_done")
    nxt.verify_substep = VerifySubstep.COMMIT_AND_VERIFY
    nxt.last_stage_tree_fp, nxt.last_error_summary, nxt.pending_human_decision = tree_fp, None, None
    return nxt


def on_verifying_step_done(
    state: RunState, *, substep: VerifySubstep, passed: bool, repo_cfg: RepoConfig,
    failure_summary: str | None = None, commit_message: str | None = None, fallback_title: str = "",
    head_sha: str | None = None, tree_sha: str | None = None, tree_fp: str | None = None,
    ui_evidence_required: bool = False, evidence_paths: list[str] | None = None,
    escalation_code: str | None = None, needs_human_reason: str | None = None,
) -> RunState:
    """Advance VERIFYING along its strict 3-substep sequence or route back to IMPLEMENTING."""
    _require_state(state, State.VERIFYING, "on_verifying_step_done")
    if state.verify_substep is not None and state.verify_substep != substep:
        raise ValueError(f"Verify substep mismatch: expected {state.verify_substep.value}, got {substep.value}")
    paths = list(evidence_paths or [])
    if needs_human_reason is not None:
        return _pause_for_human(state, needs_human_reason or f"VERIFYING({substep.value}) requested human decision", paths, _RESUME_NOTE_HINT)
    if not passed:
        if escalation_code:
            return escalate(state, escalation_code, failure_summary or f"VERIFYING({substep.value}) {escalation_code}", paths)
        nxt = _route_retry(state, repo_cfg, counter="dev_fix_rounds", max_attr="max_dev_fix_rounds", target=State.IMPLEMENTING, event="verifying_failed", failure_summary=failure_summary or f"VERIFYING({substep.value}) failed", tree_fp=tree_fp, evidence_paths=paths, substep=substep.value)
        if nxt.state == State.IMPLEMENTING:
            nxt.verify_substep = nxt.pending_human_decision = None
        return nxt

    nxt = copy.deepcopy(state)
    nxt.active_agent = None
    if substep == VerifySubstep.CAPTURE_AND_CHECK_UI:
        nxt.pending_human_decision = None
    if commit_message is not None:
        nxt.commit_message = validate_commit_message(commit_message, state.repo_name, fallback_title or state.repo_name)
    _apply_refs(nxt, head_sha=head_sha, tree_sha=tree_sha, tree_fp=tree_fp)

    next_sub = (VerifySubstep.CAPTURE_AND_CHECK_UI if ui_evidence_required else VerifySubstep.GATES) if substep == VerifySubstep.COMMIT_AND_VERIFY else _NEXT_SUBSTEP[substep]
    if next_sub is not None:
        nxt.verify_substep = next_sub
        return _record(nxt, state.state, State.VERIFYING, "verify_substep_done", substep=substep.value)

    assert_transition(state.state, State.PR_OPENING)
    nxt.state, nxt.verify_substep, nxt.last_error_summary, nxt.pending_human_decision = State.PR_OPENING, None, None, None
    return _record(nxt, state.state, State.PR_OPENING, "verifying_passed")


def on_pr_opened(state: RunState, *, pr_number: int, pr_url: str, head_sha: str, ui_evidence_gist_id: str | None = None) -> RunState:
    _require_state(state, State.PR_OPENING, "on_pr_opened")
    if pr_number <= 0 or not pr_url.strip() or not head_sha.strip():
        raise ValueError("pr_number (>0), pr_url, and head_sha are required")
    nxt = _transition(state, State.REVIEWING, "pr_opened", pr_number=pr_number)
    nxt.pr_number, nxt.pr_url, nxt.head_sha = pr_number, pr_url.strip(), head_sha.strip()
    nxt.pending_ui_pr_number = None
    if ui_evidence_gist_id is not None:
        nxt.ui_evidence_gist_id = ui_evidence_gist_id
    return nxt


def on_review_done(state: RunState, outcome: models.CSRReviewOutcome | None, repo_cfg: RepoConfig, *, evidence_paths: list[str] | None = None, needs_human_reason: str | None = None) -> RunState:
    """Advance REVIEWING -> CI_WAITING (pass), WAITING_HUMAN, or RESOLVING / ESCALATED (fail)."""
    _require_state(state, State.REVIEWING, "on_review_done")
    paths = list(evidence_paths or [])
    if needs_human_reason is not None or outcome is None:
        return _pause_for_human(state, needs_human_reason or "REVIEWING stage requested human decision", paths, _RESUME_NOTE_HINT)
    sha = outcome.head_sha.strip()
    if state.head_sha and sha != state.head_sha.strip():
        raise ValueError(f"CSR review head_sha mismatch: state={state.head_sha!r}, outcome={sha!r}")
    if outcome.final_json_path and outcome.final_json_path not in paths:
        paths.append(outcome.final_json_path)

    fps, details = sorted(set(outcome.open_blocking_fps)), ([] if outcome.merge_allowed else (rb.normalize_blocking_details(outcome.open_blocking_fps, outcome.open_blocking_details, expected_count=outcome.blocking_count) or []))
    if outcome.merge_allowed:
        # Passing review NEVER checks or increments review_rounds (post-CI/rebase re-review safe).
        nxt = _transition(state, State.CI_WAITING, "review_passed", score=outcome.score)
        rb.sync_review_snapshot(nxt, head_sha=sha, fps=fps, details=details, merge_allowed=True)
        nxt.last_error_summary = nxt.csr_post_push_resolve = nxt.pending_human_decision = None
        return nxt

    if state.last_review_head_sha is not None and sha == state.last_review_head_sha and fps and fps == state.last_review_blocking_fps:
        esc = escalate(state, "NO_PROGRESS", "Consecutive CSR reviews produced identical (head_sha, open_blocking_fps)", paths)
        rb.sync_review_snapshot(esc, head_sha=sha, fps=fps, details=details, merge_allowed=False)
        return esc

    if (osc := rb.detect_review_oscillation(state, outcome)) is not None:
        paused = _pause_for_human(state, osc[0], paths, osc[1], review_oscillation=True)
        rb.sync_review_snapshot(paused, head_sha=sha, fps=fps, details=details, merge_allowed=False)
        return paused

    max_reviews = rb.effective_budget_limit(state, repo_cfg, "review_rounds", "max_review_rounds")
    if state.budgets.review_rounds >= max_reviews:
        esc = escalate(state, "BUDGET_EXHAUSTED", f"review_rounds budget exhausted ({state.budgets.review_rounds}/{max_reviews})", paths, suggested_actions=_RESUME_EXTRA_HINT)
        rb.sync_review_snapshot(esc, head_sha=sha, fps=fps, details=details, merge_allowed=False)
        return esc

    nxt = _transition(state, State.RESOLVING, "review_failed", review_rounds=state.budgets.review_rounds + 1, blocking_count=outcome.blocking_count, blocking_details=rb.compact_blocking_details(details))
    nxt.budgets.review_rounds, nxt.budgets.local_fix_rounds = state.budgets.review_rounds + 1, 0
    rb.sync_review_snapshot(nxt, head_sha=sha, fps=fps, details=details, merge_allowed=False)
    nxt.csr_post_push_resolve = nxt.pending_human_decision = None
    return nxt


def on_resolve_done(state: RunState, outcome: models.CSRResolveOutcome, tree_fp: str, repo_cfg: RepoConfig, *, evidence_paths: list[str] | None = None) -> RunState:
    """Advance RESOLVING -> REVERIFYING, REVIEWING (dismissed_only), WAITING_HUMAN, or ESCALATED."""
    _require_state(state, State.RESOLVING, "on_resolve_done")
    paths = list(evidence_paths or [])
    if outcome.triage_report_path and outcome.triage_report_path not in paths:
        paths.append(outcome.triage_report_path)

    status = outcome.status.strip().lower()
    if status == "needs_human":
        return _pause_for_human(state, outcome.summary or "CSR resolve requires human triage confirmation", paths, ["Run factory.cli resume --decision-file <path> or --note '<instruction>' --detach"])
    if status == "no_actionable_changes":
        return escalate(state, "NO_PROGRESS", outcome.summary or "CSR resolve had no_actionable_changes", paths)
    if status == "dismissed_only":
        if outcome.modified_working_tree:
            raise ValueError("dismissed_only outcome cannot have modified_working_tree=True")
        nxt = _transition(state, State.REVIEWING, "resolve_dismissed_only")
        nxt.csr_post_push_resolve, nxt.pending_human_decision = outcome.csr_post_push_resolve, None
        return nxt
    if status == "resolved":
        if not outcome.modified_working_tree or (state.last_stage_tree_fp is not None and tree_fp == state.last_stage_tree_fp):
            return escalate(state, "NO_PROGRESS", "RESOLVING(status=resolved) made no working-tree changes", paths)
        nxt = _transition(state, State.REVERIFYING, "resolve_applied")
        nxt.reverify_origin, nxt.last_stage_tree_fp = ReverifyOrigin.RESOLVING, tree_fp
        nxt.csr_post_push_resolve, nxt.pending_human_decision, nxt.last_error_summary = outcome.csr_post_push_resolve, None, None
        return nxt
    raise ValueError(f"Unsupported CSRResolveOutcome.status: {outcome.status!r}")


def on_local_fix_done(state: RunState, *, tree_fp: str, status: str = "completed", needs_human_reason: str | None = None, evidence_paths: list[str] | None = None) -> RunState:
    """Advance LOCAL_FIXING -> REVERIFYING, WAITING_HUMAN, or ESCALATED."""
    origin = ReverifyOrigin.MERGING_REBASE if state.reverify_origin == ReverifyOrigin.MERGING_REBASE else ReverifyOrigin.RESOLVING
    return _finish_fix(state, expected=State.LOCAL_FIXING, origin=origin, tree_fp=tree_fp, status=status, fail_code="LOCAL_FIX_FAILED", event="local_fix_done", needs_human_reason=needs_human_reason, evidence_paths=evidence_paths)


def on_reverify_done(
    state: RunState, *, passed: bool, repo_cfg: RepoConfig, head_sha: str | None = None,
    tree_sha: str | None = None, tree_fp: str | None = None, failure_summary: str | None = None,
    evidence_paths: list[str] | None = None, escalation_code: str | None = None, needs_human_reason: str | None = None,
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
        nxt = _transition(state, State.CI_WAITING if carry else State.REVIEWING, "reverify_passed", keep_pending_compensation=True)
        if nxt.ui_checkpoint:
            nxt.ui_checkpoint["closed"] = True
        _, comp_extra = rb.settle_conflict_review_compensation(nxt, repo_cfg=repo_cfg, new_head_sha=head_sha)
        nxt.history[-1].update(comp_extra)
        if carry:
            nxt.history[-1].update(review_carried_over=True, review_source_head_sha=state.last_review_head_sha, head_sha=head_sha)
            nxt.last_review_head_sha, nxt.last_review_merge_allowed = head_sha, True
        elif state.reverify_origin == ReverifyOrigin.MERGING_REBASE or (head_sha and head_sha.strip() != (nxt.last_review_head_sha or "").strip()):
            nxt.last_review_merge_allowed = False
        nxt.reverify_origin = nxt.csr_post_push_resolve = nxt.last_error_summary = None
        _apply_refs(nxt, head_sha=head_sha, tree_sha=tree_sha, tree_fp=tree_fp)
        return nxt
    if escalation_code:
        return escalate(state, escalation_code, failure_summary or f"REVERIFYING {escalation_code}", paths)
    if state.reverify_origin in {ReverifyOrigin.MERGING_REBASE, ReverifyOrigin.RESOLVING}:
        keep = state.reverify_origin == ReverifyOrigin.MERGING_REBASE
        nxt = _route_retry(state, repo_cfg, counter="local_fix_rounds", max_attr="max_local_fix_rounds", target=State.LOCAL_FIXING, event="reverify_failed_to_local_fix", failure_summary=failure_summary or f"REVERIFYING failed after {state.reverify_origin.value}", tree_fp=tree_fp, evidence_paths=paths, keep_pending_compensation=keep)
        if keep and nxt.state == State.LOCAL_FIXING:
            nxt.reverify_origin = ReverifyOrigin.MERGING_REBASE
        return nxt
    return _route_retry(state, repo_cfg, counter="ci_fix_rounds", max_attr="max_ci_fix_rounds", target=State.CI_FIXING, event="reverify_failed_to_ci_fix", failure_summary=failure_summary or "REVERIFYING failed after CI_FIXING", tree_fp=tree_fp, evidence_paths=paths)


def on_ci_result(state: RunState, *, ci_status: CIStatus, repo_cfg: RepoConfig, tree_fp: str | None = None, evidence_paths: list[str] | None = None) -> RunState:
    """Advance CI_WAITING -> MERGING (success), CI_WAITING (pending), or CI_FIXING / ESCALATED."""
    _require_state(state, State.CI_WAITING, "on_ci_result")
    if state.head_sha and ci_status.head_sha.strip() != state.head_sha.strip():
        raise ValueError(f"CIStatus head_sha mismatch: state={state.head_sha!r}, ci={ci_status.head_sha!r}")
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
        return _route_retry(state, repo_cfg, counter="ci_fix_rounds", max_attr="max_ci_fix_rounds", target=State.CI_FIXING, event="ci_failed", failure_summary=ci_status.summary or "Required CI checks failed", tree_fp=tree_fp, evidence_paths=paths)
    raise ValueError(f"Unsupported CIStatus.state: {ci_status.state!r}")


def on_ci_fix_done(state: RunState, *, tree_fp: str, status: str = "completed", needs_human_reason: str | None = None, evidence_paths: list[str] | None = None) -> RunState:
    """Advance CI_FIXING -> REVERIFYING(origin=CI_FIXING), WAITING_HUMAN, or ESCALATED."""
    return _finish_fix(state, expected=State.CI_FIXING, origin=ReverifyOrigin.CI_FIXING, tree_fp=tree_fp, status=status, fail_code="CI_FIX_FAILED", event="ci_fix_done", needs_human_reason=needs_human_reason, evidence_paths=evidence_paths)


def on_merge_behind_rebased(
    state: RunState, *, repo_cfg: RepoConfig, head_sha: str | None = None,
    tree_fp: str | None = None, conflict: bool = False, preserve_review: bool = False,
    failure_summary: str | None = None, evidence_paths: list[str] | None = None,
) -> RunState:
    if state.state not in {State.MERGING, State.REVIEWING}:
        raise states.InvalidTransitionError(state.state, State.LOCAL_FIXING if conflict else State.REVERIFYING, "Rebase requires MERGING or REVIEWING")
    paths = list(evidence_paths or [])
    if conflict:
        armed = rb.arm_conflict_review_compensation(state, source="merging_rebase_conflict")
        nxt = _route_retry(state, repo_cfg, counter="local_fix_rounds", max_attr="max_local_fix_rounds", target=State.LOCAL_FIXING, event="merge_conflict_to_local_fix", failure_summary=failure_summary or "Rebase onto base branch had conflicts", tree_fp=tree_fp, evidence_paths=paths)
        if armed is not None:
            nxt.pending_conflict_review_compensation = armed
        if nxt.state == State.LOCAL_FIXING:
            nxt.reverify_origin, nxt.last_review_merge_allowed, nxt.csr_post_push_resolve = ReverifyOrigin.MERGING_REBASE, False, None
        return nxt
    preserve = preserve_review and bool(head_sha and head_sha.strip()) and rb.can_preserve_review(state)
    nxt = _transition(state, State.REVERIFYING, "merge_behind_rebased", review_preserved=preserve or None)
    nxt.reverify_origin, nxt.last_error_summary, nxt.last_review_merge_allowed, nxt.csr_post_push_resolve = ReverifyOrigin.MERGING_REBASE, None, False, None
    nxt.head_sha, nxt.last_stage_tree_fp = head_sha or state.head_sha, tree_fp or state.last_stage_tree_fp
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


def apply_resume(
    state: RunState, repo_cfg: RepoConfig, *, decision_note: str | None = None,
    decision_file: str | None = None, extra_rounds: int = 0,
    allow_ratchet_fp: str | None = None, reverify: bool = False,
    accept_review: bool = False,
) -> RunState:
    """Resume a WAITING_HUMAN or ESCALATED run according to Spec §6.6."""
    if state.state not in PAUSED_STATES:
        raise ValueError(f"Cannot resume run in non-paused state {state.state.value}")
    if extra_rounds < 0:
        raise ValueError(f"extra_rounds must be >= 0, got {extra_rounds}")
    if accept_review:
        accept_reason, sha, waived_fps = rb.validate_accept_review(state, decision_note=decision_note, decision_file=decision_file, extra_rounds=extra_rounds, reverify=reverify)
        nxt = _transition(state, State.CI_WAITING, "resume", accept_review=True, accept_review_reason=accept_reason, head_sha=sha, waived_blocking_fps=waived_fps)
        nxt.escalation = nxt.last_error_summary = nxt.csr_post_push_resolve = nxt.pending_human_decision = None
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
        missing_ws = not (state.worktree_path and state.worktree_path.strip() and state.branch and state.branch.strip())
        src_state = state.resume_target_state if (esc is not None and esc.paused_from_state == State.QUEUED and state.resume_target_state is not None) else (esc.paused_from_state if esc is not None else None)
        if missing_ws or src_state in {State.INTAKE, State.DESIGNING, State.DESIGN_FROZEN, State.QUEUED, State.WORKSPACE_READY}:
            raise ValueError("Cannot resume with --reverify before workspace initialization completes (worktree_path and branch required)")
        target = State.REVERIFYING if state.pr_number is not None else State.VERIFYING
    elif osc_resume:
        target = State.RESOLVING
    else:
        target = esc.paused_from_state if esc else State.REVERIFYING
        if target == State.QUEUED and state.resume_target_state is not None:
            target = state.resume_target_state
    if not state.dispatch_matches(target):
        raise ValueError("Resume conflicts with unfinished dispatch")
    granted_key, granted_rounds = None, 0
    if osc_resume:
        if extra_rounds > 0:
            granted_key, granted_rounds = "review_rounds", extra_rounds
        eff_limit = rb.effective_budget_limit(state, repo_cfg, "review_rounds", "max_review_rounds") + granted_rounds
        if state.budgets.review_rounds >= eff_limit:
            raise ValueError(f"review_rounds budget exhausted ({state.budgets.review_rounds}/{eff_limit}); pass --extra-rounds or --accept-review")
    elif state.state == State.ESCALATED and esc is not None:
        if esc.code == "BUDGET_EXHAUSTED":
            granted_key, granted_rounds = rb.infer_budget_key(state, esc, target=target), (extra_rounds if extra_rounds > 0 else 1)
        elif extra_rounds > 0:
            granted_key, granted_rounds = rb.infer_budget_key(state, esc, target=target), extra_rounds

    keep_comp = target == State.REVERIFYING or (target == State.LOCAL_FIXING and state.reverify_origin == ReverifyOrigin.MERGING_REBASE)
    nxt = _transition(state, target, "resume", keep_pending_compensation=keep_comp, extra_budget_key=granted_key, extra_rounds=granted_rounds if granted_rounds > 0 else None, reverify=reverify or None, review_rounds=(state.budgets.review_rounds + 1) if osc_resume else None, blocking_details=rb.compact_blocking_details(state.last_review_blocking_details) if osc_resume else None)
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
        if reverify and esc is not None and (esc.paused_from_state == State.MERGING or esc.code == "MERGE_CONFLICT"):
            nxt.reverify_origin = ReverifyOrigin.MERGING_REBASE
        else:
            nxt.reverify_origin = state.reverify_origin or ReverifyOrigin.RESOLVING
    elif target == State.VERIFYING:
        nxt.verify_substep = VerifySubstep.COMMIT_AND_VERIFY if reverify else (nxt.verify_substep or VerifySubstep.COMMIT_AND_VERIFY)
    if not (target in {State.REVERIFYING, State.LOCAL_FIXING} and nxt.reverify_origin == ReverifyOrigin.MERGING_REBASE):
        rb.clear_pending_conflict_compensation(nxt)
    if granted_key is not None and granted_rounds > 0:
        setattr(nxt.extra_budgets, granted_key, getattr(nxt.extra_budgets, granted_key) + granted_rounds)
    if state.state == State.ESCALATED and target == State.REVIEWING:
        nxt.last_review_head_sha, nxt.last_review_blocking_fps, nxt.last_review_blocking_details = None, [], []
    return nxt
