"""L2 pure unified capacity policy, repo-identity conflict detection, and workspace ownership."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from factory.models import group_scope
from factory.queue_models import QueueRunSnapshot, QueueValidationError
from factory.states import ACTIVE_STATES, TERMINAL_STATES, State

__all__ = [
    "EXECUTION_STATES",
    "CapacityTracker",
    "RepoPolicyEntry",
    "detect_repo_identity_conflicts",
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


@dataclass(frozen=True)
class RepoPolicyEntry:
    """Normalized per-repo scheduling policy for conflict detection and capacity tracking."""

    repo_name: str
    repo_identity: str
    repo_identity_resolved: bool
    max_concurrent_runs_per_repo: int
    weight: int
    concurrency_group: str | None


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


def is_repo_identity_resolved(item: QueueRunSnapshot | RepoPolicyEntry) -> bool:
    """Return True iff the item has a non-empty, resolved canonical repo identity."""
    return bool(
        item.repo_identity_resolved
        and isinstance(item.repo_identity, str)
        and item.repo_identity.strip()
    )


def effective_repo_key(item: QueueRunSnapshot | RepoPolicyEntry) -> str:
    """Return canonical repo identity key, or fail-closed unresolved key."""
    if is_repo_identity_resolved(item):
        return item.repo_identity.strip()
    raw = item.repo_identity.strip() if isinstance(item.repo_identity, str) else ""
    if raw:
        return raw if raw.startswith("unresolved:") else f"unresolved:{raw}"
    return f"unresolved:{item.repo_name}"


def effective_per_repo_cap(item: QueueRunSnapshot | RepoPolicyEntry) -> int:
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


def detect_repo_identity_conflicts(
    runs: Sequence[QueueRunSnapshot],
    registered_policies: Sequence[RepoPolicyEntry] = (),
) -> dict[str, dict[str, Any]]:
    """Detect aliases/symlinked roots sharing a repo_identity with conflicting policy tuples."""
    by_identity: dict[str, dict[tuple[str, int, int, str | None], dict[str, Any]]] = {}

    def _add_entry(
        identity: str,
        repo_name: str,
        cap: int,
        weight: int,
        group: str | None,
    ) -> None:
        norm_cap = max(1, int(cap))
        norm_weight = max(1, int(weight))
        norm_grp = _norm_group(group)
        sig = (repo_name, norm_cap, norm_weight, norm_grp)
        bucket = by_identity.setdefault(identity, {})
        bucket[sig] = {
            "repo": repo_name,
            "max_concurrent_runs_per_repo": norm_cap,
            "weight": norm_weight,
            "concurrency_group": norm_grp,
        }

    for pol in registered_policies:
        if is_repo_identity_resolved(pol):
            _add_entry(
                pol.repo_identity.strip(),
                pol.repo_name,
                pol.max_concurrent_runs_per_repo,
                pol.weight,
                pol.concurrency_group,
            )

    for snap in runs:
        if snap.corrupt_error is not None or snap.state in TERMINAL_STATES:
            continue
        if is_repo_identity_resolved(snap):
            _add_entry(
                snap.repo_identity.strip(),
                snap.repo_name,
                snap.max_concurrent_runs_per_repo,
                snap.weight,
                snap.concurrency_group,
            )

    conflicts: dict[str, dict[str, Any]] = {}
    for identity in sorted(by_identity):
        sorted_keys = sorted(
            by_identity[identity],
            key=lambda s: (s[0], s[1], s[2], s[3] is not None, s[3] or ""),
        )
        entries = [by_identity[identity][k] for k in sorted_keys]
        policy_tuples = {
            (e["max_concurrent_runs_per_repo"], e["weight"], e["concurrency_group"])
            for e in entries
        }
        if len(policy_tuples) <= 1:
            continue
        conflicting_fields: list[str] = []
        if len({e["max_concurrent_runs_per_repo"] for e in entries}) > 1:
            conflicting_fields.append("max_concurrent_runs_per_repo")
        if len({e["weight"] for e in entries}) > 1:
            conflicting_fields.append("weight")
        if len({e["concurrency_group"] for e in entries}) > 1:
            conflicting_fields.append("concurrency_group")
        conflicts[identity] = {
            "repo_identity": identity,
            "repos": sorted({e["repo"] for e in entries}),
            "conflicting_fields": conflicting_fields,
            "entries": entries,
        }
    return conflicts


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
        config_conflicts: dict[str, dict[str, Any]],
        worktree_owners: dict[str, list[str]],
        branch_owners: dict[tuple[str, str], list[str]],
        registered_policies: tuple[RepoPolicyEntry, ...] = (),
        exclude_run_ids: frozenset[str] = frozenset(),
        group_policies: Mapping[str, str] | None = None,
    ) -> None:
        self.max_concurrent_runs = max_concurrent_runs
        self.running_runs = list(running_runs)
        self.initial_used_weight = sum(max(1, r.weight) for r in self.running_runs)
        self.sim_used_weight = self.initial_used_weight
        self.config_conflicts = dict(config_conflicts)
        self.registered_policies = registered_policies
        self._exclude_run_ids = frozenset(exclude_run_ids)
        self._group_policies = dict(group_policies or {})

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
        group = _norm_group(snap.concurrency_group)
        return group if group_scope(group, self._group_policies) == "run" else None

    @classmethod
    def from_runs(
        cls,
        runs: Sequence[QueueRunSnapshot],
        *,
        max_concurrent_runs: int,
        registered_policies: Sequence[RepoPolicyEntry] = (),
        exclude_run_ids: Sequence[str] | set[str] | frozenset[str] = (),
        group_policies: Mapping[str, str] | None = None,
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
        conflicts = detect_repo_identity_conflicts(runs, registered_policies)
        wt_owners, br_owners = detect_workspace_conflicts(runs)
        running_runs = sorted(
            (r for r in runs if is_running_slot(r) and r.run_id not in excl_set),
            key=fifo_key,
        )
        return cls(
            max_concurrent_runs=max_concurrent_runs,
            running_runs=running_runs,
            config_conflicts=conflicts,
            worktree_owners=wt_owners,
            branch_owners=br_owners,
            registered_policies=tuple(registered_policies),
            exclude_run_ids=frozenset(excl_set),
            group_policies=group_policies,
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
        if repo_key in self.config_conflicts:
            return False, "REPO_CONFIG_CONFLICT", []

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

        cap = effective_per_repo_cap(cand)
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

    def config_conflicts_list(self) -> list[dict[str, Any]]:
        """Return deterministically sorted list of repo-identity config conflict dicts."""
        return [self.config_conflicts[k] for k in sorted(self.config_conflicts)]

    def build_repo_usage(self, runs: Sequence[QueueRunSnapshot]) -> dict[str, dict[str, Any]]:
        """Build per-repo-identity usage summary for queue status snapshots."""
        meta: dict[str, dict[str, Any]] = {}

        def _ensure(item: QueueRunSnapshot | RepoPolicyEntry) -> dict[str, Any]:
            key = effective_repo_key(item)
            resolved = is_repo_identity_resolved(item)
            cap = 0 if key in self.config_conflicts else effective_per_repo_cap(item)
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
                    "config_conflict": key in self.config_conflicts,
                }
                meta[key] = slot
            slot["repos"].add(item.repo_name)
            return slot

        for pol in self.registered_policies:
            _ensure(pol)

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
                "config_conflict": slot["config_conflict"],
            }
            for key, slot in sorted(meta.items())
        }
