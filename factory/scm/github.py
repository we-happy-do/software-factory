"""L3 GitHubAdapter — the sole module permitted to invoke the `gh` CLI."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from factory.models import VALID_MERGE_METHODS, CIStatus, PRSnapshot
from factory.scm.base import SCMError
from factory.scm.github_helpers import (
    _ACTIONS_JOB_ID_RE,
    _ACTIONS_RUN_ID_RE,
    _PR_URL_NUM_RE,
    _TRANSIENT_GH_RE,
    _classify_check_entry,
    _latest_checks,
    _parse_pr_snapshot,
    _pr_matches_create,
    _pr_matches_edit,
    _truncate_log_tail,
)

_PR_JSON_FIELDS = "number,url,state,isDraft,headRefName,baseRefName,headRefOid,mergeable,mergeStateStatus,title,body"
_GH_RETRY_BACKOFFS: tuple[float, ...] = (0.5, 1.5)


def _is_transient_gh_output(proc: subprocess.CompletedProcess[str]) -> bool:
    return (
        proc.returncode != 0
        and _TRANSIENT_GH_RE.search(f"{proc.stderr or ''}\n{proc.stdout or ''}") is not None
    )


class GitHubAdapter:
    """SCMAdapter implementation backed by the GitHub `gh` CLI."""

    def __init__(
        self,
        *,
        binary: str = "gh",
        log_tail_lines: int = 80,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.binary = binary
        self.log_tail_lines = log_tail_lines
        self._sleep = sleep_fn

    def _run_gh(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout: int | None = 120,
        retry: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        delays = _GH_RETRY_BACKOFFS if retry else ()
        for attempt in range(len(delays) + 1):
            try:
                proc = subprocess.run(
                    [self.binary, *args],
                    cwd=str(cwd) if cwd is not None else None,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired as exc:
                raise SCMError(
                    f"gh {' '.join(args[:2])} timed out after {timeout}s", code="SCM_TIMEOUT"
                ) from exc
            except OSError as exc:
                raise SCMError(f"gh CLI unavailable: {exc}", code="SCM_UNAVAILABLE") from exc
            if attempt < len(delays) and _is_transient_gh_output(proc):
                self._sleep(delays[attempt])
                continue
            return proc
        raise AssertionError("unreachable")

    def _run_gh_mutating(
        self,
        args: list[str],
        *,
        cwd: Path,
        action: str,
        code: str,
        readback: Callable[[], Any],
        readback_on_any_error: bool = False,
        abort_on_readback_error: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str] | None, Any]:
        """Run a mutating `gh` command; read back remote state on transient errors and retry up to 2x."""

        def _probe() -> Any:
            try:
                return readback()
            except SCMError:
                if abort_on_readback_error:
                    raise
                return None

        for attempt in range(len(_GH_RETRY_BACKOFFS) + 1):
            try:
                proc = self._run_gh(args, cwd=cwd, retry=False)
            except SCMError as exc:
                if exc.code == "SCM_TIMEOUT" and (found := _probe()) is not None:
                    return None, found
                raise
            if proc.returncode == 0:
                return proc, None
            transient = _is_transient_gh_output(proc)
            if (transient or readback_on_any_error) and (found := _probe()) is not None:
                return None, found
            if transient and attempt < len(_GH_RETRY_BACKOFFS):
                self._sleep(_GH_RETRY_BACKOFFS[attempt])
                if abort_on_readback_error and (found := _probe()) is not None:
                    return None, found
                continue
            self._require_ok(proc, action=action, code=code)
        raise AssertionError("unreachable")

    def _require_ok(
        self, proc: subprocess.CompletedProcess[str], *, action: str, code: str
    ) -> None:
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip() or "no stderr"
            raise SCMError(f"gh {action} failed (rc={proc.returncode}): {detail}", code=code)

    def _parse_json(self, stdout: str, *, action: str) -> Any:
        stripped = stdout.strip()
        if not stripped:
            raise SCMError(f"Empty JSON output from gh {action}", code="SCM_PARSE_ERROR")
        try:
            return json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise SCMError(
                f"Malformed JSON from gh {action}: {stripped[:200]!r}", code="SCM_PARSE_ERROR"
            ) from exc

    def _fetch_failed_log_tail(self, repo_root: Path, *selector: str) -> str:
        try:
            proc = self._run_gh(
                ["run", "view", *selector, "--log-failed"], cwd=repo_root, timeout=60
            )
        except SCMError:
            return ""
        if proc.returncode != 0:
            return ""
        combined = proc.stdout.strip() or proc.stderr.strip()
        return _truncate_log_tail(combined, self.log_tail_lines) if combined else ""

    def _required_names(self, repo_root: Path, branch: str) -> set[str]:
        """Best-effort ruleset diagnostics. Only GitHub can clear a blocked PR."""
        if not branch:
            return set()
        endpoint = "repos/{owner}/{repo}/rules/branches/" + quote(branch, safe="")
        query = '[.[] | select(.type == "required_status_checks") | .parameters.required_status_checks[].context]'
        try:
            proc = self._run_gh(["api", endpoint, "--jq", query], cwd=repo_root, timeout=15)
            if proc.returncode == 0:
                names = self._parse_json(proc.stdout, action="api branch rules")
                if isinstance(names, list):
                    return {name for name in names if isinstance(name, str) and name}
        except SCMError:
            pass
        return set()

    def find_open_pr(self, repo_root: Path, head_branch: str) -> PRSnapshot | None:
        """Locate an existing open PR for `head_branch`, or return None."""
        proc = self._run_gh(
            ["pr", "list", "--head", head_branch, "--state", "open", "--json", _PR_JSON_FIELDS],
            cwd=repo_root,
        )
        self._require_ok(proc, action="pr list", code="PR_QUERY_FAILED")
        items = self._parse_json(proc.stdout, action="pr list")
        if not isinstance(items, list):
            raise SCMError("gh pr list did not return a JSON list", code="SCM_PARSE_ERROR")
        if not items:
            return None
        for item in items:
            if isinstance(item, Mapping) and item.get("headRefName") == head_branch:
                return _parse_pr_snapshot(item)
        if not isinstance(items[0], Mapping):
            raise SCMError("gh pr list element is not an object", code="SCM_PARSE_ERROR")
        return _parse_pr_snapshot(items[0])

    def create_or_update_pr(
        self,
        repo_root: Path,
        base_branch: str,
        head_branch: str,
        title: str,
        body: str,
        *,
        expected_pr: PRSnapshot | None = None,
        create_only: bool = False,
        attachments: Sequence[Path] = (),
    ) -> PRSnapshot:
        """Idempotently update an existing open PR or create a new one for `head_branch`."""
        resolved_attachments: list[Path] = []
        for item in attachments:
            resolved = Path(item).expanduser().resolve()
            if not resolved.is_file():
                raise SCMError(
                    f"Attachment file not found or not a regular file: {resolved}",
                    code="ATTACHMENT_NOT_FOUND",
                )
            resolved_attachments.append(resolved)
        attach_args = [arg for p in resolved_attachments for arg in ("--attach", str(p))]

        norm_base = base_branch.strip().removeprefix("origin/")
        existing = self.find_open_pr(repo_root, head_branch)
        if create_only and existing is not None:
            raise SCMError("分支已出现新 PR，请重试", code="PR_UPDATE_FAILED")

        def _check_expected(cur: PRSnapshot | None) -> None:
            if expected_pr is not None and (
                cur is None
                or cur.number != expected_pr.number
                or cur.state != "OPEN"
                or cur.head_branch != head_branch
                or cur.body != expected_pr.body
                or cur.head_sha != expected_pr.head_sha
            ):
                raise SCMError(
                    "原 PR 已关闭、被替换、版本或正文已变化，请重试", code="PR_UPDATE_FAILED"
                )

        _check_expected(existing)
        if existing is not None:
            if existing.base_branch.strip().removeprefix("origin/") != norm_base:
                raise SCMError(
                    f"Existing open PR #{existing.number} targets {existing.base_branch!r}, expected {norm_base!r}",
                    code="PR_BASE_MISMATCH",
                )
            title_args = [] if expected_pr is not None else ["--title", title]

            def _edit_ok(cur: PRSnapshot) -> bool:
                return _pr_matches_edit(
                    cur,
                    existing=existing,
                    head_branch=head_branch,
                    title=title,
                    body=body,
                    expected_pr=expected_pr,
                    resolved_attachments=resolved_attachments,
                    raw_attachments=attachments,
                )

            def _read_edited() -> PRSnapshot | None:
                try:
                    cur = self.get_pr_status(repo_root, existing.number)
                except SCMError as exc:
                    if expected_pr is not None:
                        raise SCMError(
                            f"编辑后回读 PR 状态失败，已停止重试: {exc}", code="PR_UPDATE_FAILED"
                        ) from exc
                    raise
                if _edit_ok(cur):
                    return cur
                if expected_pr is not None:
                    _check_expected(cur)
                return None

            _, found = self._run_gh_mutating(
                ["pr", "edit", str(existing.number), *title_args, "--body", body, *attach_args],
                cwd=repo_root,
                action="pr edit",
                code="PR_UPDATE_FAILED",
                readback=_read_edited,
                abort_on_readback_error=(expected_pr is not None),
            )
            if isinstance(found, PRSnapshot):
                return found
            cur = self.get_pr_status(repo_root, existing.number)
            if not _edit_ok(cur):
                raise SCMError("编辑后回读 PR 状态或正文与预期不符", code="PR_UPDATE_FAILED")
            return cur

        def _create_ok(cur: PRSnapshot) -> bool:
            return _pr_matches_create(
                cur,
                head_branch=head_branch,
                norm_base=norm_base,
                body=body,
                resolved_attachments=resolved_attachments,
                raw_attachments=attachments,
            )

        def _read_created() -> PRSnapshot | None:
            cur = self.find_open_pr(repo_root, head_branch)
            return cur if cur is not None and _create_ok(cur) else None

        proc, found = self._run_gh_mutating(
            [
                "pr",
                "create",
                "--base",
                norm_base,
                "--head",
                head_branch,
                "--title",
                title,
                "--body",
                body,
                *attach_args,
            ],
            cwd=repo_root,
            action="pr create",
            code="PR_CREATE_FAILED",
            readback=_read_created,
        )
        if isinstance(found, PRSnapshot):
            return found
        assert proc is not None
        match = _PR_URL_NUM_RE.search(proc.stdout)
        created = (
            self.get_pr_status(repo_root, int(match.group(1)))
            if match
            else self.find_open_pr(repo_root, head_branch)
        )
        if created is None:
            raise SCMError(
                f"PR created for {head_branch!r} but could not resolve PR number from output",
                code="PR_CREATE_FAILED",
            )
        if not _create_ok(created):
            raise SCMError("创建后回读 PR 状态或附件正文与预期不符", code="PR_CREATE_FAILED")
        return created

    def get_pr_status(self, repo_root: Path, pr_number: int) -> PRSnapshot:
        """Fetch current PR state, head SHA, and mergeability metadata."""
        proc = self._run_gh(
            ["pr", "view", str(pr_number), "--json", _PR_JSON_FIELDS], cwd=repo_root
        )
        self._require_ok(proc, action="pr view", code="PR_VIEW_FAILED")
        data = self._parse_json(proc.stdout, action="pr view")
        if not isinstance(data, Mapping):
            raise SCMError("gh pr view did not return a JSON object", code="SCM_PARSE_ERROR")
        return _parse_pr_snapshot(data)

    def get_ci_status(self, repo_root: Path, pr_number: int, head_sha: str) -> CIStatus:
        """Inspect PR status checks and attach truncated failed Actions run logs."""
        proc = self._run_gh(
            [
                "pr",
                "view",
                str(pr_number),
                "--json",
                "statusCheckRollup,headRefOid,mergeStateStatus,baseRefName",
            ],
            cwd=repo_root,
        )
        observed_at = datetime.now(timezone.utc).isoformat()
        self._require_ok(proc, action="pr view checks", code="CI_QUERY_FAILED")
        data = self._parse_json(proc.stdout, action="pr view checks")
        if not isinstance(data, Mapping):
            raise SCMError("gh pr view checks did not return a JSON object", code="SCM_PARSE_ERROR")

        actual_sha = str(data.get("headRefOid") or "").strip()
        observed = actual_sha if isinstance(data.get("headRefOid"), str) else None
        if actual_sha and head_sha.strip() and actual_sha != head_sha.strip():
            return CIStatus(
                head_sha=head_sha,
                observed_head_sha=observed,
                observed_at=observed_at,
                state="PENDING",
                summary=f"Waiting for PR headRefOid ({actual_sha}) to match {head_sha}",
            )

        passed_names: list[str] = []
        pending_names: list[str] = []
        failed_entries: list[dict[str, Any]] = []
        log_cache: dict[str, str] = {}

        for raw_entry in _latest_checks(data.get("statusCheckRollup")):
            category, name, detail_status, url = _classify_check_entry(raw_entry)
            if category == "pass":
                passed_names.append(name)
            elif category == "pending":
                pending_names.append(name)
            else:
                fail_item: dict[str, Any] = {"name": name, "status": detail_status, "url": url}
                job_match = _ACTIONS_JOB_ID_RE.search(url)
                run_match = _ACTIONS_RUN_ID_RE.search(url)
                if run_match:
                    run_id = run_match.group(1)
                    fail_item["run_id"] = run_id
                    selectors = [(f"run:{run_id}", (run_id,))]
                    if job_match:
                        job_id = job_match.group(2)
                        fail_item["job_id"] = job_id
                        selectors.insert(0, (f"job:{job_id}", ("--job", job_id)))
                    for key, selector in selectors:
                        if key not in log_cache:
                            log_cache[key] = self._fetch_failed_log_tail(repo_root, *selector)
                        if log_cache[key]:
                            fail_item["log_tail"] = log_cache[key]
                            break
                failed_entries.append(fail_item)

        passed_count = len(passed_names)
        total = passed_count + len(pending_names) + len(failed_entries)
        merge_state = str(data.get("mergeStateStatus") or "").strip().upper()
        if failed_entries:
            failed_names = ", ".join(item["name"] for item in failed_entries)
            state = "FAILURE"
            summary = f"{len(failed_entries)}/{total} checks failed: {failed_names}"
        elif pending_names:
            state = "PENDING"
            summary = f"{len(pending_names)}/{total} checks pending: {', '.join(pending_names)}"
        elif merge_state in {"BLOCKED", "UNKNOWN"}:
            state = "PENDING"
            summary = f"Waiting for GitHub merge requirements (mergeStateStatus={merge_state})"
            if merge_state == "BLOCKED":
                required = self._required_names(repo_root, str(data.get("baseRefName") or ""))
                pending_names = sorted(required.difference(passed_names))
                if pending_names:
                    total += len(pending_names)
                    summary += f"; missing required checks: {', '.join(pending_names)}"
        else:
            state = "SUCCESS"
            summary = f"All {total} status checks passed" if total else "No status checks reported"

        return CIStatus(
            head_sha=head_sha,
            observed_head_sha=observed,
            observed_at=observed_at,
            state=state,
            total_checks=total,
            passed_checks=passed_count,
            failed_checks=failed_entries,
            pending_checks=pending_names,
            summary=summary,
        )

    def merge_pr(
        self,
        repo_root: Path,
        pr_number: int,
        method: str,
        delete_branch: bool,
        expected_head_sha: str | None = None,
    ) -> str:
        """Merge a pull request using `method` and return the resulting merge commit SHA."""
        del delete_branch
        norm_method = method.strip().lower()
        if norm_method not in VALID_MERGE_METHODS:
            raise SCMError(
                f"Unsupported merge method {method!r}; expected one of {sorted(VALID_MERGE_METHODS)}",
                code="INVALID_MERGE_METHOD",
            )
        args = ["pr", "merge", str(pr_number), f"--{norm_method}"]
        if expected_head_sha and expected_head_sha.strip():
            args.extend(["--match-head-commit", expected_head_sha.strip()])

        self._run_gh_mutating(
            args,
            cwd=repo_root,
            action="pr merge",
            code="PR_MERGE_FAILED",
            readback=lambda: (
                True
                if self.get_pr_status(repo_root, pr_number).state.strip().upper() == "MERGED"
                else None
            ),
            readback_on_any_error=True,
        )

        view_proc = self._run_gh(
            ["pr", "view", str(pr_number), "--json", "mergeCommit"], cwd=repo_root
        )
        self._require_ok(view_proc, action="pr view mergeCommit", code="PR_MERGE_FAILED")
        data = self._parse_json(view_proc.stdout, action="pr view mergeCommit")
        merge_commit = data.get("mergeCommit") if isinstance(data, Mapping) else None
        oid = merge_commit.get("oid") if isinstance(merge_commit, Mapping) else None
        if not isinstance(oid, str) or not oid.strip():
            raise SCMError(
                f"PR #{pr_number} merged but mergeCommit.oid missing in gh pr view output",
                code="PR_MERGE_FAILED",
            )
        return oid.strip()

    def check_auth_health(self) -> tuple[bool, str]:
        """Verify GitHub CLI authentication readiness."""
        try:
            proc = self._run_gh(["auth", "status"], timeout=20)
        except SCMError as exc:
            return False, str(exc)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip() or "not authenticated"
            return False, f"gh auth status failed (rc={proc.returncode}): {detail}"
        return True, "gh authenticated"
