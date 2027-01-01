"""L2 pure review-budget accounting & conflict-compensation rules (zero IO / zero subprocess)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from factory.models import (
    BudgetsConfig,
    CSRReviewOutcome,
    EscalationInfo,
    PendingConflictReviewCompensation,
    RepoConfig,
    RunState,
)
from factory.states import PAUSED_STATES, ReverifyOrigin, State

_KNOWN_REVIEW_SEVERITIES: frozenset[str] = frozenset({"P0", "P1", "P2", "P3"})
_SLASH_RE = re.compile(r"/+")

BUDGET_KEYS: tuple[str, ...] = (
    "dev_fix_rounds",
    "review_rounds",
    "local_fix_rounds",
    "ci_fix_rounds",
)

_ESCALATION_STATE_BUDGET_MAP: dict[State, str] = {
    State.VERIFYING: "dev_fix_rounds",
    State.REVIEWING: "review_rounds",
    State.CI_WAITING: "ci_fix_rounds",
}


def _normal_review(state: RunState) -> bool:
    sha = state.last_review_head_sha
    return bool(sha and sha.strip() and not state.last_review_blocking_fps
                and not state.pending_conflict_review_compensation
                and not any(e["head_sha"] == sha for e in extract_accept_review_events(state.history)))


def can_preserve_review(state: RunState) -> bool:
    return (state.state == State.MERGING and state.last_review_merge_allowed is True
            and state.last_review_head_sha == state.head_sha and _normal_review(state))


def can_carry_review(state: RunState, head_sha: str | None) -> bool:
    return (state.reverify_origin == ReverifyOrigin.MERGING_REBASE and bool(head_sha and head_sha.strip())
            and head_sha == state.review_carryover_head_sha == state.head_sha and _normal_review(state))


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


def normalize_review_file(raw: str) -> str:
    """Normalize a finding file path for cross-round oscillation comparison."""
    cleaned = _SLASH_RE.sub("/", raw.strip().replace("\\", "/"))
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    return "" if cleaned in {"", "."} else cleaned


def normalize_blocking_details(
    fps: Sequence[str],
    details: Sequence[Mapping[str, Any]] | None,
    *,
    expected_count: int | None = None,
) -> list[dict[str, str]] | None:
    """Validate that blocking details strictly match blocking fingerprints and count."""
    if not fps or not isinstance(details, Sequence) or isinstance(details, (str, bytes)):
        return None
    norm_fps = sorted({fp.strip() for fp in fps if isinstance(fp, str) and fp.strip()})
    if not norm_fps or len(norm_fps) != len(set(fps)):
        return None
    if expected_count is not None and expected_count != len(norm_fps):
        return None
    if len(details) != len(norm_fps):
        return None
    by_fp: dict[str, dict[str, str]] = {}
    for entry in details:
        if not isinstance(entry, Mapping):
            return None
        raw_fp = entry.get("fp")
        if not isinstance(raw_fp, str) or not raw_fp.strip():
            return None
        fp = raw_fp.strip()
        if fp in by_fp:
            return None
        fid = entry.get("id").strip() if isinstance(entry.get("id"), str) else ""
        file_path = entry.get("file").strip() if isinstance(entry.get("file"), str) else ""
        category = entry.get("category").strip() if isinstance(entry.get("category"), str) else ""
        severity = entry.get("severity").strip().upper() if isinstance(entry.get("severity"), str) else ""
        title = entry.get("title").strip() if isinstance(entry.get("title"), str) else ""
        if not (fid and normalize_review_file(file_path) and category and title):
            return None
        by_fp[fp] = {
            "fp": fp,
            "id": fid,
            "file": file_path,
            "category": category,
            "severity": severity,
            "title": title,
        }
    if sorted(by_fp) != norm_fps:
        return None
    return [by_fp[fp] for fp in norm_fps]


def compact_blocking_details(
    details: Sequence[Mapping[str, Any]],
) -> list[dict[str, str]] | None:
    """Return compact normalized (fp, file, category) entries for review_failed history."""
    compacted: list[dict[str, str]] = []
    for item in details:
        fp = str(item.get("fp") or "").strip()
        file_path = normalize_review_file(str(item.get("file") or "")) or str(item.get("file") or "").strip()
        category = str(item.get("category") or "").strip()
        if fp or file_path or category:
            compacted.append({"fp": fp, "file": file_path, "category": category})
    return compacted or None


def sync_review_snapshot(
    target: RunState,
    *,
    head_sha: str,
    fps: Sequence[str],
    details: Sequence[Mapping[str, Any]],
    merge_allowed: bool,
) -> None:
    """Synchronize the latest review snapshot onto target state."""
    target.head_sha = target.last_review_head_sha = head_sha
    target.last_review_blocking_fps = list(fps)
    target.last_review_blocking_details = [dict(d) for d in details]
    target.last_review_merge_allowed = merge_allowed


def _fmt_finding(item: Mapping[str, str]) -> str:
    label = item.get("id") or item.get("fp") or "?"
    title = item.get("title") or "(untitled)"
    return f"{label}: {title}"


def detect_review_oscillation(
    state: RunState, outcome: CSRReviewOutcome
) -> tuple[str, list[str]] | None:
    """Detect consecutive two-round same-file same-category non-P0 blocking oscillation."""
    prev_sha = (state.last_review_head_sha or "").strip()
    curr_sha = outcome.head_sha.strip()
    if not prev_sha or not curr_sha or prev_sha == curr_sha:
        return None
    prev_details = normalize_blocking_details(
        state.last_review_blocking_fps, state.last_review_blocking_details
    )
    curr_details = normalize_blocking_details(
        outcome.open_blocking_fps,
        outcome.open_blocking_details,
        expected_count=outcome.blocking_count,
    )
    if prev_details is None or curr_details is None:
        return None
    if len(curr_details) < len(prev_details):
        return None
    if any(
        d["severity"] not in _KNOWN_REVIEW_SEVERITIES or d["severity"] == "P0"
        for d in (*prev_details, *curr_details)
    ):
        return None

    files = {normalize_review_file(d["file"]) for d in (*prev_details, *curr_details)}
    if len(files) != 1 or "" in files:
        return None
    only_file = next(iter(files))

    prev_by_cat: dict[str, dict[str, dict[str, str]]] = {}
    curr_by_cat: dict[str, dict[str, dict[str, str]]] = {}
    for d in prev_details:
        cat = d["category"].strip().lower()
        if cat:
            prev_by_cat.setdefault(cat, {})[d["fp"]] = d
    for d in curr_details:
        cat = d["category"].strip().lower()
        if cat:
            curr_by_cat.setdefault(cat, {})[d["fp"]] = d

    osc_cats: list[str] = []
    diffs: list[str] = []
    for cat in sorted(set(prev_by_cat) & set(curr_by_cat)):
        removed_fps = sorted(set(prev_by_cat[cat]) - set(curr_by_cat[cat]))
        added_fps = sorted(set(curr_by_cat[cat]) - set(prev_by_cat[cat]))
        if removed_fps and added_fps:
            osc_cats.append(cat)
            old_desc = "; ".join(_fmt_finding(prev_by_cat[cat][fp]) for fp in removed_fps)
            new_desc = "; ".join(_fmt_finding(curr_by_cat[cat][fp]) for fp in added_fps)
            diffs.append(f"{cat}: 消失 [{old_desc}] -> 新增 [{new_desc}]")
    if not osc_cats:
        return None

    reason = (
        f"局部审查震荡早停：连续两轮不同提交（{prev_sha} -> {curr_sha}）在 {only_file} "
        f"的 {', '.join(osc_cats)} 类别出现非 P0 阻塞交替且总数未下降"
        f"（{len(prev_details)} -> {len(curr_details)}）。演变对比：{' | '.join(diffs)}"
    )
    actions = [
        "Run factory.cli resume --note '<指导>' --detach（继续定向整改，沿用 review_rounds 预算检查）",
        "Run factory.cli resume --accept-review --note '<接受原因>' --detach（或 --decision-file <path>，人工核实接受当前非 P0 阻塞并进入 CI）",
    ]
    return reason, actions


def is_review_oscillation_pause(state: RunState) -> bool:
    """Return True when state is paused in WAITING_HUMAN due to review oscillation early-stop."""
    if state.state != State.WAITING_HUMAN or state.escalation is None:
        return False
    if state.escalation.code != "NEEDS_HUMAN" or state.escalation.paused_from_state != State.REVIEWING:
        return False
    if not state.history or not isinstance(last := state.history[-1], Mapping):
        return False
    return last.get("event") == "waiting_human" and last.get("review_oscillation") is True


def validate_accept_review(
    state: RunState,
    *,
    decision_note: str | None,
    decision_file: str | None,
    extra_rounds: int,
    reverify: bool,
) -> tuple[str, str, list[str]]:
    """Validate all preconditions for `resume --accept-review` and return (reason, sha, waived_fps)."""
    if state.state not in PAUSED_STATES:
        raise ValueError(f"Cannot --accept-review in non-paused state {state.state.value}")
    if reverify or extra_rounds > 0:
        raise ValueError("--accept-review is mutually exclusive with --reverify and --extra-rounds")
    if state.active_agent or state.pending_dispatch:
        raise ValueError("Cannot --accept-review with an active agent or pending dispatch")
    if state.pr_number is None or state.pr_number <= 0:
        raise ValueError("Cannot --accept-review without an existing PR")

    note_clean = decision_note.strip() if isinstance(decision_note, str) else ""
    file_clean = decision_file.strip() if isinstance(decision_file, str) else ""
    if not note_clean and not file_clean:
        raise ValueError("--accept-review requires a non-empty --note or --decision-file reason")
    reason = note_clean if note_clean else f"decision_file: {file_clean}"

    esc = state.escalation
    if esc is None or esc.paused_from_state not in {State.REVIEWING, State.RESOLVING}:
        raise ValueError("--accept-review is only allowed for pauses caused by REVIEWING or RESOLVING blocking results")
    if state.state == State.WAITING_HUMAN:
        if esc.code != "NEEDS_HUMAN":
            raise ValueError(f"--accept-review rejected for escalation code {esc.code!r}")
        if esc.paused_from_state == State.REVIEWING and not is_review_oscillation_pause(state):
            raise ValueError("--accept-review rejected for non-blocking REVIEWING WAITING_HUMAN pause")
    elif esc.paused_from_state == State.REVIEWING:
        if esc.code not in {"BUDGET_EXHAUSTED", "NO_PROGRESS"}:
            raise ValueError(f"--accept-review rejected for unrelated REVIEWING escalation {esc.code!r}")
    elif esc.code != "NO_PROGRESS":
        raise ValueError(f"--accept-review rejected for unrelated RESOLVING escalation {esc.code!r}")

    curr_sha = (state.head_sha or "").strip()
    last_sha = (state.last_review_head_sha or "").strip()
    if not curr_sha or not last_sha or last_sha != curr_sha:
        raise ValueError(
            f"--accept-review requires non-empty last_review_head_sha matching current head_sha "
            f"(last={last_sha!r}, current={curr_sha!r})"
        )
    if state.last_review_merge_allowed:
        raise ValueError("--accept-review requires an unapproved (blocking) review snapshot")

    details = normalize_blocking_details(
        state.last_review_blocking_fps, state.last_review_blocking_details
    )
    if details is None:
        raise ValueError("--accept-review requires complete blocking details matching open_blocking_fps")
    for item in details:
        sev = item["severity"]
        if sev not in _KNOWN_REVIEW_SEVERITIES:
            raise ValueError(f"--accept-review rejected unknown finding severity {sev!r} for {item['fp']}")
        if sev == "P0":
            raise ValueError(f"--accept-review cannot waive P0 blocking finding {item['fp']}")

    return reason, last_sha, [item["fp"] for item in details]


def extract_accept_review_events(history: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Extract human accept-review waiver records from state history."""
    events: list[dict[str, Any]] = []
    for entry in history:
        if isinstance(entry, Mapping) and entry.get("accept_review") is True:
            events.append(
                {
                    "reason": str(entry.get("accept_review_reason") or ""),
                    "head_sha": str(entry.get("head_sha") or ""),
                    "waived_blocking_fps": list(entry.get("waived_blocking_fps") or []),
                }
            )
    return events
