"""L4 helpers for unified queue admission, external worktree claims, phase resources, and status."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory import queue_store as _qst
from factory import watchdog
from factory.concurrency_models import PhaseLockSnapshot
from factory.execution import Observation, describe_execution
from factory.execution_probe import read_observation
from factory.models import IntakeSpec, QueueConfig, RepoConfig, RunState
from factory.navigation import TargetProof, navigation
from factory.operation_locks import probe_operation_locks
from factory.paseo_observation import observe_target
from factory.phase_locks import PhaseLockManager
from factory.progress import build_progress, render_progress_tables
from factory.queue_models import QueueRegistryEntry, QueueRunSnapshot, QueueValidationError
from factory.queue_policy import (
    CapacityTracker,
    RepoPolicyEntry,
    detect_workspace_conflicts,
    effective_repo_key,
)
from factory.queue_store import QueueStore, resolve_queue_dir
from factory.repo_identity import (
    resolve_repo_identity,
    resolve_worktree_branch,
    resolve_worktree_real_path,
)
from factory.repo_registry import ConfigError, load_all_repo_configs, load_repo_config
from factory.review_budget import build_review_budget_summary
from factory.runner.paseo import PaseoRunner
from factory.states import TERMINAL_STATES, State
from factory.store import RunStore, StoreCorruptionError

__all__ = [
    "assert_external_worktree_available", "assert_external_worktree_available_locked",
    "assert_foreground_admission_allowed", "build_candidate_snapshot",
    "build_run_status_payload", "claim_external_worktree_lock", "collect_phase_resources",
    "collect_registered_repo_policies", "is_run_actively_locked", "load_queue_context",
    "load_run_status", "mark_live_supervisors", "upsert_registry_preserving_dispatch",
    "utc_now_iso",
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_stub_mode() -> bool:
    return os.environ.get("FACTORY_TEST_STUB_MODE", "").strip().lower() in {"1", "true", "yes"}


def load_queue_context(config_path: Path | None) -> tuple[QueueConfig, dict[str, RepoConfig], QueueStore]:
    """Load queue defaults, repo configs, and QueueStore (respecting stub mode isolation)."""
    if _is_stub_mode() and config_path is None:
        defaults_queue = QueueConfig()
        qdir = (
            resolve_queue_dir(defaults_queue, None)
            if os.environ.get("FACTORY_QUEUE_DIR", "").strip()
            else (Path(tempfile.gettempdir()) / f"software-factory-stub-queue-{os.getuid()}")
        )
        return defaults_queue, {}, QueueStore(qdir)
    defaults_queue, repo_configs = load_all_repo_configs(user_config_path=config_path)
    return defaults_queue, repo_configs, QueueStore(resolve_queue_dir(defaults_queue, config_path))


def is_run_actively_locked(store: RunStore) -> bool:
    return (
        _qst.probe_worker_lock(store.lock_path)[0]
        or watchdog.live_factory_pid_from_file(store.run_dir / watchdog.SUPERVISOR_PID_FILE, run_dir=store.run_dir) is not None
    )


def mark_live_supervisors(snapshots: Sequence[QueueRunSnapshot], *, exclude_run_ids: frozenset[str] = frozenset()) -> None:
    for snap in snapshots:
        if snap.run_id not in exclude_run_ids and not snap.is_locked and snap.dispatched_pid is None and is_run_actively_locked(RunStore(Path(snap.run_dir))):
            snap.is_locked = True


def upsert_registry_preserving_dispatch(qstore: QueueStore, *, run_id: str, repo_name: str, run_dir: Path) -> None:
    entries, resolved_dir = qstore.load_registry(), str(run_dir.expanduser().resolve())
    if (existing := entries.get(run_id)) is not None and existing.run_dir == resolved_dir:
        existing.repo_name, existing.registered_at = repo_name, existing.registered_at or utc_now_iso()
    else:
        entries[run_id] = QueueRegistryEntry(run_id=run_id, repo_name=repo_name, run_dir=resolved_dir, registered_at=utc_now_iso())
    qstore.save_registry(entries)


def collect_registered_repo_policies(repo_configs: Mapping[str, RepoConfig]) -> list[RepoPolicyEntry]:
    """Resolve canonical repo identities and effective queue policies for all registered repos."""
    policies: list[RepoPolicyEntry] = []
    for repo_name in sorted(repo_configs):
        rcfg = repo_configs[repo_name]
        ident, _ = resolve_repo_identity(rcfg.root) if rcfg.root else (None, None)
        if ident is not None:
            policies.append(
                RepoPolicyEntry(
                    repo_name=repo_name, repo_identity=ident, repo_identity_resolved=True,
                    max_concurrent_runs_per_repo=max(1, rcfg.queue.max_concurrent_runs_per_repo),
                    weight=max(1, rcfg.queue.weight), concurrency_group=rcfg.queue.concurrency_group,
                )
            )
        else:
            fallback = str(Path(rcfg.root).expanduser().resolve()) if rcfg.root else repo_name
            policies.append(
                RepoPolicyEntry(
                    repo_name=repo_name, repo_identity=f"unresolved:{fallback}", repo_identity_resolved=False,
                    max_concurrent_runs_per_repo=1, weight=max(1, rcfg.queue.weight),
                    concurrency_group=rcfg.queue.concurrency_group,
                )
            )
    return policies


def build_candidate_snapshot(
    store: RunStore, state: RunState, repo_configs: Mapping[str, RepoConfig], *,
    config_path: Path | None, default_max_per_repo: int = 2, intake: IntakeSpec | None = None,
    override_state: State | None = None, override_deps: Sequence[str] | None = None,
) -> QueueRunSnapshot:
    """Build a normalized QueueRunSnapshot for admission checks (enqueue, resume, foreground)."""
    resolved_dir = store.run_dir.expanduser().resolve()
    rcfg = _qst.resolve_run_repo_config(
        store, resolved_dir, repo_configs, repo_names=(state.repo_name,), config_path=config_path, intake=intake,
    )
    cand_root: Path | None = None
    if rcfg is not None and rcfg.root:
        cand_root = Path(rcfg.root).expanduser().resolve()
    elif intake is not None and intake.target_repo.root:
        cand_root = Path(intake.target_repo.root).expanduser().resolve()
    elif resolved_dir.parent.name == "runs" and resolved_dir.parent.parent.name == ".factory":
        cand_root = resolved_dir.parent.parent.parent.resolve()
    ident, _ = resolve_repo_identity(cand_root) if cand_root is not None else (None, None)
    if ident is not None:
        repo_id, id_ok = ident, True
        max_per_repo = max(1, rcfg.queue.max_concurrent_runs_per_repo) if rcfg is not None else default_max_per_repo
    else:
        repo_id, id_ok, max_per_repo = f"unresolved:{cand_root or state.repo_name or resolved_dir}", False, 1
    wt_real = resolve_worktree_real_path(state.worktree_path)
    branch = state.branch or (resolve_worktree_branch(wt_real) if wt_real else None)
    return QueueRunSnapshot(
        run_id=state.run_id, repo_name=state.repo_name, run_dir=str(resolved_dir),
        state=override_state if override_state is not None else state.state,
        depends_on=list(override_deps) if override_deps is not None else list(state.depends_on),
        created_at=state.created_at, updated_at=state.updated_at, queued_at=state.queued_at,
        queue_block_reason=state.queue_block_reason, resume_target_state=state.resume_target_state,
        weight=max(1, rcfg.queue.weight) if rcfg is not None else 1,
        concurrency_group=rcfg.queue.concurrency_group if rcfg is not None else None,
        escalation_code=state.escalation.code if state.escalation else None,
        escalation_reason=state.escalation.reason if state.escalation else None,
        repo_identity=repo_id, repo_identity_resolved=id_ok,
        max_concurrent_runs_per_repo=max_per_repo, worktree_path=wt_real,
        branch=branch, phase_wait=state.phase_wait,
    )


def assert_external_worktree_available_locked(
    qstore: QueueStore,
    repo_configs: Mapping[str, RepoConfig],
    defaults_queue: QueueConfig,
    worktree: Path,
    repo_root: Path,
    *,
    config_path: Path | None,
    self_run_dir: Path | None = None,
) -> None:
    """Reject duplicate claim of an external worktree or branch (caller holds scheduler lock)."""
    resolved_root = Path(repo_root).expanduser().resolve()
    scan_configs = dict(repo_configs)
    known_roots = {Path(rc.root).expanduser().resolve() for rc in scan_configs.values() if rc.root}
    if resolved_root not in known_roots:
        scan_configs[f"__target__:{resolved_root.name}"] = RepoConfig(name=resolved_root.name, root=str(resolved_root))
    snapshots, _ = qstore.discover_runs(
        scan_configs, config_path=config_path, default_max_per_repo=defaults_queue.max_concurrent_runs_per_repo,
    )
    resolved_self = str(Path(self_run_dir).expanduser().resolve()) if self_run_dir is not None else None
    other_snaps = [s for s in snapshots if resolved_self is None or s.run_dir != resolved_self]
    wt_owners, br_owners = detect_workspace_conflicts(other_snaps, include_queued=True)
    wt_real = resolve_worktree_real_path(worktree)
    if wt_real is not None:
        norm_wt = "/" if wt_real == "/" else wt_real.rstrip("/")
        if wt_blockers := sorted(set(wt_owners.get(norm_wt, ()))):
            raise QueueValidationError(
                f"Worktree {norm_wt} is already owned by non-terminal run(s): {', '.join(wt_blockers)}",
                code="WORKTREE_CONFLICT",
            )
    if branch := resolve_worktree_branch(worktree):
        ident, _ = resolve_repo_identity(resolved_root)
        if ident is None:
            ident, _ = resolve_repo_identity(worktree)
        if ident is not None and (br_blockers := sorted(set(br_owners.get((ident, branch), ())))):
            raise QueueValidationError(
                f"Branch {branch!r} is already owned by non-terminal run(s): {', '.join(br_blockers)}",
                code="BRANCH_CONFLICT",
            )


def assert_external_worktree_available(
    worktree: Path,
    repo_root: Path,
    *,
    config_path: Path | None,
    self_run_dir: Path | None = None,
    self_run_id: str = "",
) -> None:
    """Reject duplicate claim of an external worktree or branch owned by a non-terminal run."""
    del self_run_id
    defaults_queue, repo_configs, qstore = load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        assert_external_worktree_available_locked(
            qstore, repo_configs, defaults_queue, worktree, repo_root,
            config_path=config_path, self_run_dir=self_run_dir,
        )


@contextmanager
def claim_external_worktree_lock(
    worktree: Path, repo_root: Path, *, config_path: Path | None, self_run_dir: Path | None = None,
) -> Iterator[None]:
    """Hold scheduler lock across external worktree availability check and initial state write."""
    defaults_queue, repo_configs, qstore = load_queue_context(config_path)
    with qstore.acquire_scheduler_lock():
        assert_external_worktree_available_locked(
            qstore, repo_configs, defaults_queue, worktree, repo_root,
            config_path=config_path, self_run_dir=self_run_dir,
        )
        yield


def assert_foreground_admission_allowed(run_dir: Path, state: RunState, *, config_path: Path | None) -> Path:
    """Enforce unified capacity, dependency, conflict, and lease rules for foreground `run`."""
    defaults_queue, repo_configs, qstore = load_queue_context(config_path)
    resolved_dir = Path(run_dir).expanduser().resolve()
    cand_dir_str = str(resolved_dir)
    store = RunStore(resolved_dir)
    with qstore.acquire_scheduler_lock():
        snapshots, ambiguous_ids = qstore.discover_runs(
            repo_configs, config_path=config_path, default_max_per_repo=defaults_queue.max_concurrent_runs_per_repo,
        )
        mark_live_supervisors(snapshots)
        by_id = {snap.run_id: snap for snap in snapshots if snap.run_id not in ambiguous_ids}
        reg_entry = qstore.load_registry().get(state.run_id)
        known_dirs = set(ambiguous_ids.get(state.run_id, ()))
        known_dirs.update(snap.run_dir for snap in snapshots if snap.run_id == state.run_id)
        if reg_entry is not None and reg_entry.run_dir:
            known_dirs.add(str(Path(reg_entry.run_dir).expanduser().resolve()))
        if any(d != cand_dir_str for d in known_dirs):
            all_dirs = sorted(known_dirs | {cand_dir_str})
            raise QueueValidationError(
                f"Duplicate cross-repo run_id {state.run_id!r} found in: {', '.join(all_dirs)}",
                code="AMBIGUOUS_RUN_ID",
            )
        if state.depends_on:
            if amb_deps := [d for d in state.depends_on if d in ambiguous_ids]:
                raise QueueValidationError(f"Ambiguous upstream dependencies: {', '.join(amb_deps)}", code="AMBIGUOUS_DEPENDENCY")
            if unsatisfied := [d for d in state.depends_on if d not in by_id or by_id[d].corrupt_error is not None or by_id[d].state != State.MERGED]:
                raise QueueValidationError(f"upstream dependencies not MERGED: {', '.join(unsatisfied)}", code="DEPENDENCY_NOT_SATISFIED")

        ppid, my_pid = os.getppid(), os.getpid()
        sup_pid = watchdog.live_factory_pid_from_file(resolved_dir / watchdog.SUPERVISOR_PID_FILE, run_dir=resolved_dir)
        is_supervised_child = ppid > 1 and (
            (reg_entry is not None and reg_entry.run_dir == str(resolved_dir) and reg_entry.dispatched_pid == ppid)
            or (sup_pid is not None and sup_pid == ppid)
        )
        is_self_pid_lease = reg_entry is not None and reg_entry.run_dir == str(resolved_dir) and reg_entry.dispatched_pid == my_pid
        existing_snap = by_id.get(state.run_id)
        if not is_supervised_child and not is_self_pid_lease and existing_snap is not None and (existing_snap.is_locked or existing_snap.dispatched_pid is not None):
            raise QueueValidationError(f"Run already dispatched or locked: {state.run_id}", code="RUN_ALREADY_LOCKED")

        exclude_ids = frozenset({state.run_id}) if (is_supervised_child or is_self_pid_lease) else frozenset()
        tracker = CapacityTracker.from_runs(
            snapshots, max_concurrent_runs=defaults_queue.max_concurrent_runs,
            registered_policies=collect_registered_repo_policies(repo_configs), exclude_run_ids=exclude_ids,
            group_policies=defaults_queue.group_policies,
        )
        intake = store.load_intake() if store.intake_path.is_file() else None
        cand = build_candidate_snapshot(
            store, state, repo_configs, config_path=config_path,
            default_max_per_repo=defaults_queue.max_concurrent_runs_per_repo, intake=intake,
        )
        eligible, block_reason, blockers = tracker.check_admission(
            cand, dep_reason=None, dep_blockers=[], ambiguous=(state.run_id in ambiguous_ids),
        )
        if not eligible:
            suffix = f" (blocked by: {', '.join(blockers)})" if blockers else ""
            raise QueueValidationError(
                f"Foreground run blocked ({block_reason}) for {state.repo_name}{suffix}",
                code=block_reason or "CONCURRENCY_LIMIT",
            )
        if not is_supervised_child:
            upsert_registry_preserving_dispatch(qstore, run_id=state.run_id, repo_name=state.repo_name, run_dir=resolved_dir)
            qstore.mark_dispatched(state.run_id, my_pid, utc_now_iso())
    return qstore.queue_dir


def collect_phase_resources(qstore: QueueStore, defaults_queue: QueueConfig, snapshots: Sequence[QueueRunSnapshot]) -> dict[str, Any]:
    """Probe live verify slots, per-repo merge locks, and runs currently waiting on phase locks."""
    mgr = PhaseLockManager(qstore.queue_dir)
    verify_limit = defaults_queue.max_concurrent_verifications
    group_waiting: list[dict[str, Any]] = []
    verify_waiting: list[dict[str, Any]] = []
    merge_waiting: list[dict[str, Any]] = []
    pre_verify_waiting: list[dict[str, Any]] = []
    for snap in snapshots:
        if snap.corrupt_error is not None or snap.state in TERMINAL_STATES or snap.phase_wait is None:
            continue
        item = {
            "run_id": snap.run_id, "repo": snap.repo_name, "repo_identity": effective_repo_key(snap),
            "started_at": snap.phase_wait.started_at, "holders": list(snap.phase_wait.holders),
            "resource_key": snap.phase_wait.resource_key,
            "group": snap.phase_wait.group, "operation": snap.phase_wait.operation,
        }
        if snap.phase_wait.kind == "WAITING_GROUP_LOCK":
            group_waiting.append(item)
        elif snap.phase_wait.kind == "WAITING_VERIFY_SLOT":
            verify_waiting.append(item)
        elif snap.phase_wait.kind == "WAITING_MERGE_LOCK":
            merge_waiting.append(item)
        elif snap.phase_wait.kind == "PRE_VERIFY_MERGE_WAIT":
            pre_verify_waiting.append(item)
    return PhaseLockSnapshot(
        group_active=probe_operation_locks(mgr), group_waiting=group_waiting,
        verify_limit=verify_limit, verify_active=mgr.probe_verify_slots(verify_limit),
        verify_waiting=verify_waiting, merge_active=mgr.probe_all_merge_locks(),
        merge_waiting=merge_waiting, pre_verify_merge_waiting=pre_verify_waiting,
    ).to_dict()


def workspace_status(state: RunState) -> dict[str, Any] | None:
    binding, pending = state.paseo_workspace, state.pending_dispatch
    if not binding and not pending:
        return None
    fields = ("project_id", "workspace_id", "title", "root", "path", "phase", "archive_status", "error", "recovery")
    return {
        **{k: getattr(binding, k, None) for k in fields},
        "pending_dispatch": {
            "stage": pending.stage.value, "round_num": pending.round_num,
            "substep": pending.substep.value if pending.substep else None,
        } if pending else None,
    }


def build_run_status_payload(st: RunState, repo_cfg: RepoConfig | None = None, *, obs: Observation | None = None, proof: TargetProof | None = None) -> dict[str, Any]:
    """Build single-run CLI status payload including phase_wait, concurrency metrics, and review_budget."""
    esc = (
        {"code": st.escalation.code, "reason": st.escalation.reason, "paused_from_state": st.escalation.paused_from_state.value, "evidence_paths": st.escalation.evidence_paths, "suggested_actions": st.escalation.suggested_actions}
        if st.escalation else None
    )
    act = (
        {"agent_id": st.active_agent.agent_id, "state": st.active_agent.state.value, "round_num": st.active_agent.round_num}
        if st.active_agent else None
    )
    execution = describe_execution(st, obs or Observation())
    view = build_progress(st, repo_cfg or RepoConfig(name=st.repo_name, root="."),
                          confidence=execution.confidence)
    if obs and execution.agent_id and (not proof or proof.status == "unknown"):
        proof = TargetProof(parent=obs.parent)
    return {
        "navigation": navigation(st, execution, proof),
        "management_mode": st.management_mode or "project", "execution": asdict(execution),
        "progress": {
            "summary": view.summary,
            "tables": render_progress_tables(view, max_chars=1500),
            "limits_source": "config" if repo_cfg else "defaults",
        },
        "pr_number": st.pr_number,
        "ok": True, "run_id": st.run_id, "repo": st.repo_name, "state": st.state.value,
        "pr_url": st.pr_url, "head_sha": st.head_sha, "depends_on": st.depends_on,
        "queued_at": st.queued_at, "queue_block_reason": st.queue_block_reason,
        "resume_target_state": st.resume_target_state.value if st.resume_target_state else None,
        "phase_wait": st.phase_wait.to_dict() if st.phase_wait else None,
        "concurrency_metrics": st.concurrency_metrics.to_public_dict(),
        "budgets": st.budgets.to_dict(),
        "review_budget": build_review_budget_summary(st, repo_cfg),
        "stage_archives": [
            {key: getattr(row, key) for key in ("agent_id", "stage", "substep", "round_num", "kind",
                                               "decision", "reason", "paseo", "codex", "retry_reason")}
            for row in st.stage_archives
        ],
        "escalation": esc, "active_agent": act, "paseo_workspace": workspace_status(st),
        "origin_agent_id": st.origin_agent_id, "caller_agent_id": st.caller_agent_id,
        "updated_at": st.updated_at,
    }


def load_run_status(run_dir: Path, *, config_path: Path | None = None) -> dict[str, Any]:
    """Load state.json, resolve RepoConfig when available, and return the status payload."""
    store = RunStore(run_dir)
    st = store.load_state()
    intake: IntakeSpec | None = None
    if store.intake_path.is_file():
        with suppress(StoreCorruptionError, OSError, ValueError):
            intake = store.load_intake()
    candidates: list[str] = []
    if intake is not None:
        if intake.target_repo.root:
            candidates.append(intake.target_repo.root)
        if intake.target_repo.name:
            candidates.append(intake.target_repo.name)
    if st.repo_name:
        candidates.append(st.repo_name)
    repo_cfg: RepoConfig | None = None
    seen: set[str] = set()
    for target in candidates:
        if target in seen:
            continue
        seen.add(target)
        try:
            repo_cfg = load_repo_config(target, user_config_path=config_path)
            break
        except ConfigError as exc:
            if not str(exc).startswith("Unknown repository or non-existent directory:"):
                raise
    obs, proof = read_observation(store, st), TargetProof()
    if repo_cfg and st.paseo_workspace:
        obs, proof = observe_target(st, repo_cfg, PaseoRunner(), obs=obs)
    return {**build_run_status_payload(st, repo_cfg, obs=obs, proof=proof), "title": intake.title if intake else None}
