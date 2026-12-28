"""L0 AgentRunner Protocol and structured RunnerError."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from factory.models import AgentLaunchSpec, AgentStatus


class RunnerError(RuntimeError):
    """Structured error raised by AgentRunner implementations."""

    def __init__(self, message: str, *, code: str = "RUNNER_ERROR") -> None:
        self.code = code
        super().__init__(message)


@runtime_checkable
class AgentRunner(Protocol):
    """Abstract top-level agent runner protocol (implemented in L3)."""

    def launch(self, spec: AgentLaunchSpec) -> str:
        """Start an agent session asynchronously and return its agent_id."""
        ...

    def wait(self, agent_id: str, timeout_sec: int) -> AgentStatus:
        """Block until the agent settles or timeout_sec elapses."""
        ...

    def inspect(self, agent_id: str) -> AgentStatus:
        """Return the current status of an existing agent session."""
        ...

    def logs(self, agent_id: str, tail: int = 40) -> str:
        """Fetch the tail of the agent's execution logs."""
        ...

    def stop(self, agent_id: str) -> None:
        """Terminate an active agent session."""
        ...

    def archive(self, agent_id: str) -> None:
        """Archive a finished agent session."""
        ...
