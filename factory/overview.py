"""Aggregate only tasks visible within the requested scope."""

from __future__ import annotations

import argparse
import os
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from factory.execution import Observation, describe_execution
from factory.execution_probe import read_observation
from factory.models import RepoConfig, RunState
from factory.navigation import TargetProof, navigation
from factory.overview_store import directory, iter_managed_runs, queue_entries, read_object
from factory.progress import build_progress, display_text
from factory.queue_store import is_pid_alive
from factory.states import PAUSED_STATES, TERMINAL_STATES, State
from factory.store import RunStore


def _observation(path: Path, st: RunState):
    with directory(path) as fd:
        try:
            data = read_object(fd, "execution.json")
        except (OSError, ValueError, RecursionError):
            data = None
        if RunState.from_dict(read_object(fd, "state.json")) != st:
            raise ValueError("snapshot changed")
        return read_observation(RunStore(path), st, dir_fd=fd, data=data)


def _cleanup_pending(st: RunState, root: Path) -> bool:
    if st.state not in TERMINAL_STATES:
        return False
    if any(row.decision == "eligible" and row.paseo != "confirmed" for row in st.stage_archives):
        return True
    if st.paseo_workspace:
        return st.paseo_workspace.archive_status != "done"
    if st.active_agent or st.pending_dispatch:
        return True
    if not st.created_worktree_by_factory:
        return False
    # Never probe arbitrary paths from state. Uncertain ownership needs human review.
    owned = root / ".worktrees" / f"factory-{st.run_id}"
    if st.worktree_path != str(owned):
        return True
    try:
        with directory(owned):
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _row(st, intake, cfg, path, args, entries):
    binding = st.paseo_workspace
    cleanup = _cleanup_pending(st, Path(intake.target_repo.root))
    entry = entries.get(st.run_id)
    dispatched = (entry and entry.run_id == st.run_id and entry.run_dir == path and entry.repo_name == st.repo_name
                  and entry.dispatched_pid and entry.dispatched_at)
    leased = (st.state == State.QUEUED and dispatched and type(entry.dispatched_pid) is int
              and entry.dispatched_pid < 2**31 and is_pid_alive(entry.dispatched_pid))
    pending = bool(st.state in PAUSED_STATES or cleanup or (
        st.state == State.QUEUED and not leased and st.queue_block_reason))
    if args.pending:
        if not pending:
            return None
    elif not args.history and st.state in TERMINAL_STATES | {State.INTAKE, State.DESIGNING}:
        return None

    obs = _observation(Path(path), st)
    if st.state == State.DESIGN_FROZEN and not args.history and not (
        dispatched or st.queued_at or obs.worker == "alive"
    ):
        return None

    # Free-form diagnostics can contain other sessions' blocker IDs and paths.
    public = replace(st, escalation=None, last_error_summary=None)
    if leased and not (obs.worker == "alive" and obs.fresh and obs.consistent and obs.action == "setup"):
        obs = Observation(fresh=True, consistent=True, queue_reason="lease", observed_at=entry.dispatched_at)
    execution = describe_execution(public, obs)
    proof = TargetProof(parent=obs.parent) if execution.agent_id else None
    issue = None
    if cleanup:
        issue = "待清理"
    elif st.state in PAUSED_STATES:
        issue = execution.action
    elif pending:
        issue = "排队受阻"
    row = dict(
        project=st.repo_name, title=display_text(intake.title, 36), run_id=st.run_id,
        run_dir=path, state=st.state.value, updated_at=st.updated_at, pending=pending,
        execution=asdict(execution), issue=issue, workspace=binding.title if binding else None,
        navigation=navigation(public, execution, proof), management_mode=st.management_mode or "project",
        limits_source="config" if cfg else "fallback",
    )
    if args.budgets:
        config = cfg or RepoConfig(st.repo_name, intake.target_repo.root)
        row["budgets"] = [
            dict(label=label, used=used, limit=limit, remaining=max(0, limit - used))
            for label, used, limit in build_progress(st, config).quotas
        ]
    return row


def _titles(rows):
    counts = Counter(row["title"] for row in rows)
    used = set(counts)
    for row in rows:
        base = row["title"]
        if counts[base] < 2:
            continue
        rid = row["run_id"]
        for length in range(min(4, len(rid)), len(rid) + 1):
            label = f"{base} · {rid[-length:]}"
            if label not in used:
                break
        else:
            label = f"{base} · {rid} · {row['project']}"
            index = 1
            while label in used:
                index += 1
                label = f"{base} · {rid} · {index}"
        row["title"] = label
        used.add(label)


def run_overview(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    scope = "repo" if args.repo is not None else "all" if args.all else "origin"
    origin = os.environ.get("PASEO_AGENT_ID", "").strip()
    if scope == "origin" and not origin:
        return 1, dict(ok=False, error_code="SCOPE_REQUIRED", message="未识别发起会话，请指定 --repo 或 --all")
    warnings = Counter()
    rows = []
    try:
        config = Path(args.config).expanduser().absolute() if args.config is not None else None
    except (ValueError, RuntimeError):
        return 1, dict(ok=False, error_code="CONFIG_UNAVAILABLE")
    entries = None
    for st, intake, cfg, path in iter_managed_runs(config, args.repo):
        if st is None:
            if path in {"CONFIG_UNAVAILABLE", "REPO_NOT_REGISTERED"}:
                return 1, dict(ok=False, error_code=path)
            warnings[path] += 1
            continue
        if scope == "origin" and (st.origin_agent_id or "").strip() != origin:
            continue
        if entries is None:
            try:
                entries = queue_entries(config)
            except Exception:
                warnings["QUEUE_UNAVAILABLE"] += 1
                entries = {}
        try:
            if row := _row(st, intake, cfg, path, args, entries):
                rows.append(row)
        except Exception:
            warnings["INVALID_RUN"] += 1
    rows.sort(key=lambda r: (r["run_id"], r["run_dir"]))
    rows.sort(key=lambda r: r["updated_at"], reverse=True)
    rows.sort(key=lambda r: (not r["pending"], r["project"]))
    _titles(rows)
    return 0, dict(ok=True, scope=scope, count=len(rows), runs=rows,
                   partial=bool(warnings), warnings=dict(warnings))
