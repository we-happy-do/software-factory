"""L3 GitHubAdapter — the sole module permitted to invoke the `gh` CLI."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from factory.git_ops import GitError, check_git_credential_for_host, push_files_to_gist_repo
from factory.models import VALID_MERGE_METHODS, CIStatus, PRSnapshot, UploadedAsset
from factory.scm.base import SCMError

_PR_JSON_FIELDS = "number,url,state,isDraft,headRefName,baseRefName,headRefOid,mergeable,mergeStateStatus,title,body"
_PR_URL_NUM_RE = re.compile(r"/pull/(\d+)\b")
_GIST_URL_RE = re.compile(r"https://gist\.github\.com/(?:([^/\s]+)/)?([0-9a-fA-F]+)\b")
_ACTIONS_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)\b")
_ACTIONS_JOB_ID_RE = re.compile(r"/actions/runs/(\d+)/job/(\d+)\b")
_GIST_SCOPE_RE = re.compile(r"\bgist\b", re.IGNORECASE)
_TRANSIENT_GH_RE = re.compile(
    r"\b(?:unexpected\s+eof|eof|connection\s+reset|connection\s+refused|broken\s+pipe|"
    r"tls\s+handshake\s+timeout|i/o\s+timeout|timed\s+out|bad\s+gateway|"
    r"service\s+unavailable|gateway\s+timeout|http\s*50[234]|"
    r"could\s+not\s+resolve\s+host|temporary\s+failure\s+in\s+name\s+resolution)\b",
    re.IGNORECASE,
)
_GH_RETRY_BACKOFFS: tuple[float, ...] = (0.5, 1.5)
_PASS_CONCLUSIONS: frozenset[str] = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_PENDING_STATUS_STATES: frozenset[str] = frozenset({"PENDING", "EXPECTED", ""})
_MAX_LOG_TAIL_CHARS = 8000


def _is_transient_gh_output(proc: subprocess.CompletedProcess[str]) -> bool:
    return proc.returncode != 0 and _TRANSIENT_GH_RE.search(f"{proc.stderr or ''}\n{proc.stdout or ''}") is not None


class EvidenceUploadError(SCMError):
    """SCMError preserving created `gist_id` so the engine can reuse it on retry."""

    def __init__(self, message: str, *, gist_id: str | None = None, code: str = "EVIDENCE_UPLOAD_FAILED") -> None:
        super().__init__(message, code=code)
        self.gist_id = gist_id


def _parse_pr_snapshot(data: Mapping[str, Any]) -> PRSnapshot:
    raw_num, raw_url = data.get("number"), data.get("url")
    if isinstance(raw_num, bool) or not isinstance(raw_num, int) or raw_num <= 0:
        raise SCMError(f"PR JSON missing valid number: {data!r}", code="PR_PARSE_ERROR")
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise SCMError(f"PR JSON missing valid url: {data!r}", code="PR_PARSE_ERROR")
    return PRSnapshot(
        number=raw_num, url=raw_url.strip(), state=str(data.get("state") or "OPEN"),
        head_sha=str(data.get("headRefOid") or ""), head_branch=str(data.get("headRefName") or ""),
        base_branch=str(data.get("baseRefName") or "main"), is_draft=bool(data.get("isDraft", False)),
        mergeable=str(data.get("mergeable") or "UNKNOWN"), merge_state_status=str(data.get("mergeStateStatus") or "UNKNOWN"),
        title=str(data.get("title") or ""), body=str(data.get("body") or ""),
    )


def _active_account_scope_lines(output: str) -> list[str]:
    """Return `Token scopes:` lines scoped to active accounts (or all lines for single-account output)."""
    lines = output.splitlines()
    if not any("active account:" in ln.lower() for ln in lines):
        return [ln for ln in lines if "token scopes:" in ln.lower()]
    blocks: list[list[str]] = []
    cur: list[str] = []
    for ln in lines:
        if "logged in to " in ln.lower() and cur:
            blocks.append(cur)
            cur = [ln]
        else:
            cur.append(ln)
    if cur:
        blocks.append(cur)
    active_scopes: list[str] = []
    for blk in blocks:
        if any(re.search(r"active account:\s*true\b", ln, re.IGNORECASE) for ln in blk):
            active_scopes.extend(ln for ln in blk if "token scopes:" in ln.lower())
    return active_scopes


def _truncate_log_tail(text: str, max_lines: int) -> str:
    lines = text.splitlines()
    tail = "\n".join(lines[-max_lines:]) if max_lines > 0 else text
    return tail[-_MAX_LOG_TAIL_CHARS:]


def _latest_checks(rollup: Any) -> list[Mapping[str, Any]]:
    latest: dict[tuple[str | None, str], tuple[str, Mapping[str, Any]]] = {}
    for entry in rollup if isinstance(rollup, list) else []:
        if not isinstance(entry, Mapping):
            continue
        key = (None, entry["context"]) if "context" in entry else (entry.get("workflowName") or "", entry.get("name"))
        times = (entry.get(field) for field in ("completedAt", "startedAt", "createdAt"))
        timestamp = next((t for t in times if t and t != "0001-01-01T00:00:00Z"), "")
        if key not in latest or timestamp >= latest[key][0]:
            latest[key] = timestamp, entry
    return [entry for _, entry in latest.values()]


def _classify_check_entry(entry: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """Return (category: pass|pending|fail, name, detail_status, url) for a rollup entry."""
    name = str(entry.get("name") or entry.get("context") or "unknown")
    url = str(entry.get("detailsUrl") or entry.get("targetUrl") or entry.get("link") or "")

    if "bucket" in entry:
        bucket = str(entry.get("bucket") or "").strip().lower()
        state = str(entry.get("state") or bucket).upper()
        if bucket in {"pass", "skipping"}:
            return "pass", name, state, url
        if bucket in {"fail", "cancel"}:
            return "fail", name, state, url
        return "pending", name, state, url

    if "status" in entry or "conclusion" in entry:
        status_u = str(entry.get("status") or "").strip().upper()
        concl_u = str(entry.get("conclusion") or "").strip().upper()
        if status_u != "COMPLETED" and not concl_u:
            return "pending", name, status_u or "PENDING", url
        if concl_u in _PASS_CONCLUSIONS:
            return "pass", name, concl_u, url
        return "fail", name, concl_u or status_u or "FAILURE", url

    state_u = str(entry.get("state") or "").strip().upper()
    if state_u == "SUCCESS":
        return "pass", name, state_u, url
    if state_u in _PENDING_STATUS_STATES:
        return "pending", name, state_u or "PENDING", url
    return "fail", name, state_u, url


class GitHubAdapter:
    """SCMAdapter implementation backed by the GitHub `gh` CLI and L1 `git_ops`."""

    def __init__(self, *, binary: str = "gh", log_tail_lines: int = 80, sleep_fn: Callable[[float], None] = time.sleep) -> None:
        self.binary = binary
        self.log_tail_lines = log_tail_lines
        self._sleep = sleep_fn

    def _run_gh(self, args: list[str], *, cwd: Path | None = None, timeout: int | None = 120, retry: bool = True) -> subprocess.CompletedProcess[str]:
        delays = _GH_RETRY_BACKOFFS if retry else ()
        for attempt in range(len(delays) + 1):
            try:
                proc = subprocess.run([self.binary, *args], cwd=str(cwd) if cwd is not None else None, capture_output=True, text=True, check=False, timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                raise SCMError(f"gh {' '.join(args[:2])} timed out after {timeout}s", code="SCM_TIMEOUT") from exc
            except OSError as exc:
                raise SCMError(f"gh CLI unavailable: {exc}", code="SCM_UNAVAILABLE") from exc
            if attempt < len(delays) and _is_transient_gh_output(proc):
                self._sleep(delays[attempt])
                continue
            return proc
        raise AssertionError("unreachable")

    def _run_gh_mutating(
        self, args: list[str], *, cwd: Path, action: str, code: str, readback: Callable[[], Any],
        readback_on_any_error: bool = False, abort_on_readback_error: bool = False,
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

    def _require_ok(self, proc: subprocess.CompletedProcess[str], *, action: str, code: str) -> None:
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
            raise SCMError(f"Malformed JSON from gh {action}: {stripped[:200]!r}", code="SCM_PARSE_ERROR") from exc

    def _resolve_login(self, *, gist_id: str | None = None) -> str:
        try:
            proc = self._run_gh(["api", "user", "--jq", ".login"], timeout=30)
        except SCMError as exc:
            if gist_id:
                raise EvidenceUploadError(str(exc), gist_id=gist_id) from exc
            raise
        if proc.returncode != 0 or not proc.stdout.strip():
            detail = (proc.stderr or proc.stdout or "").strip() or "empty login"
            raise EvidenceUploadError(f"Failed to resolve GitHub login via gh api user: {detail}", gist_id=gist_id)
        return proc.stdout.strip().splitlines()[0].strip()

    def _fetch_failed_log_tail(self, repo_root: Path, *selector: str) -> str:
        try:
            proc = self._run_gh(["run", "view", *selector, "--log-failed"], cwd=repo_root, timeout=60)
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
        proc = self._run_gh(["pr", "list", "--head", head_branch, "--state", "open", "--json", _PR_JSON_FIELDS], cwd=repo_root)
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
        self, repo_root: Path, base_branch: str, head_branch: str, title: str, body: str,
        *, expected_pr: PRSnapshot | None = None, create_only: bool = False,
    ) -> PRSnapshot:
        """Idempotently update an existing open PR or create a new one for `head_branch`."""
        norm_base = base_branch.strip().removeprefix("origin/")
        existing = self.find_open_pr(repo_root, head_branch)
        if create_only and existing is not None:
            raise SCMError("分支已出现新 PR，请重试", code="PR_UPDATE_FAILED")
        def _check_expected(cur: PRSnapshot | None) -> None:
            if expected_pr is not None and (
                cur is None or cur.number != expected_pr.number or cur.state != "OPEN"
                or cur.head_branch != head_branch or cur.body != expected_pr.body or cur.head_sha != expected_pr.head_sha
            ):
                raise SCMError("原 PR 已关闭、被替换、版本或正文已变化，请重试", code="PR_UPDATE_FAILED")

        _check_expected(existing)
        if existing is not None:
            if existing.base_branch.strip().removeprefix("origin/") != norm_base:
                raise SCMError(f"Existing open PR #{existing.number} targets {existing.base_branch!r}, expected {norm_base!r}", code="PR_BASE_MISMATCH")
            title_args = [] if expected_pr is not None else ["--title", title]

            def _read_edited() -> PRSnapshot | None:
                try:
                    cur = self.get_pr_status(repo_root, existing.number)
                except SCMError as exc:
                    if expected_pr is not None:
                        raise SCMError(f"编辑后回读 PR 状态失败，已停止重试: {exc}", code="PR_UPDATE_FAILED") from exc
                    raise
                if expected_pr is not None:
                    if cur.number == expected_pr.number and cur.state == "OPEN" and cur.head_branch == head_branch and cur.head_sha == expected_pr.head_sha and cur.body == body:
                        return cur
                    _check_expected(cur)
                    return None
                return cur if cur.body == body and cur.title == title else None

            _, found = self._run_gh_mutating(
                ["pr", "edit", str(existing.number), *title_args, "--body", body],
                cwd=repo_root, action="pr edit", code="PR_UPDATE_FAILED",
                readback=_read_edited, abort_on_readback_error=(expected_pr is not None),
            )
            return found if found is not None else self.get_pr_status(repo_root, existing.number)

        proc, found = self._run_gh_mutating(
            ["pr", "create", "--base", norm_base, "--head", head_branch, "--title", title, "--body", body],
            cwd=repo_root, action="pr create", code="PR_CREATE_FAILED",
            readback=lambda: self.find_open_pr(repo_root, head_branch),
        )
        if found is not None:
            return found
        assert proc is not None
        match = _PR_URL_NUM_RE.search(proc.stdout)
        if match:
            return self.get_pr_status(repo_root, int(match.group(1)))
        located = self.find_open_pr(repo_root, head_branch)
        if located is None:
            raise SCMError(f"PR created for {head_branch!r} but could not resolve PR number from output", code="PR_CREATE_FAILED")
        return located

    def get_pr_status(self, repo_root: Path, pr_number: int) -> PRSnapshot:
        """Fetch current PR state, head SHA, and mergeability metadata."""
        proc = self._run_gh(["pr", "view", str(pr_number), "--json", _PR_JSON_FIELDS], cwd=repo_root)
        self._require_ok(proc, action="pr view", code="PR_VIEW_FAILED")
        data = self._parse_json(proc.stdout, action="pr view")
        if not isinstance(data, Mapping):
            raise SCMError("gh pr view did not return a JSON object", code="SCM_PARSE_ERROR")
        return _parse_pr_snapshot(data)

    def get_ci_status(self, repo_root: Path, pr_number: int, head_sha: str) -> CIStatus:
        """Inspect PR status checks and attach truncated failed Actions run logs."""
        proc = self._run_gh(
            ["pr", "view", str(pr_number), "--json", "statusCheckRollup,headRefOid,mergeStateStatus,baseRefName"],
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
                head_sha=head_sha, observed_head_sha=observed, observed_at=observed_at, state="PENDING",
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
            head_sha=head_sha, observed_head_sha=observed, observed_at=observed_at, state=state,
            total_checks=total, passed_checks=passed_count, failed_checks=failed_entries,
            pending_checks=pending_names, summary=summary,
        )

    def upload_evidence(self, png_paths: list[Path], gist_id: str | None = None, description: str = "") -> tuple[str, list[UploadedAsset]]:
        """Upload binary PNG evidence via secret Gist Git push, reusing `gist_id` if provided."""
        if not png_paths:
            raise EvidenceUploadError("png_paths must be non-empty", gist_id=gist_id)
        target_gist_id = gist_id.strip() if isinstance(gist_id, str) and gist_id.strip() else ""
        resolved_paths: list[Path] = []
        seen_names: set[str] = set()
        for item in png_paths:
            resolved = Path(item).expanduser().resolve()
            if not resolved.is_file():
                raise EvidenceUploadError(f"Evidence file not found or not a regular file: {resolved}", gist_id=target_gist_id or None)
            if resolved.name in seen_names:
                raise EvidenceUploadError(f"Duplicate evidence filename in upload batch: {resolved.name!r}", gist_id=target_gist_id or None)
            seen_names.add(resolved.name)
            resolved_paths.append(resolved)
        desc, owner = description.strip() or "Software Factory UI verification evidence", ""

        if not target_gist_id:
            with tempfile.TemporaryDirectory(prefix="factory-gist-init-") as tmp_dir:
                readme = Path(tmp_dir) / "README.md"
                readme.write_text(f"# UI Verification Evidence\n\n{desc}\n", encoding="utf-8")
                proc = self._run_gh(["gist", "create", "--desc", desc, str(readme)], timeout=60, retry=False)
            self._require_ok(proc, action="gist create", code="EVIDENCE_UPLOAD_FAILED")
            match = _GIST_URL_RE.search(proc.stdout)
            if not match:
                raise EvidenceUploadError(f"Could not parse gist_id from gh gist create output: {proc.stdout!r}", gist_id=None)
            owner, target_gist_id = (match.group(1) or "").strip(), match.group(2).strip()

        if not owner:
            owner = self._resolve_login(gist_id=target_gist_id)

        try:
            commit_sha = push_files_to_gist_repo(f"https://gist.github.com/{target_gist_id}.git", resolved_paths, desc)
        except GitError as exc:
            raise EvidenceUploadError(f"Failed to push PNG evidence to gist {target_gist_id}: {exc}", gist_id=target_gist_id) from exc

        assets = [
            UploadedAsset(
                filename=path.name, commit_sha=commit_sha, gist_id=target_gist_id,
                raw_url=f"https://gist.githubusercontent.com/{owner}/{target_gist_id}/raw/{commit_sha}/{quote(path.name)}",
            )
            for path in resolved_paths
        ]
        return target_gist_id, assets

    def merge_pr(self, repo_root: Path, pr_number: int, method: str, delete_branch: bool, expected_head_sha: str | None = None) -> str:
        """Merge a pull request using `method` and return the resulting merge commit SHA."""
        del delete_branch
        norm_method = method.strip().lower()
        if norm_method not in VALID_MERGE_METHODS:
            raise SCMError(f"Unsupported merge method {method!r}; expected one of {sorted(VALID_MERGE_METHODS)}", code="INVALID_MERGE_METHOD")
        args = ["pr", "merge", str(pr_number), f"--{norm_method}"]
        if expected_head_sha and expected_head_sha.strip():
            args.extend(["--match-head-commit", expected_head_sha.strip()])

        self._run_gh_mutating(
            args, cwd=repo_root, action="pr merge", code="PR_MERGE_FAILED",
            readback=lambda: True if self.get_pr_status(repo_root, pr_number).state.strip().upper() == "MERGED" else None,
            readback_on_any_error=True,
        )

        view_proc = self._run_gh(["pr", "view", str(pr_number), "--json", "mergeCommit"], cwd=repo_root)
        self._require_ok(view_proc, action="pr view mergeCommit", code="PR_MERGE_FAILED")
        data = self._parse_json(view_proc.stdout, action="pr view mergeCommit")
        merge_commit = data.get("mergeCommit") if isinstance(data, Mapping) else None
        oid = merge_commit.get("oid") if isinstance(merge_commit, Mapping) else None
        if not isinstance(oid, str) or not oid.strip():
            raise SCMError(f"PR #{pr_number} merged but mergeCommit.oid missing in gh pr view output", code="PR_MERGE_FAILED")
        return oid.strip()

    def check_auth_health(self, require_gist_push: bool = False) -> tuple[bool, str]:
        """Verify GitHub CLI authentication and optional active-account `gist` scope / credential readiness."""
        try:
            proc = self._run_gh(["auth", "status"], timeout=20)
        except SCMError as exc:
            return False, str(exc)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip() or "not authenticated"
            return False, f"gh auth status failed (rc={proc.returncode}): {detail}"
        combined = f"{proc.stdout}\n{proc.stderr}"
        if require_gist_push:
            scope_lines = _active_account_scope_lines(combined)
            if scope_lines and not any(_GIST_SCOPE_RE.search(line) for line in scope_lines):
                return False, "gh active account token is missing 'gist' scope required for gist_git evidence upload"
            try:
                login = self._resolve_login()
            except SCMError as exc:
                return False, str(exc)
            cred_ok, cred_msg = check_git_credential_for_host("gist.github.com")
            return (True, f"gh authenticated as {login} with gist_git evidence readiness") if cred_ok else (False, cred_msg)
        return True, "gh authenticated"
