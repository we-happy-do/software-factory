"""L2 pure state-machine transition primitives for software-factory."""

from __future__ import annotations

import copy
import re
from typing import Any

from factory import review_budget as rb
from factory import states
from factory.models import EscalationInfo, RepoConfig, RunState
from factory.states import ReverifyOrigin, State, VerifySubstep, assert_transition

_CONVENTIONAL_RE = re.compile(
    r"^(feat|fix|refactor|docs|test|chore|perf|ci|build|style)(?:\(([a-z0-9._/-]+)\))?!?: .+$"
)
_PROCESS_PREFIX_RE = re.compile(
    r"^(?:(?:wip|tmp|temp)(?=$|[:\s(-])|(?:fixup!|squash!|amend!)(?=$|\s))", re.I
)
_MERGE_SUBJECT_RE = re.compile(r"^Merge\s+(?:branch|remote-tracking branch|pull request)\b", re.I)
_SCOPE_CLEAN_RE = re.compile(r"[^a-z0-9._/-]+")
_SUCCESS_STATUSES: frozenset[str] = frozenset({"completed", "ok", "passed"})
_RESUME_EXTRA_HINT = ["Run factory.cli resume --extra-rounds 1 --detach"]
_RESUME_NOTE_HINT = ["Run factory.cli resume --note '<instruction>' --detach"]
_NEXT_SUBSTEP: dict[VerifySubstep, VerifySubstep | None] = {
    VerifySubstep.CAPTURE_AND_CHECK_UI: VerifySubstep.GATES,
    VerifySubstep.GATES: None,
}


def _record(nxt: RunState, src: State, dst: State, event: str, **extra: Any) -> RunState:
    entry: dict[str, Any] = {"from": src.value, "to": dst.value, "event": event}
    entry.update({k: v for k, v in extra.items() if v is not None})
    nxt.history.append(entry)
    return nxt


def _require_state(state: RunState, expected: State, fn_name: str) -> None:
    if state.state != expected:
        raise states.InvalidTransitionError(
            state.state, expected, f"{fn_name} requires {expected.value}"
        )


def _transition(
    state: RunState, dst: State, event: str, *, expected: State | None = None, **extra: Any
) -> RunState:
    if expected is not None:
        _require_state(state, expected, event)
    assert_transition(state.state, dst)
    nxt = copy.deepcopy(state)
    nxt.review_carryover_head_sha = None
    nxt.state = dst
    code = str(extra.get("code", ""))
    uncertain = (
        state.pending_dispatch
        or code.startswith("PASEO_")
        or code in {"WORKER_CRASHED", "WORKER_DEAD", "RUNTIME_ERROR", "RUNNER_UNAVAILABLE"}
    )
    if event != "resume" and not (dst == State.ESCALATED and uncertain):
        nxt.active_agent = None
    if nxt.ui_checkpoint and dst in {State.LOCAL_FIXING, State.CI_FIXING, State.IMPLEMENTING}:
        nxt.ui_checkpoint.update(closed=True, phase="closed")
    return _record(nxt, state.state, dst, event, **extra)


def _apply_refs(
    nxt: RunState,
    *,
    head_sha: str | None = None,
    tree_sha: str | None = None,
    tree_fp: str | None = None,
) -> None:
    if head_sha is not None:
        nxt.head_sha = nxt.last_verified_head_sha = head_sha
    if tree_sha is not None:
        nxt.last_verified_tree_sha = tree_sha
    if tree_fp is not None:
        nxt.last_stage_tree_fp = tree_fp


def _pause_for_human(
    state: RunState, reason: str, evidence_paths: list[str], actions: list[str], **record_extra: Any
) -> RunState:
    nxt = _transition(state, State.WAITING_HUMAN, "waiting_human", reason=reason, **record_extra)
    nxt.escalation = EscalationInfo(
        code="NEEDS_HUMAN",
        reason=reason,
        paused_from_state=state.state,
        evidence_paths=list(evidence_paths),
        suggested_actions=list(actions),
    )
    return nxt


def escalate(
    state: RunState,
    code: str,
    reason: str,
    evidence_paths: list[str],
    *,
    suggested_actions: list[str] | None = None,
) -> RunState:
    """Transition any active state -> ESCALATED while recording paused_from_state."""
    nxt = _transition(state, State.ESCALATED, "escalate", code=code)
    nxt.escalation = EscalationInfo(
        code=code,
        reason=reason,
        paused_from_state=state.state,
        evidence_paths=list(evidence_paths),
        suggested_actions=list(suggested_actions or []),
    )
    nxt.last_error_summary = reason
    return nxt


def _route_retry(
    state: RunState,
    repo_cfg: RepoConfig,
    *,
    counter: str,
    max_attr: str,
    target: State,
    event: str,
    failure_summary: str,
    tree_fp: str | None = None,
    evidence_paths: list[str] | None = None,
    **record_extra: Any,
) -> RunState:
    used, limit = (
        int(getattr(state.budgets, counter)),
        rb.effective_budget_limit(state, repo_cfg, counter, max_attr),
    )
    if used >= limit:
        return escalate(
            state,
            "BUDGET_EXHAUSTED",
            f"{counter} budget exhausted ({used}/{limit}): {failure_summary}",
            list(evidence_paths or []),
            suggested_actions=_RESUME_EXTRA_HINT,
        )
    nxt = _transition(state, target, event, **{counter: used + 1, **record_extra})
    setattr(nxt.budgets, counter, used + 1)
    nxt.last_error_summary = failure_summary
    if tree_fp is not None:
        nxt.last_stage_tree_fp = tree_fp
    return nxt


def _finish_fix(
    state: RunState,
    *,
    expected: State,
    origin: ReverifyOrigin,
    tree_fp: str,
    status: str,
    fail_code: str,
    event: str,
    needs_human_reason: str | None,
    evidence_paths: list[str] | None,
) -> RunState:
    _require_state(state, expected, event)
    paths, norm = list(evidence_paths or []), status.strip().lower()
    if norm == "needs_human":
        return _pause_for_human(
            state,
            needs_human_reason or f"{expected.value} stage requested human decision",
            paths,
            _RESUME_NOTE_HINT,
        )
    if norm not in _SUCCESS_STATUSES:
        return escalate(state, fail_code, f"{expected.value} failed: {status!r}", paths)
    if state.last_stage_tree_fp is not None and tree_fp == state.last_stage_tree_fp:
        return escalate(
            state, "NO_PROGRESS", f"{expected.value} made no working-tree changes", paths
        )
    nxt = _transition(state, State.REVERIFYING, event)
    nxt.reverify_origin, nxt.last_stage_tree_fp = origin, tree_fp
    nxt.last_error_summary = nxt.pending_human_decision = None
    return nxt


def validate_commit_message(msg: str | None, fallback_scope: str, fallback_title: str) -> str:
    """Return a valid single-line conventional commit subject, falling back deterministically."""
    if isinstance(msg, str):
        first = next((ln.strip() for ln in msg.splitlines() if ln.strip()), "")
        if (
            first
            and not _PROCESS_PREFIX_RE.match(first)
            and not _MERGE_SUBJECT_RE.match(first)
            and _CONVENTIONAL_RE.match(first)
        ):
            return first[:120].rstrip()
    scope = _SCOPE_CLEAN_RE.sub("-", fallback_scope.strip().lower()).strip("-") or "factory"
    title = (" ".join(fallback_title.strip().split()) or "deliver change")[:96].rstrip()
    return f"feat({scope}): {title}"
