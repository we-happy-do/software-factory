"""Stage evidence, persisted routing decisions and fail-closed Paseo reconciliation."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from pathlib import Path

from factory.archive_models import StageArchive
from factory.context_pack import stage_config_key
from factory.engine_workspace import _checkout, verify_cleanup_binding
from factory.models import AgentStatus, RepoConfig, RunState
from factory.runner.base import AgentRunner, RunnerError
from factory.runner.paseo import PaseoRunner
from factory.runner.paseo_payloads import Agent, check_activity
from factory.states import PAUSED_STATES, State
from factory.store import RunStore, StoreCorruptionError

_UNCERTAIN = "PASEO_DISPATCH_UNCERTAIN"
_RECOVERY = "核对原 daemon、工作区、Agent 标签和执行目录，恢复唯一可核验记录后 resume。无法确认时请人工检查后 abort。"
_RUNNING_AGENT_STATUSES = {"initializing", "running", "queued", "starting", "pending", "in_progress", "active", "busy"}
_FAILED_AGENT_STATUSES = {"error", "failed", "crashed", "killed"}
_SETTLED = {"idle", "completed", "closed", "done", "stopped", "success"} | _FAILED_AGENT_STATUSES


def _uncertain(state: RunState) -> RunnerError:
    recovery = _RECOVERY
    if state.pending_dispatch and state.pending_dispatch.receipt_conflict:
        recovery = "启动回执与派发证据冲突，无法自动续接。请人工核对原 daemon 和 Agent，安全停止后 abort。"
    if state.paseo_workspace:
        state.paseo_workspace.error, state.paseo_workspace.recovery = _UNCERTAIN, recovery
    return RunnerError(recovery, code=_UNCERTAIN)


def _check_inspection(
    state: RunState,
    inspected: AgentStatus,
    aid: str,
    labels: dict[str, str] | None = None,
    *,
    allow_background: bool = False,
) -> None:
    raw = inspected.raw
    if labels is not None:
        for key in ("Labels", "labels"):
            if key in raw and raw[key] != labels:
                raise _uncertain(state)
    if inspected.agent_id != aid or inspected.status.lower() not in _RUNNING_AGENT_STATUSES | _SETTLED:
        raise _uncertain(state)
    binding = state.paseo_workspace
    ids = [raw[k] for k in ("Id", "id", "AgentId", "agentId", "agent_id") if k in raw]
    paths = [raw[k] for k in ("Cwd", "cwd") if k in raw]
    if any(value != aid for value in ids) or any(path != state.worktree_path for path in paths):
        raise _uncertain(state)
    if binding and (
        not ids or not paths
        or (binding.server_id and any(value != binding.server_id for key, value in raw.items()
                                     if key.replace("_", "").lower() == "serverid"))
        or any(raw[k] != binding.workspace_id for k in ("WorkspaceId", "workspaceId", "workspace_id") if k in raw)
        or (not allow_background and any(raw[k] is not False for k in ("Background", "background") if k in raw))
    ):
        raise _uncertain(state)


def _inventory(state: RunState, runner: PaseoRunner) -> list[Agent]:
    binding = state.paseo_workspace
    agents = runner.list_agents()
    tokens = [a.labels.get("factory_dispatch") for a in agents]
    for agent in agents:
        if agent.id in binding.agent_ids and (
            not agent.aliases_consistent or tokens.count(agent.labels.get("factory_dispatch")) != 1
        ):
            raise ValueError("Duplicate dispatch token")
    return sorted(
        (
            a
            for a in agents
            if a.id in binding.agent_ids
            or a.workspace_id == binding.workspace_id
            or Path(a.cwd).resolve().is_relative_to(binding.path)
        ),
        key=lambda a: a.id,
    )


def _has_result_evidence(store: RunStore | None, agent: Agent) -> bool:
    if store is None:
        return False
    stage = agent.labels.get("factory_stage", "")
    round_str = agent.labels.get("factory_round", "")
    if not re.fullmatch(r"[a-z0-9_]+", stage) or not round_str.isdigit() or int(round_str) <= 0:
        return False
    path = store.results_dir / f"{stage}-r{round_str}.json"
    if not path.is_file():
        return False
    try:
        RunStore.read_json_strict(path)
        return True
    except (OSError, ValueError, StoreCorruptionError):
        return False


def _members(
    state: RunState,
    runner: PaseoRunner,
    *,
    attention: bool = False,
    strict: bool = False,
    store: RunStore | None = None,
) -> list[Agent]:
    binding = state.paseo_workspace
    expected = set(binding.agent_ids)
    seen = set()
    members = _inventory(state, runner)
    if attention and not members:
        raise ValueError("Unexplained workspace attention")
    for agent in members:
        has_evidence = any(
            row.agent_id == agent.id
            and row.token == agent.labels.get("factory_dispatch")
            and row.workspace_id == binding.workspace_id
            and agent.labels.get("factory_stage") == stage_config_key(row.stage, row.substep)
            and agent.labels.get("factory_round") == str(row.round_num)
            for row in state.stage_archives
        ) or _has_result_evidence(store, agent)
        status = agent.status.lower()
        allow_bg = has_evidence and status in {"idle", "completed", "closed"}
        if (
            agent.id not in expected
            or agent.id in seen
            or state.protects(agent.id)
            or not agent.aliases_consistent
            or agent.workspace_id != binding.workspace_id
            or agent.cwd != binding.path
            or agent.labels.get("factory_run") != state.run_id
            or not agent.labels.get("factory_dispatch")
            or binding.dispatch_tokens.get(agent.id, agent.labels["factory_dispatch"]) != agent.labels["factory_dispatch"]
            or (agent.background and not allow_bg)
            or (status not in {"idle", "closed", "error"} and not (allow_bg and status == "completed"))
        ):
            raise ValueError("Unsafe workspace member")
        for row in state.stage_archives:
            if row.agent_id == agent.id and (
                row.token != agent.labels["factory_dispatch"] or row.workspace_id != binding.workspace_id
                or agent.labels.get("factory_stage") != stage_config_key(row.stage, row.substep)
                or agent.labels.get("factory_round") != str(row.round_num)
            ):
                raise ValueError("Changed dispatch evidence")
        inspected = runner.inspect(agent.id)
        if strict and (
            not {"Archived", "ArchivedAt", "PendingPermissions"} <= inspected.raw.keys()
            or (
                agent.status != ("closed" if agent.archived_at else "idle")
                and not (allow_bg and not agent.archived_at and status == "completed")
            )
        ):
            raise ValueError("Incomplete stage inspection")
        _check_inspection(state, inspected, agent.id, agent.labels, allow_background=allow_bg)
        if inspected.status.lower() != status:
            raise ValueError("Agent status changed")
        check_activity(
            agent, inspected.raw, archived=binding.archive_status == "archived",
            attention=attention, allow_background=allow_bg,
        )
        seen.add(agent.id)
    if seen != expected or len(seen) != len(binding.agent_ids):
        raise ValueError("Incomplete membership")
    return members


def _check_run(store: RunStore, state: RunState, cfg: RepoConfig, runner: AgentRunner) -> None:
    intake = store.load_intake()
    binding = state.paseo_workspace
    if (
        not binding
        or not isinstance(runner, PaseoRunner)
        or intake.run_id != state.run_id
        or store.run_dir.name != state.run_id
        or Path(intake.target_repo.root).resolve() != Path(cfg.root).resolve()
        or binding.run_id != state.run_id
        or binding.path != state.worktree_path
        or binding.target_key != runner.target_key()
        or binding.phase != "bound"
        or not binding.workspace_id
        or binding.workspace_id != binding.receipt_id
    ):
        raise ValueError("Invalid cleanup identity")


def _evidence(store: RunStore, token: str) -> str:
    return f"results/archive-{hashlib.sha256(token.encode()).hexdigest()}.json"


def _encode(raw: dict) -> bytes:
    return json.dumps(raw, sort_keys=True, allow_nan=False).encode()


def _enabled(st: RunState, cfg: RepoConfig) -> bool:
    return cfg.runner.archive_agent_on_done if st.archive_agent_on_done is None else st.archive_agent_on_done


def _write_evidence_snapshot(target: Path, raw: dict) -> None:
    RunStore.write_json_atomic(target, raw)


def capture_candidate(store: RunStore, cfg: RepoConfig, st: RunState, runner: AgentRunner,
                      raw: dict, kind: str) -> None:
    """Called before a validator can clear active_agent and persist a UI checkpoint."""
    active, binding = st.active_agent, st.paseo_workspace
    paseo = isinstance(runner, PaseoRunner)
    if not active or not _enabled(st, cfg) or (paseo and (
        not binding or not active.dispatch_token
        or binding.dispatch_tokens.get(active.agent_id) != active.dispatch_token
    )):
        return
    token = active.dispatch_token or uuid.uuid4().hex
    ref = _evidence(store, token)
    data = _encode(raw)
    target = store.run_dir / ref
    if target.is_file():
        if _encode(RunStore.read_json_strict(target)) != data:
            raise ValueError("已有阶段归档证据与当轮内容冲突")
    else:
        _write_evidence_snapshot(target, raw)
    if any(r.token == token for r in st.stage_archives):
        return
    status = str(raw.get("status", "")).lower().strip()
    if status == "failed" and kind == "verifying_audit" and not (
        any(str(d).strip() for d in raw.get("defects") or []) or str(raw.get("summary", "")).strip()
    ):
        status = "unproven"
    st.stage_archives.append(StageArchive(
        active.agent_id, active.state, active.substep, active.round_num,
        binding.workspace_id if binding else None, token, str(store.run_dir / ref),
        hashlib.sha256(data).hexdigest(), status, kind,
    ))


def decide_archives(st: RunState, previous: State, history_size: int) -> None:
    """Only a completed engine step can authorize its pending candidates."""
    transition = st.history[-1] if len(st.history) > history_size else {}
    routed = (transition.get("from") == previous.value and transition.get("to") == st.state.value
              and st.state not in PAUSED_STATES and not st.active_agent and not st.pending_dispatch)
    for i, row in enumerate(st.stage_archives):
        if row.decision != "pending":
            continue
        row.decision, row.reason = "held", "保留现场，未确认有效后继"
        row.awaiting_decision = (
            row.status == "needs_human" and st.state == State.WAITING_HUMAN
            and transition.get("from") == row.stage.value and transition.get("to") == State.WAITING_HUMAN.value
        )
        if not routed or row.stage != previous:
            continue
        if previous == State.REVIEWING and not row.status and (
            (transition.get("event"), st.state) in {
                ("review_passed", State.CI_WAITING), ("review_failed", State.RESOLVING),
            }
        ):
            row.status = "completed"
        success = row.status in {"passed", "completed", "ok"} or (
            previous == State.RESOLVING and row.status in {"resolved", "dismissed_only", "no_actionable_changes"}
        )
        repair = row.status == "failed" and (
            (row.kind in {"verifying_audit", "verifying_visual"}
             and st.state in {State.IMPLEMENTING, State.LOCAL_FIXING, State.CI_FIXING})
            or (row.kind == "verifying_visual" and any(
                other.kind == row.kind and other.status == "passed" for other in st.stage_archives[i+1:]
            ))
        )
        if success or repair:
            row.decision, row.reason = "eligible", transition["event"]
            for old in st.stage_archives[:i]:
                if (old.decision == "held" and old.stage == row.stage and old.kind == row.kind
                        and old.workspace_id == row.workspace_id and old.awaiting_decision
                        and old.agent_id != row.agent_id and old.token != row.token):
                    old.awaiting_decision = False
                    old.decision, old.reason = "eligible", "同阶段已完成新的裁决结果"


def _evidence_ok(store: RunStore, row: StageArchive) -> bool:
    ref = _evidence(store, row.token)
    target = store.run_dir / ref
    return (row.result_path == str(target) and
            hashlib.sha256(_encode(RunStore.read_json_strict(target))).hexdigest() == row.sha256)


def _observe(store: RunStore, cfg: RepoConfig, st: RunState, runner: PaseoRunner, row: StageArchive) -> Agent:
    _check_run(store, st, cfg, runner)
    binding = st.paseo_workspace
    if (not st.created_worktree_by_factory or row.workspace_id != binding.workspace_id
            or binding.dispatch_tokens.get(row.agent_id) != row.token
            or binding.archive_status not in {"pending", "failed", "archived", "done"}):
        raise ValueError("Unsafe ownership")
    archived = binding.archive_status in {"archived", "done"}
    if archived:
        if any(w.id == binding.workspace_id or str(Path(w.path).resolve()) == binding.path
               for w in runner.list_workspaces()):
            raise ValueError("Archived workspace still visible")
    else:
        ws = verify_cleanup_binding(st, cfg, runner)
        if ws.status not in {"done", "attention"}:
            raise ValueError("Unsafe workspace")
    members = _members(st, runner, strict=True, store=store)
    if archived and any(not m.archived_at for m in members):
        raise ValueError("Unconfirmed workspace closure")
    agent, = [m for m in members if m.id == row.agent_id]
    if not archived and verify_cleanup_binding(st, cfg, runner) != ws:
        raise ValueError("Changed workspace")
    if members != _inventory(st, runner) or not _evidence_ok(store, row):
        raise ValueError("Changed membership or evidence")
    if not archived:
        _checkout(st, cfg)
    return agent


def _reconcile_one(store: RunStore, cfg: RepoConfig, st: RunState, runner: AgentRunner, row: StageArchive) -> None:
    if st.protects(row.agent_id) or not _evidence_ok(store, row):
        raise ValueError("Protected object or missing evidence")
    if not isinstance(runner, PaseoRunner):
        if row.workspace_id or st.paseo_workspace or row.paseo != "pending":
            return
        row.paseo = "archiving"
        store.save_state(st)
        runner.archive(row.agent_id)
        row.paseo = "confirmed"
        return
    _check_run(store, st, cfg, runner)
    before, = [agent for agent in _inventory(st, runner) if agent.id == row.agent_id]
    if before.archived_at or row.receipt:
        before = _observe(store, cfg, st, runner, row)
    else:
        if before.status != "idle" or st.paseo_workspace.archive_status not in {"pending", "failed"}:
            raise ValueError("Not idle")
        row.paseo = "archiving"
        store.save_state(st)
        if _observe(store, cfg, st, runner, row) != before:
            raise ValueError("Preflight changed")
        row.receipt = runner.archive_stage(row.agent_id)
        store.save_state(st)
        before = _observe(store, cfg, st, runner, row)
    if row.receipt and before.archived_at == row.receipt and before.status == "closed":
        row.paseo, row.retry_reason = "confirmed", ""
    else:
        row.paseo, row.retry_reason = "uncertain", "归档回执缺失或与清单不符，请核对原代理"


def reconcile_archives(store: RunStore, cfg: RepoConfig, st: RunState, runner: AgentRunner,
                       *, retry: bool = False) -> None:
    """Under worker lock only. Never infer an acknowledgement from disappearance."""
    if st.active_agent or st.pending_dispatch or st.state in PAUSED_STATES:
        return
    if not _enabled(st, cfg):
        return
    for row in st.stage_archives:
        if row.decision != "eligible" or row.paseo not in {"pending", "archiving", "uncertain", "failed"}:
            continue
        try:
            if store.load_state() != st:
                return
            binding = st.paseo_workspace
            prior = (binding.error, binding.recovery) if binding else None
            try:
                _reconcile_one(store, cfg, st, runner, row)
            except Exception as exc:
                if isinstance(exc, RunnerError) and exc.code == "ARCHIVE_FAILED":
                    row.paseo = "failed"
                elif row.paseo == "archiving":
                    row.paseo = "uncertain"
                row.retry_reason = "无法确认归属、活动或回执，保留现场并在下次安全边界复核"
            finally:
                if binding:
                    binding.error, binding.recovery = prior
            store.save_state(st)
        except Exception:
            return
