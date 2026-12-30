"""Persisted evidence and independent outcomes for one dispatch."""

from dataclasses import dataclass

from factory.model_base import SerializableModel
from factory.states import State, VerifySubstep


@dataclass
class StageArchive(SerializableModel):
    agent_id: str
    stage: State
    substep: VerifySubstep | None
    round_num: int
    workspace_id: str | None
    token: str
    result_path: str
    sha256: str
    status: str
    kind: str
    decision: str = "pending"
    reason: str = ""
    paseo: str = "pending"
    codex: str = "unobservable"
    receipt: str | None = None
    retry_reason: str = ""
    awaiting_decision: bool = False
