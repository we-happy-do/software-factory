"""L4 offline stub adapters activated solely by FACTORY_TEST_STUB_MODE=1."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from factory import models


class StubRunner:
    """Offline stub runner activated solely by FACTORY_TEST_STUB_MODE=1."""

    def __init__(self) -> None:
        self.sent_messages: list[tuple[str, str, str]] = []

    def launch(self, spec: models.AgentLaunchSpec) -> str:
        return "stub-agent-1" if spec.prompt else "stub-agent-0"

    def wait(self, agent_id: str, timeout_sec: int) -> models.AgentStatus:
        return models.AgentStatus(agent_id, "idle", 0, {"timeout": timeout_sec})

    def inspect(self, agent_id: str) -> models.AgentStatus:
        return models.AgentStatus(agent_id, "idle", 0)

    def logs(self, agent_id: str, tail: int = 40) -> str:
        return f"[stub] agent={agent_id} tail={tail}\n"

    def stop(self, agent_id: str) -> None:
        return None

    def archive(self, agent_id: str) -> None:
        return None

    def send_message(self, agent_id: str, message: str, *, behavior: str = "queue") -> None:
        self.sent_messages.append((agent_id, message, behavior))


class StubSCM:
    """Offline stub SCM adapter activated solely by FACTORY_TEST_STUB_MODE=1."""

    def find_open_pr(self, repo_root: Path, head_branch: str) -> models.PRSnapshot | None:
        del repo_root, head_branch
        return None

    def create_or_update_pr(
        self,
        repo_root: Path,
        base_branch: str,
        head_branch: str,
        title: str,
        body: str,
        *,
        expected_pr: models.PRSnapshot | None = None,
        create_only: bool = False,
        attachments: Sequence[Path] = (),
    ) -> models.PRSnapshot:
        del repo_root, body, expected_pr, create_only, attachments
        return models.PRSnapshot(
            1,
            "https://example.invalid/pr/1",
            "OPEN",
            "0" * 40,
            head_branch,
            base_branch,
            title=title,
        )

    def get_pr_status(self, repo_root: Path, pr_number: int) -> models.PRSnapshot:
        del repo_root
        return models.PRSnapshot(
            pr_number, f"https://example.invalid/pr/{pr_number}", "OPEN", "0" * 40
        )

    def get_ci_status(self, repo_root: Path, pr_number: int, head_sha: str) -> models.CIStatus:
        del repo_root, pr_number
        return models.CIStatus(head_sha=head_sha, state="SUCCESS", summary="stub ci pass")

    def merge_pr(
        self,
        repo_root: Path,
        pr_number: int,
        method: str,
        delete_branch: bool,
        expected_head_sha: str | None = None,
    ) -> str:
        del repo_root, pr_number, method, delete_branch, expected_head_sha
        return "0" * 40
