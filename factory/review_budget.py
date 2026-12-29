"""L2 pure review-budget accounting & conflict-compensation rules (zero IO / zero subprocess)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from factory.models import (
    BudgetsConfig,
    EscalationInfo,
    PendingConflictReviewCompensation,
    RepoConfig,
    RunState,
)
from factory.states import ReverifyOrigin, State

BUDGET_KEYS: tuple[str, ...] = (
    "dev_fix_rounds",
    "review_rounds",
    "local_fix_rounds",
    "ci_fix_rounds",
    "rebase_rounds",
)

_ESCALATION_STATE_BUDGET_MAP: dict[State, str] = {
    State.VERIFYING: "dev_fix_rounds",
    State.REVIEWING: "review_rounds",
    State.CI_WAITING: "ci_fix_rounds",
    State.MERGING: "rebase_rounds",
}


def effective_budget_limit(state: RunState, repo_cfg: RepoConfig, counter: str, max_attr: str) -> int:
    """Return effective budget limit; automatic conflict compensation applies only to review_rounds."""
    base = int(getattr(repo_cfg.budgets, max_attr))
    manual_extra = int(getattr(state.extra_budgets, counter))
    conflict_comp = int(state.conflict_review_compensations) if counter == "review_rounds" else 0
    return base + manual_extra + conflict_comp


def infer_budget_key(
    state: RunState,
    escalation: EscalationInfo,
    target: State | None = None,
) -> str | None:
    """Infer which budget counter an escalation corresponds to for manual --extra-rounds."""
    first_tok = escalation.reason.split(None, 1)[0] if escalation.reason.strip() else ""
    if first_tok in BUDGET_KEYS:
        return first_tok
    src = (
        target
        if (escalation.paused_from_state == State.QUEUED and target is not None)
        else escalation.paused_from_state
    )
    if src in _ESCALATION_STATE_BUDGET_MAP:
        return _ESCALATION_STATE_BUDGET_MAP[src]
    if src == State.REVERIFYING:
        return "ci_fix_rounds" if state.reverify_origin == ReverifyOrigin.CI_FIXING else "local_fix_rounds"
    return None


def conflict_compensation_dedup_key(pr_number: int, invalidated_head_sha: str) -> str:
    """Return canonical idempotency key for a compensated (pr_number, invalidated_head_sha) pair."""
    return f"pr:{pr_number}:head:{invalidated_head_sha.strip()}"


def clear_pending_conflict_compensation(state: RunState) -> None:
    """Discard any armed pending conflict compensation on the mutable state copy."""
    state.pending_conflict_review_compensation = None


def arm_conflict_review_compensation(
    state: RunState,
    *,
    source: str = "merging_conflict",
    head_sha: str | None = None,
) -> PendingConflictReviewCompensation | None:
    """Arm pending conflict compensation if MERGING MERGE_CONFLICT invalidated an approved PR HEAD."""
    if state.state != State.MERGING:
        return None
    if state.pr_number is None or state.pr_number <= 0:
        return None
    if state.last_review_merge_allowed is not True:
        return None
    current_head = (head_sha or state.head_sha or "").strip()
    if not current_head:
        return None
    if state.head_sha and state.head_sha.strip() != current_head:
        return None
    if (state.last_review_head_sha or "").strip() != current_head:
        return None
    dedup_key = conflict_compensation_dedup_key(state.pr_number, current_head)
    if dedup_key in state.compensated_review_keys:
        return None
    normalized_source = source.strip() if isinstance(source, str) and source.strip() else "merging_conflict"
    return PendingConflictReviewCompensation(
        pr_number=state.pr_number,
        invalidated_head_sha=current_head,
        source=normalized_source,
    )


def settle_conflict_review_compensation(
    state: RunState,
    *,
    repo_cfg: RepoConfig,
    new_head_sha: str | None,
) -> tuple[int, dict[str, Any]]:
    """Consume pending conflict compensation on REVERIFYING -> REVIEWING and grant +1 when eligible."""
    pending = state.pending_conflict_review_compensation
    if pending is None:
        return 0, {}
    state.pending_conflict_review_compensation = None

    new_head = (new_head_sha or "").strip()
    dedup_key = conflict_compensation_dedup_key(pending.pr_number, pending.invalidated_head_sha)
    cap = int(repo_cfg.budgets.max_conflict_review_compensations)

    skipped_reason: str | None = None
    if state.reverify_origin != ReverifyOrigin.MERGING_REBASE:
        skipped_reason = "wrong_reverify_origin"
    elif state.pr_number != pending.pr_number:
        skipped_reason = "pr_mismatch"
    elif not new_head:
        skipped_reason = "empty_head"
    elif new_head == pending.invalidated_head_sha:
        skipped_reason = "head_unchanged"
    elif dedup_key in state.compensated_review_keys:
        skipped_reason = "duplicate_conflict_head"
    elif cap <= 0:
        skipped_reason = "disabled"
    elif state.conflict_review_compensations >= cap:
        skipped_reason = "cap_reached"

    if skipped_reason is not None:
        return 0, {
            "review_budget_compensated": 0,
            "review_budget_compensation_skipped_reason": skipped_reason,
            "review_budget_compensation_reason": pending.source,
            "invalidated_review_head_sha": pending.invalidated_head_sha,
            "new_head_sha": new_head or None,
        }

    state.conflict_review_compensations += 1
    state.compensated_review_keys.append(dedup_key)
    effective_limit = effective_budget_limit(state, repo_cfg, "review_rounds", "max_review_rounds")
    return 1, {
        "review_budget_compensated": 1,
        "review_budget_compensation_reason": pending.source,
        "invalidated_review_head_sha": pending.invalidated_head_sha,
        "new_head_sha": new_head,
        "conflict_review_compensations": state.conflict_review_compensations,
        "effective_review_limit": effective_limit,
    }


def build_review_budget_summary(
    state: RunState,
    repo_cfg: RepoConfig | None = None,
) -> dict[str, Any]:
    """Build structured review-budget breakdown for status payloads and delivery/escalation reports."""
    budgets_cfg = repo_cfg.budgets if repo_cfg is not None else BudgetsConfig()
    base_limit = int(budgets_cfg.max_review_rounds)
    used = int(state.budgets.review_rounds)
    manual_extra = int(state.extra_budgets.review_rounds)
    conflict_compensated = int(state.conflict_review_compensations)
    compensation_cap = int(budgets_cfg.max_conflict_review_compensations)
    effective_limit = base_limit + manual_extra + conflict_compensated
    remaining = max(0, effective_limit - used)
    pending = (
        state.pending_conflict_review_compensation.to_dict()
        if state.pending_conflict_review_compensation is not None
        else None
    )
    return {
        "base_limit": base_limit,
        "used": used,
        "manual_extra": manual_extra,
        "conflict_compensated": conflict_compensated,
        "compensation_cap": compensation_cap,
        "effective_limit": effective_limit,
        "remaining": remaining,
        "pending_compensation": pending,
    }


def extract_conflict_compensation_events(history: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Extract normalized conflict-compensation settlement audit records from state history."""
    events: list[dict[str, Any]] = []
    for entry in history:
        if not isinstance(entry, Mapping) or "review_budget_compensated" not in entry:
            continue
        record: dict[str, Any] = {
            "event": entry.get("event"),
            "from": entry.get("from"),
            "to": entry.get("to"),
            "review_budget_compensated": int(entry["review_budget_compensated"]),
            "review_budget_compensation_reason": entry.get("review_budget_compensation_reason"),
            "invalidated_review_head_sha": entry.get("invalidated_review_head_sha"),
            "new_head_sha": entry.get("new_head_sha"),
        }
        if "review_budget_compensation_skipped_reason" in entry:
            record["review_budget_compensation_skipped_reason"] = entry[
                "review_budget_compensation_skipped_reason"
            ]
        if "conflict_review_compensations" in entry:
            record["conflict_review_compensations"] = entry["conflict_review_compensations"]
        if "effective_review_limit" in entry:
            record["effective_review_limit"] = entry["effective_review_limit"]
        events.append(record)
    return events
