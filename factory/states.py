"""L0 state topology and transition guard for software-factory (Spec §6.1)."""

from __future__ import annotations

from enum import Enum


class State(str, Enum):
    """All 20 canonical lifecycle states (16 active + 2 paused + 2 terminal)."""

    # 16 active states
    INTAKE = "INTAKE"
    DESIGNING = "DESIGNING"
    DESIGN_FROZEN = "DESIGN_FROZEN"
    QUEUED = "QUEUED"
    WORKSPACE_READY = "WORKSPACE_READY"
    PLANNING = "PLANNING"
    IMPLEMENTING = "IMPLEMENTING"
    VERIFYING = "VERIFYING"
    PR_OPENING = "PR_OPENING"
    REVIEWING = "REVIEWING"
    RESOLVING = "RESOLVING"
    LOCAL_FIXING = "LOCAL_FIXING"
    REVERIFYING = "REVERIFYING"
    CI_WAITING = "CI_WAITING"
    CI_FIXING = "CI_FIXING"
    MERGING = "MERGING"

    # 2 paused states (resumable)
    WAITING_HUMAN = "WAITING_HUMAN"
    ESCALATED = "ESCALATED"

    # 2 terminal states (no outgoing edges)
    MERGED = "MERGED"
    ABORTED = "ABORTED"


class VerifySubstep(str, Enum):
    """Strict 4-step sequence inside VERIFYING (Spec §6.5)."""

    AUDIT_AND_WIKI = "AUDIT_AND_WIKI"
    COMMIT_AND_VERIFY = "COMMIT_AND_VERIFY"
    CAPTURE_AND_CHECK_UI = "CAPTURE_AND_CHECK_UI"
    GATES = "GATES"


class ReverifyOrigin(str, Enum):
    """Origin that triggered REVERIFYING (controls failure routing)."""

    RESOLVING = "RESOLVING"
    CI_FIXING = "CI_FIXING"
    MERGING_REBASE = "MERGING_REBASE"


ACTIVE_STATES: frozenset[State] = frozenset(
    {
        State.INTAKE,
        State.DESIGNING,
        State.DESIGN_FROZEN,
        State.QUEUED,
        State.WORKSPACE_READY,
        State.PLANNING,
        State.IMPLEMENTING,
        State.VERIFYING,
        State.PR_OPENING,
        State.REVIEWING,
        State.RESOLVING,
        State.LOCAL_FIXING,
        State.REVERIFYING,
        State.CI_WAITING,
        State.CI_FIXING,
        State.MERGING,
    }
)

PAUSED_STATES: frozenset[State] = frozenset({State.WAITING_HUMAN, State.ESCALATED})
TERMINAL_STATES: frozenset[State] = frozenset({State.MERGED, State.ABORTED})
_CONTROL_TARGETS: frozenset[State] = frozenset(
    {State.WAITING_HUMAN, State.ESCALATED, State.ABORTED}
)
_RESUMABLE_TARGETS: frozenset[State] = ACTIVE_STATES | frozenset({State.ABORTED})

ALLOWED_TRANSITIONS: dict[State, frozenset[State]] = {
    State.INTAKE: frozenset({State.DESIGNING}) | _CONTROL_TARGETS,
    State.DESIGNING: frozenset({State.DESIGN_FROZEN}) | _CONTROL_TARGETS,
    State.DESIGN_FROZEN: frozenset({State.QUEUED, State.WORKSPACE_READY}) | _CONTROL_TARGETS,
    State.QUEUED: (
        ACTIVE_STATES - {State.INTAKE, State.DESIGNING, State.DESIGN_FROZEN, State.QUEUED}
    )
    | _CONTROL_TARGETS,
    State.WORKSPACE_READY: frozenset({State.PLANNING, State.IMPLEMENTING}) | _CONTROL_TARGETS,
    State.PLANNING: frozenset({State.IMPLEMENTING}) | _CONTROL_TARGETS,
    State.IMPLEMENTING: frozenset({State.IMPLEMENTING, State.VERIFYING}) | _CONTROL_TARGETS,
    State.VERIFYING: frozenset({State.IMPLEMENTING, State.PR_OPENING}) | _CONTROL_TARGETS,
    State.PR_OPENING: frozenset({State.REVIEWING}) | _CONTROL_TARGETS,
    State.REVIEWING: frozenset({State.RESOLVING, State.CI_WAITING}) | _CONTROL_TARGETS,
    State.RESOLVING: frozenset({State.REVERIFYING, State.REVIEWING}) | _CONTROL_TARGETS,
    State.LOCAL_FIXING: frozenset({State.REVERIFYING}) | _CONTROL_TARGETS,
    State.REVERIFYING: frozenset({State.REVIEWING, State.LOCAL_FIXING, State.CI_FIXING})
    | _CONTROL_TARGETS,
    State.CI_WAITING: frozenset({State.MERGING, State.CI_FIXING}) | _CONTROL_TARGETS,
    State.CI_FIXING: frozenset({State.REVERIFYING}) | _CONTROL_TARGETS,
    State.MERGING: frozenset({State.MERGED, State.REVERIFYING, State.CI_WAITING, State.LOCAL_FIXING})
    | _CONTROL_TARGETS,
    State.WAITING_HUMAN: _RESUMABLE_TARGETS,
    State.ESCALATED: _RESUMABLE_TARGETS,
    State.MERGED: frozenset(),
    State.ABORTED: frozenset(),
}


class InvalidTransitionError(ValueError):
    """Raised when an illegal state transition is attempted."""

    def __init__(self, src: State, dst: State, detail: str = "") -> None:
        self.src = src
        self.dst = dst
        suffix = f": {detail}" if detail else ""
        super().__init__(f"Illegal state transition {src.value} -> {dst.value}{suffix}")


def can_transition(src: State, dst: State) -> bool:
    """Return True if transitioning from src to dst is permitted."""
    return dst in ALLOWED_TRANSITIONS.get(src, frozenset())


def assert_transition(src: State, dst: State) -> None:
    """Assert that src -> dst is a legal transition, raising InvalidTransitionError otherwise."""
    if not can_transition(src, dst):
        raise InvalidTransitionError(src, dst)
