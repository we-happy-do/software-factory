"""L2 pure unified capacity policy and workspace ownership."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from factory.queue_models import QueueRunSnapshot, QueueValidationError
from factory.states import ACTIVE_STATES, TERMINAL_STATES, State

__all__ = [
    "EXECUTION_STATES",
    "CapacityTracker",
    "detect_workspace_conflicts",
    "effective_per_repo_cap",
    "effective_repo_key",
    "fifo_key",
    "is_repo_identity_resolved",
    "is_running_slot",
]

EXECUTION_STATES: frozenset[State] = ACTIVE_STATES - {
    State.INTAKE,
    State.DESIGNING,
    State.DESIGN_FROZEN,
    State.QUEUED,
}


def fifo_key(snap: QueueRunSnapshot) -> tuple[str, str]:
    """Deterministic FIFO ordering key for queue runs."""
    return (snap.queued_at or snap.created_at, snap.run_id)


def is_running_slot(snap: QueueRunSnapshot) -> bool:
    """Return True if a run currently occupies a global execution slot."""
    if snap.corrupt_error is not None:
        return False
    if snap.state in EXECUTION_STATES and (snap.is_locked or snap.dispatched_pid is not None):
        return True
    return snap.state in {State.QUEUED, State.DESIGN_FROZEN} and (
        snap.is_locked or snap.dispatched_pid is not None
    )


def is_repo_identity_resolved(item: QueueRunSnapshot) -> bool:
    """Return True iff the item has a non-empty, resolved canonical repo identity."""
    return bool(
        item.repo_identity_resolved
        and isinstance(item.repo_identity, str)
        and item.repo_identity.strip()
    )


def effective_repo_key(item: QueueRunSnapshot) -> str:
    """Return canonical repo identity key, or fail-closed unresolved key."""
    if is_repo_identity_resolved(item):
        return item.repo_identity.strip()
    raw = item.repo_identity.strip() if isinstance(item.repo_identity, str) else ""
    if raw:
        return raw if raw.startswith("unresolved:") else f"unresolved:{raw}"
    return f"unresolved:{item.repo_name}"


def effective_per_repo_cap(item: QueueRunSnapshot) -> int:
    """Return effective per-repo concurrency cap (forced to 1 when identity is unresolved)."""
    if not is_repo_identity_resolved(item):
        return 1
    return max(1, int(item.max_concurrent_runs_per_repo))


def _norm_worktree(path: str | None) -> str | None:
    if not isinstance(path, str):
        return None
    cleaned = path.strip()
    if not cleaned:
        return None
    return "/" if cleaned == "/" else cleaned.rstrip("/")


def _norm_branch(branch: str | None) -> str | None:
    if not isinstance(branch, str):
        return None
    cleaned = branch.strip()
    return cleaned or None


def _norm_group(group: str | None) -> str | None:
    if not isinstance(group, str):
        return None
    cleaned = group.strip()
    return cleaned or None


def _owns_workspace(snap: QueueRunSnapshot, *, include_queued: bool = False) -> bool:
    if snap.corrupt_error is not None or snap.state in TERMINAL_STATES:
        return False
    if include_queued:
        return True
    return not (
        snap.state == State.QUEUED and not is_running_slot(snap) and snap.resume_target_state is None
    )


def detect_workspace_conflicts(
    runs: Sequence[QueueRunSnapshot],
    *,
    include_queued: bool = False,
) -> tuple[dict[str, list[str]], dict[tuple[str, str], list[str]]]:
    """Map canonical worktree_path and (repo_identity, branch) to owning non-terminal run_ids."""
    wt_sets: dict[str, set[str]] = {}
    br_sets: dict[tuple[str, str], set[str]] = {}
    for snap in runs:
        if not _owns_workspace(snap, include_queued=include_queued):
            continue
        wt = _norm_worktree(snap.worktree_path)
        if wt is not None:
            wt_sets.setdefault(wt, set()).add(snap.run_id)
        br = _norm_branch(snap.branch)
        if br is not None:
            br_sets.setdefault((effective_repo_key(snap), br), set()).add(snap.run_id)
    worktree_owners = {k: sorted(v) for k, v in wt_sets.items()}
    branch_owners = {k: sorted(v) for k, v in br_sets.items()}
    return worktree_owners, branch_owners


class CapacityTracker:
    """Unified pure admission tracker shared by scheduler, relay, and foreground run checks."""

    def __init__(
        self,
        *,
        max_concurrent_runs: int,
        running_runs: list[QueueRunSnapshot],
        worktree_owners: dict[str, list[str]],
        branch_owners: dict[tuple[str, str], list[str]],
        exclude_run_ids: frozenset[str] = frozenset(),
        repo_caps: dict[str, int] | None = None,
    ) -> None:
        self.max_concurrent_runs = max_concurrent_runs
        self.running_runs = list(running_runs)
        self.initial_used_weight = sum(max(1, r.weight) for r in self.running_runs)
        self.sim_used_weight = self.initial_used_weight
        self._exclude_run_ids = frozenset(exclude_run_ids)
        self._repo_caps: dict[str, int] = dict(repo_caps or {})

        self._initial_repo_active: dict[str, list[str]] = {}
        self._repo_active: dict[str, list[str]] = {}
        self._group_active: dict[str, list[str]] = {}
        for r in self.running_runs:
            rkey = effective_repo_key(r)
            self._initial_repo_active.setdefault(rkey, []).append(r.run_id)
            self._repo_active.setdefault(rkey, []).append(r.run_id)
            grp = self._run_group(r)
            if grp:
                self._group_active.setdefault(grp, []).append(r.run_id)

        self._worktree_owners: dict[str, list[str]] = {k: list(v) for k, v in worktree_owners.items()}
        self._branch_owners: dict[tuple[str, str], list[str]] = {
            k: list(v) for k, v in branch_owners.items()
        }

    def _run_group(self, snap: QueueRunSnapshot) -> str | None:
        return _norm_group(snap.concurrency_group)

    @classmethod
    def from_runs(
        cls,
        runs: Sequence[QueueRunSnapshot],
        *,
        max_concurrent_runs: int,
        exclude_run_ids: Sequence[str] | set[str] | frozenset[str] = (),
    ) -> CapacityTracker:
        if (
            isinstance(max_concurrent_runs, bool)
            or not isinstance(max_concurrent_runs, int)
            or max_concurrent_runs < 1
        ):
            raise QueueValidationError(
                "max_concurrent_runs must be an integer >= 1", code="INVALID_QUEUE_CONFIG"
            )
        excl_set = set(exclude_run_ids)
        wt_owners, br_owners = detect_workspace_conflicts(runs)
        repo_caps: dict[str, int] = {}
        for r in runs:
            if r.corrupt_error is not None or r.state in TERMINAL_STATES:
                continue
            rkey = effective_repo_key(r)
            rcap = effective_per_repo_cap(r)
            repo_caps[rkey] = min(repo_caps[rkey], rcap) if rkey in repo_caps else rcap
        running_runs = sorted(
            (r for r in runs if is_running_slot(r) and r.run_id not in excl_set),
            key=fifo_key,
        )
        return cls(
            max_concurrent_runs=max_concurrent_runs,
            running_runs=running_runs,
            worktree_owners=wt_owners,
            branch_owners=br_owners,
            exclude_run_ids=frozenset(excl_set),
            repo_caps=repo_caps,
        )

    def check_admission(
        self,
        cand: QueueRunSnapshot,
        *,
        dep_reason: str | None,
        dep_blockers: list[str],
        ambiguous: bool = False,
    ) -> tuple[bool, str | None, list[str]]:
        """Evaluate whether `cand` may be admitted without mutating tracker state."""
        if ambiguous:
            return False, "AMBIGUOUS_RUN_ID", []
        if dep_reason is not None:
            return False, dep_reason, list(dep_blockers)

        repo_key = effective_repo_key(cand)

        wt = _norm_worktree(cand.worktree_path)
        if wt is not None:
            wt_blockers = sorted({rid for rid in self._worktree_owners.get(wt, ()) if rid != cand.run_id})
            if wt_blockers:
                return False, "WORKTREE_CONFLICT", wt_blockers

        br = _norm_branch(cand.branch)
        if br is not None:
            br_blockers = sorted(
                {rid for rid in self._branch_owners.get((repo_key, br), ()) if rid != cand.run_id}
            )
            if br_blockers:
                return False, "BRANCH_CONFLICT", br_blockers

        cand_cap = effective_per_repo_cap(cand)
        cap = min(self._repo_caps[repo_key], cand_cap) if repo_key in self._repo_caps else cand_cap
        active_in_repo = self._repo_active.get(repo_key, [])
        if len(active_in_repo) >= cap:
            return False, "REPO_BUSY", list(active_in_repo)

        grp = self._run_group(cand)
        if grp and grp in self._group_active:
            return False, "CONCURRENCY_GROUP_BUSY", list(self._group_active[grp])

        cand_weight = max(1, cand.weight)
        if (self.sim_used_weight + cand_weight <= self.max_concurrent_runs) or (
            self.sim_used_weight == 0 and cand_weight > self.max_concurrent_runs
        ):
            return True, None, []
        return False, "CONCURRENCY_LIMIT", []

    def reserve(self, cand: QueueRunSnapshot) -> None:
        """Reserve global weight, repo slot, group slot, and workspace ownership for `cand`."""
        self.sim_used_weight += max(1, cand.weight)
        repo_key = effective_repo_key(cand)
        repo_list = self._repo_active.setdefault(repo_key, [])
        if cand.run_id not in repo_list:
            repo_list.append(cand.run_id)
        grp = self._run_group(cand)
        if grp:
            grp_list = self._group_active.setdefault(grp, [])
            if cand.run_id not in grp_list:
                grp_list.append(cand.run_id)
        wt = _norm_worktree(cand.worktree_path)
        if wt is not None:
            wt_list = self._worktree_owners.setdefault(wt, [])
            if cand.run_id not in wt_list:
                wt_list.append(cand.run_id)
        br = _norm_branch(cand.branch)
        if br is not None:
            br_list = self._branch_owners.setdefault((repo_key, br), [])
            if cand.run_id not in br_list:
                br_list.append(cand.run_id)

    def build_repo_usage(self, runs: Sequence[QueueRunSnapshot]) -> dict[str, dict[str, Any]]:
        """Build per-repo-identity usage summary for queue status snapshots."""
        meta: dict[str, dict[str, Any]] = {}

        def _ensure(item: QueueRunSnapshot) -> dict[str, Any]:
            key = effective_repo_key(item)
            resolved = is_repo_identity_resolved(item)
            item_cap = effective_per_repo_cap(item)
            cap = min(self._repo_caps[key], item_cap) if key in self._repo_caps else item_cap
            slot = meta.get(key)
            if slot is None:
                active = list(self._initial_repo_active.get(key, []))
                slot = {
                    "repo_identity": key,
                    "repo_identity_resolved": resolved,
                    "repos": set(),
                    "active_count": len(active),
                    "active_runs": active,
                    "queued_count": 0,
                    "max_concurrent_runs_per_repo": cap,
                }
                meta[key] = slot
            else:
                slot["max_concurrent_runs_per_repo"] = min(slot["max_concurrent_runs_per_repo"], cap)
            slot["repos"].add(item.repo_name)
            return slot

        for snap in runs:
            if snap.corrupt_error is not None or snap.state in TERMINAL_STATES:
                continue
            slot = _ensure(snap)
            if snap.state == State.QUEUED and not is_running_slot(snap) and snap.run_id not in self._exclude_run_ids:
                slot["queued_count"] += 1

        return {
            key: {
                "repo_identity": slot["repo_identity"],
                "repo_identity_resolved": slot["repo_identity_resolved"],
                "repos": sorted(slot["repos"]),
                "active_count": slot["active_count"],
                "active_runs": list(slot["active_runs"]),
                "queued_count": slot["queued_count"],
                "max_concurrent_runs_per_repo": slot["max_concurrent_runs_per_repo"],
            }
            for key, slot in sorted(meta.items())
        }
