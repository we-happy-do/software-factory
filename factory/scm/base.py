"""L0 SCMAdapter Protocol and structured SCMError."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from factory.models import CIStatus, PRSnapshot, UploadedAsset


class SCMError(RuntimeError):
    """Structured error raised by SCMAdapter implementations."""

    def __init__(self, message: str, *, code: str = "SCM_ERROR") -> None:
        self.code = code
        super().__init__(message)


@runtime_checkable
class SCMAdapter(Protocol):
    """Abstract SCM platform adapter protocol (implemented in L3)."""

    def find_open_pr(self, repo_root: Path, head_branch: str) -> PRSnapshot | None:
        """Locate an existing open PR for head_branch, or None if absent."""
        ...

    def create_or_update_pr(
        self,
        repo_root: Path,
        base_branch: str,
        head_branch: str,
        title: str,
        body: str,
        *,
        expected_pr: PRSnapshot | None = None, create_only: bool = False,
    ) -> PRSnapshot:
        """Guard updates by snapshot (including head and body), or require absence with create_only."""
        ...

    def get_pr_status(self, repo_root: Path, pr_number: int) -> PRSnapshot:
        """Fetch current PR state, head SHA, and mergeability metadata."""
        ...

    def get_ci_status(self, repo_root: Path, pr_number: int, head_sha: str) -> CIStatus:
        """Fetch aggregated CI check status for pr_number at head_sha."""
        ...

    def upload_evidence(
        self,
        png_paths: list[Path],
        gist_id: str | None = None,
        description: str = "",
    ) -> tuple[str, list[UploadedAsset]]:
        """Upload binary PNG evidence assets, returning (gist_id, assets)."""
        ...

    def merge_pr(
        self,
        repo_root: Path,
        pr_number: int,
        method: str,
        delete_branch: bool,
        expected_head_sha: str | None = None,
    ) -> str:
        """Merge pr_number using method (optionally guarded by expected_head_sha) and return merge SHA."""
        ...
