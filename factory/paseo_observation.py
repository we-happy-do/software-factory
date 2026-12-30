"""Read-only display validation. Never save reconciled state or contact an unproven endpoint."""
from __future__ import annotations

import time
from copy import deepcopy
from dataclasses import replace

from factory.engine_dispatch import _reconcile
from factory.engine_workspace import verify_binding
from factory.execution import Observation, describe_execution
from factory.models import RepoConfig, RunState
from factory.navigation import TargetProof, segment
from factory.runner import paseo_payloads as payloads
from factory.runner.paseo import PaseoRunner
from factory.states import PAUSED_STATES, TERMINAL_STATES


def _inspect_target(st, snapshot, agent, obs, proof):
    active = st.active_agent
    if not active or not active.dispatch_token or not segment(active.agent_id):
        return obs, proof
    ref, inspected = _reconcile(st, snapshot)
    raw = inspected.raw
    if (agent.archived_at or agent.status != inspected.status or agent.waiting_on != 0
            or (agent.background_work and any(agent.background_work.values()))
            or payloads.server_identity(raw) != proof.server_id
            or payloads.field_value(raw, "WorkspaceId", "workspaceId", "workspace_id") != proof.workspace_id
            or not payloads.active_inspection(raw, inspected.status)):
        return replace(obs, consistent=False), proof
    parent = payloads.native_parent(raw, st.origin_agent_id)
    proof = replace(proof, parent=parent)
    name = payloads.native_title(raw)
    updated = replace(obs, agent_name=name, agent_status=inspected.status, fresh=True,
                      observed_at=inspected.observed_at)
    if describe_execution(st, updated).agent_id != ref.agent_id:
        return updated, proof
    return updated, replace(proof, agent_id=ref.agent_id if parent == "verified" else None)


def observe_target(st: RunState, cfg: RepoConfig, runner: PaseoRunner, *,
                   obs: Observation | None = None) -> tuple[Observation, TargetProof]:
    """Consume a single immutable inventory only when the adapter can safely supply one."""
    obs = obs or Observation()
    if st.state in PAUSED_STATES | TERMINAL_STATES:
        return obs, TargetProof("inactive")
    binding = st.paseo_workspace
    if not binding or not segment(binding.server_id) or not segment(binding.workspace_id):
        return obs, TargetProof()
    deadline = time.monotonic() + 1.0
    try:
        snapshot = runner.readonly_snapshot(deadline)
        if snapshot is None:
            return obs, TargetProof()
        copy = deepcopy(st)
        if (binding.archive_status != "pending" or binding.error or binding.run_id != st.run_id
                or runner.target_key() != binding.target_key or snapshot.server_id != binding.server_id):
            raise ValueError("target mismatch")
        ws = verify_binding(copy, cfg, snapshot)
        if (not ws.aliases_consistent or ws.server_id != binding.server_id or ws.accessible is not True
                or ws.status not in {"ready", "done"} or ws.path != binding.path):
            raise ValueError("workspace unavailable")
        agents = snapshot.list_agents()
        if any(not a.aliases_consistent for a in agents):
            raise ValueError("ambiguous agent inventory")
        members = [a for a in agents if a.workspace_id == ws.id]
        if (len(members) != len(binding.agent_ids) or len(set(binding.agent_ids)) != len(members)
                or {a.id for a in members} != set(binding.agent_ids)
                or any(a.cwd != binding.path or a.background or a.labels.get("factory_run") != st.run_id
                       or not segment(a.id) for a in members)):
            raise ValueError("membership mismatch")
        proof = TargetProof("verified", ws.server_id, ws.id)
        result = obs, proof
        if st.active_agent:
            try:
                agent = next(a for a in members if a.id == st.active_agent.agent_id)
                result = _inspect_target(copy, snapshot, agent, obs, proof)
            except Exception:
                result = replace(obs, consistent=False), proof
        if (runner.target_key() != binding.target_key or snapshot.server_id != binding.server_id
                or time.monotonic() > deadline):
            return obs, TargetProof()
        return result
    except Exception:
        return replace(obs, consistent=False), TargetProof("unavailable")
