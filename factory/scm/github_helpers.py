"""L3 pure parsing and verification helpers for GitHubAdapter (zero CLI or subprocess calls)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from factory.models import PRSnapshot
from factory.scm.base import SCMError

_PR_URL_NUM_RE = re.compile(r"/pull/(\d+)\b")
_ACTIONS_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)\b")
_ACTIONS_JOB_ID_RE = re.compile(r"/actions/runs/(\d+)/job/(\d+)\b")
_BLOCK_MARKERS: tuple[str, ...] = (
    "<!-- factory-design-diagrams:start -->",
    "<!-- factory-design-diagrams:end -->",
    "<!-- factory-ui:start -->",
    "<!-- factory-ui:end -->",
)
_TRANSIENT_GH_RE = re.compile(
    r"\b(?:unexpected\s+eof|eof|connection\s+reset|connection\s+refused|broken\s+pipe|"
    r"tls\s+handshake\s+timeout|i/o\s+timeout|timed\s+out|bad\s+gateway|"
    r"service\s+unavailable|gateway\s+timeout|http\s*50[234]|"
    r"could\s+not\s+resolve\s+host|temporary\s+failure\s+in\s+name\s+resolution)\b",
    re.IGNORECASE,
)
_PASS_CONCLUSIONS: frozenset[str] = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_PENDING_STATUS_STATES: frozenset[str] = frozenset({"PENDING", "EXPECTED", ""})
_MAX_LOG_TAIL_CHARS = 8000


def _body_matches_after_attach(
    actual_body: str,
    expected_body: str,
    resolved_attachments: Sequence[Path],
    raw_attachments: Sequence[Path] = (),
    *,
    previous_body: str | None = None,
) -> bool:
    if not resolved_attachments:
        return actual_body == expected_body
    if any(expected_body.count(m) != actual_body.count(m) for m in _BLOCK_MARKERS):
        return False
    seen: set[str] = set()
    candidates: list[str] = []
    for p in (*resolved_attachments, *raw_attachments):
        for cand in (str(p), p.as_posix()):
            if cand and cand not in seen:
                seen.add(cand)
                if cand in actual_body:
                    return False
                if cand in expected_body:
                    candidates.append(cand)
    if previous_body is not None and actual_body == previous_body:
        return False
    if candidates:
        candidates.sort(key=len, reverse=True)
        placeholder_re = re.compile("|".join(re.escape(c) for c in candidates))
        parts: list[str] = []
        pos = 0
        for m in placeholder_re.finditer(expected_body):
            parts.append(re.escape(expected_body[pos : m.start()]))
            parts.append(r"""(https?://[^\s)"'<>]+)""")
            pos = m.end()
        parts.append(re.escape(expected_body[pos:]))
        matched = re.fullmatch("".join(parts), actual_body)
        if matched is None:
            return False
        if previous_body is not None and any(url in previous_body for url in matched.groups()):
            return False
    return True


def _pr_matches_edit(
    cur: PRSnapshot,
    *,
    existing: PRSnapshot,
    head_branch: str,
    title: str,
    body: str,
    expected_pr: PRSnapshot | None,
    resolved_attachments: Sequence[Path],
    raw_attachments: Sequence[Path] = (),
) -> bool:
    if cur.number != existing.number or cur.state != "OPEN" or cur.head_branch != head_branch:
        return False
    if expected_pr is not None:
        if cur.number != expected_pr.number or cur.head_sha != expected_pr.head_sha:
            return False
    elif cur.title != title:
        return False
    return _body_matches_after_attach(
        cur.body, body, resolved_attachments, raw_attachments, previous_body=existing.body
    )


def _pr_matches_create(
    cur: PRSnapshot,
    *,
    head_branch: str,
    norm_base: str,
    body: str,
    resolved_attachments: Sequence[Path],
    raw_attachments: Sequence[Path] = (),
) -> bool:
    if (
        cur.state != "OPEN"
        or cur.head_branch != head_branch
        or cur.base_branch.strip().removeprefix("origin/") != norm_base
    ):
        return False
    if not resolved_attachments:
        return True
    return _body_matches_after_attach(cur.body, body, resolved_attachments, raw_attachments)


def _parse_pr_snapshot(data: Mapping[str, Any]) -> PRSnapshot:
    raw_num, raw_url = data.get("number"), data.get("url")
    if isinstance(raw_num, bool) or not isinstance(raw_num, int) or raw_num <= 0:
        raise SCMError(f"PR JSON missing valid number: {data!r}", code="PR_PARSE_ERROR")
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise SCMError(f"PR JSON missing valid url: {data!r}", code="PR_PARSE_ERROR")
    return PRSnapshot(
        number=raw_num,
        url=raw_url.strip(),
        state=str(data.get("state") or "OPEN"),
        head_sha=str(data.get("headRefOid") or ""),
        head_branch=str(data.get("headRefName") or ""),
        base_branch=str(data.get("baseRefName") or "main"),
        is_draft=bool(data.get("isDraft", False)),
        mergeable=str(data.get("mergeable") or "UNKNOWN"),
        merge_state_status=str(data.get("mergeStateStatus") or "UNKNOWN"),
        title=str(data.get("title") or ""),
        body=str(data.get("body") or ""),
    )


def _truncate_log_tail(text: str, max_lines: int) -> str:
    lines = text.splitlines()
    tail = "\n".join(lines[-max_lines:]) if max_lines > 0 else text
    return tail[-_MAX_LOG_TAIL_CHARS:]


def _valid_timestamp(entry: Mapping[str, Any], field: str) -> str:
    value = entry.get(field)
    if isinstance(value, str) and value and value != "0001-01-01T00:00:00Z":
        return value
    return ""


def _latest_checks(rollup: Any) -> list[Mapping[str, Any]]:
    latest: dict[tuple[str | None, str], tuple[tuple[str, str], Mapping[str, Any]]] = {}
    for entry in rollup if isinstance(rollup, list) else []:
        if not isinstance(entry, Mapping):
            continue
        key: tuple[str | None, str] = (
            (None, str(entry["context"]))
            if "context" in entry
            else (str(entry.get("workflowName") or ""), str(entry.get("name") or ""))
        )
        completed = _valid_timestamp(entry, "completedAt")
        started = (
            _valid_timestamp(entry, "startedAt")
            or _valid_timestamp(entry, "createdAt")
            or completed
        )
        rank = (started, completed)
        if key not in latest or rank >= latest[key][0]:
            latest[key] = rank, entry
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
