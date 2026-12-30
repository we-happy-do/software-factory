"""Display-only location and routes. No audited client/version combinations yet."""
from __future__ import annotations

import re
from dataclasses import dataclass

from factory.execution import ExecutionView
from factory.models import RunState
from factory.progress import STAGE_LABELS, display_text
from factory.states import PAUSED_STATES, TERMINAL_STATES

CAPABILITIES: frozenset[str] = frozenset()


@dataclass(frozen=True)
class TargetProof:
    status: str = "unknown"
    server_id: str | None = None
    workspace_id: str | None = None
    agent_id: str | None = None
    parent: str = "unknown"


def segment(value: str | None) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{8,128}", value) is not None


class _Routes(dict[str, str]):
    def __init__(self, proof: TargetProof):
        super().__init__()
        self.proof = proof


def callback_links(st: RunState, execution: ExecutionView, routes: dict[str, str] | None) -> dict[str, str]:
    """Rebuild allowed destinations from the original proof, ignoring injected strings."""
    if not isinstance(routes, _Routes) or execution.confidence != "confirmed":
        return {}
    allowed = navigation(st, execution, routes.proof)["links"]
    return {key: url for key, url in allowed.items() if routes.get(key) == url}


def links(proof: TargetProof, capabilities: frozenset[str]) -> dict[str, str]:
    if proof.status != "verified" or not segment(proof.server_id) or not segment(proof.workspace_id):
        return {}
    base = f"paseo://h/{proof.server_id}"
    routes = _Routes(proof)
    if "workspace" in capabilities:
        routes["workspace"] = f"{base}/workspace/{proof.workspace_id}"
    if "agent" in capabilities and proof.parent == "verified" and segment(proof.agent_id):
        routes["agent"] = f"{base}/agent/{proof.agent_id}"
    return routes


def navigation(st: RunState, execution: ExecutionView, proof: TargetProof | None = None) -> dict:
    proof = proof or TargetProof()
    binding = st.paseo_workspace
    parts = [st.repo_name, STAGE_LABELS.get(st.state, execution.action.split("：")[0])]
    if binding:
        parts.extend([binding.project_id, binding.title, binding.workspace_id])
    if execution.agent_id:
        parts.append(execution.agent_id)
    location = " · ".join(display_text(p, max(128, len(p))).replace("://", "：//") for p in parts if p)
    if st.state in PAUSED_STATES | TERMINAL_STATES:
        proof = TargetProof("inactive")
    routes = links(proof, CAPABILITIES)
    if not binding or proof.workspace_id != binding.workspace_id or binding.server_id != proof.server_id:
        routes.clear()
    if proof.agent_id != execution.agent_id:
        routes.pop("agent", None)
    return {"status": proof.status, "parent": proof.parent, "location": location, "links": routes,
            "reason": "" if routes else "未核实当前访问条件或客户端支持，请按文本定位"}
