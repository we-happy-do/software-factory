"""L2 pure CSR (code-swarm-review) verification bridge (fail-closed, zero IO)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from factory.models import CSRResolveOutcome, CSRReviewOutcome

OPEN_FINDING_STATUSES: frozenset[str] = frozenset({"open", "still_open", "author_disputed_p0"})
VALID_RESOLVE_STATUSES: frozenset[str] = frozenset(
    {"resolved", "dismissed_only", "needs_human", "no_actionable_changes"}
)
_ALLOWED_REVIEW_STATUSES: frozenset[str] = frozenset({"completed", "ok", "passed"})
_FINDINGS_KEYS: tuple[str, ...] = ("findings", "open_findings", "tracked_findings")


class CSRVerificationError(ValueError):
    """Raised when CSR preflight, final.json, or resolve result is missing or malformed."""


def _require_mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise CSRVerificationError(f"Expected JSON object for {label}, got {type(value).__name__}")
    return value


def _optional_str(data: Mapping[str, Any], key: str, label: str) -> str | None:
    if key not in data or data[key] is None:
        return None
    val = data[key]
    if not isinstance(val, str):
        raise CSRVerificationError(f"Expected string for {label}.{key}, got {type(val).__name__}")
    stripped = val.strip()
    return stripped or None


def _require_non_empty_str(data: Mapping[str, Any], key: str, label: str) -> str:
    val = _optional_str(data, key, label)
    if val is None:
        raise CSRVerificationError(f"Missing or empty string {label}.{key}")
    return val


def _extract_strictness(final_data: Mapping[str, Any]) -> int:
    if "strictness" not in final_data or final_data["strictness"] is None:
        return 2
    raw = final_data["strictness"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw not in (1, 2, 3):
        raise CSRVerificationError(
            f"Invalid final.json strictness {raw!r}; expected integer 1, 2, or 3"
        )
    return raw


def _is_blocking_entry(item: Mapping[str, Any], strictness: int) -> bool:
    raw_status = item.get("status", "open")
    if not isinstance(raw_status, str):
        raise CSRVerificationError(
            f"Malformed finding.status: expected str, got {type(raw_status).__name__}"
        )
    if raw_status.strip().lower() not in OPEN_FINDING_STATUSES:
        return False

    raw_sev = item.get("severity")
    if raw_sev is not None:
        if not isinstance(raw_sev, str):
            raise CSRVerificationError(
                f"Malformed finding.severity: expected str, got {type(raw_sev).__name__}"
            )
        sev = raw_sev.strip().upper()
        if sev in {"P0", "P1"}:
            return True
        if sev == "P2":
            raw_scope = item.get("diff_scope", "in_diff")
            if not isinstance(raw_scope, str):
                raise CSRVerificationError(
                    f"Malformed finding.diff_scope: expected str, got {type(raw_scope).__name__}"
                )
            return strictness == 1 and raw_scope.strip().lower() == "in_diff"
        return False

    raw_blocking = item.get("blocking")
    if isinstance(raw_blocking, bool):
        return raw_blocking
    return False


def _extract_finding_fp(item: Mapping[str, Any], idx: int) -> str:
    for key in ("fp", "fingerprint", "id"):
        if key not in item or item[key] is None:
            continue
        val = item[key]
        if not isinstance(val, str):
            raise CSRVerificationError(
                f"Malformed findings[{idx}].{key}: expected str, got {type(val).__name__}"
            )
        cleaned = val.strip()
        if cleaned:
            return cleaned
    raise CSRVerificationError(
        f"Open blocking finding at findings[{idx}] is missing non-empty 'fp'/'fingerprint'/'id'"
    )


def _optional_detail_str(item: Mapping[str, Any], keys: tuple[str, ...], *, upper: bool = False) -> str:
    for key in keys:
        val = item.get(key)
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned:
                return cleaned.upper() if upper else cleaned
    return ""


def _extract_open_blocking(
    final_data: Mapping[str, Any], strictness: int
) -> tuple[list[str], list[dict[str, Any]]]:
    selected_key: str | None = None
    raw_findings: Any = None
    for key in _FINDINGS_KEYS:
        if key in final_data and final_data[key] is not None:
            selected_key = key
            raw_findings = final_data[key]
            break

    if selected_key is None:
        return [], []
    if not isinstance(raw_findings, list):
        raise CSRVerificationError(
            f"Expected list for final_data.{selected_key}, got {type(raw_findings).__name__}"
        )

    by_fp: dict[str, dict[str, Any]] = {}
    for idx, entry in enumerate(raw_findings):
        item = _require_mapping(entry, f"final_data.{selected_key}[{idx}]")
        if _is_blocking_entry(item, strictness):
            fp = _extract_finding_fp(item, idx)
            if fp not in by_fp:
                by_fp[fp] = {
                    "fp": fp,
                    "id": _optional_detail_str(item, ("id",)),
                    "file": _optional_detail_str(item, ("file", "path")),
                    "category": _optional_detail_str(item, ("category",)),
                    "severity": _optional_detail_str(item, ("severity",), upper=True),
                    "title": _optional_detail_str(item, ("title",)),
                }
    ordered_fps = sorted(by_fp)
    return ordered_fps, [by_fp[fp] for fp in ordered_fps]


def evaluate_csr_review(
    review_result: Mapping[str, Any],
    preflight_data: Mapping[str, Any],
    final_data: Mapping[str, Any],
    *,
    expected_head_sha: str,
) -> CSRReviewOutcome:
    """Strictly validate CSR review artifacts and return a deterministic CSRReviewOutcome."""
    if not isinstance(expected_head_sha, str) or not expected_head_sha.strip():
        raise CSRVerificationError("expected_head_sha must be a non-empty string")
    expected_sha = expected_head_sha.strip()

    res_map = _require_mapping(review_result, "review_result")
    pre_map = _require_mapping(preflight_data, "preflight_data")
    fin_map = _require_mapping(final_data, "final_data")

    review_status = _optional_str(res_map, "status", "review_result")
    if review_status is not None and review_status.lower() not in _ALLOWED_REVIEW_STATUSES:
        allowed = ", ".join(sorted(_ALLOWED_REVIEW_STATUSES))
        raise CSRVerificationError(
            f"Unsupported CSR review_result.status {review_status!r}; expected one of: {allowed}"
        )

    pr_info = _require_mapping(pre_map.get("pr_info"), "preflight_data.pr_info")
    preflight_sha = _require_non_empty_str(pr_info, "head_sha", "preflight_data.pr_info")
    if preflight_sha != expected_sha:
        raise CSRVerificationError(
            f"CSR preflight head_sha mismatch: expected {expected_sha!r}, got {preflight_sha!r}"
        )

    score_result = _require_mapping(fin_map.get("score_result"), "final_data.score_result")
    merge_allowed = score_result.get("merge_allowed")
    if not isinstance(merge_allowed, bool):
        raise CSRVerificationError(
            "final_data.score_result.merge_allowed must be a strict bool, "
            f"got {type(merge_allowed).__name__}"
        )

    raw_score = score_result.get("score")
    if isinstance(raw_score, bool) or not isinstance(raw_score, int):
        raise CSRVerificationError(
            f"final_data.score_result.score must be an int, got {type(raw_score).__name__}"
        )

    blocking_counts = _require_mapping(
        score_result.get("blocking_counts"), "final_data.score_result.blocking_counts"
    )
    blocking_total = 0
    for sev_key, raw_count in blocking_counts.items():
        if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 0:
            raise CSRVerificationError(
                f"final_data.score_result.blocking_counts[{sev_key!r}] must be a non-negative int"
            )
        blocking_total += raw_count

    strictness = _extract_strictness(fin_map)
    pre_round, fin_round = pre_map.get("round"), fin_map.get("round")
    if (
        pre_round is not None
        and fin_round is not None
        and (isinstance(pre_round, bool) or isinstance(fin_round, bool) or pre_round != fin_round)
    ):
        raise CSRVerificationError(
            f"CSR artifact round mismatch: preflight={pre_round!r}, final={fin_round!r}"
        )
    pre_cfg = pre_map.get("config")
    if (
        isinstance(pre_cfg, Mapping)
        and pre_cfg.get("strictness") is not None
        and fin_map.get("strictness") is not None
    ):
        pre_strict = pre_cfg.get("strictness")
        if isinstance(pre_strict, bool) or pre_strict != strictness:
            raise CSRVerificationError(
                f"CSR artifact strictness mismatch: preflight={pre_strict!r}, final={strictness!r}"
            )
    open_blocking_fps, open_blocking_details = _extract_open_blocking(fin_map, strictness)

    if merge_allowed and (blocking_total > 0 or open_blocking_fps):
        raise CSRVerificationError(
            "Inconsistent CSR final.json: merge_allowed=True while blocking findings remain "
            f"(blocking_total={blocking_total}, open_blocking_fps={len(open_blocking_fps)})"
        )
    if blocking_total > 0 and not open_blocking_fps:
        raise CSRVerificationError(
            "Inconsistent CSR final.json: blocking_counts indicates blocking findings "
            f"(blocking_total={blocking_total}) but no open blocking findings with fingerprints were found"
        )

    effective_blocking_count = (
        max(blocking_total, len(open_blocking_fps)) if not merge_allowed else 0
    )
    verdict = _optional_str(score_result, "verdict", "final_data.score_result")
    summary = _optional_str(res_map, "summary", "review_result") or verdict or ""

    return CSRReviewOutcome(
        head_sha=preflight_sha,
        merge_allowed=merge_allowed,
        score=raw_score,
        open_blocking_fps=open_blocking_fps,
        open_blocking_details=open_blocking_details,
        blocking_count=effective_blocking_count,
        csr_run_dir=_optional_str(res_map, "csr_run_dir", "review_result") or "",
        final_json_path=_optional_str(res_map, "final_json_path", "review_result") or "",
        publish_json_path=_optional_str(res_map, "publish_json_path", "review_result"),
        summary=summary,
    )


def parse_csr_resolve_result(data: Mapping[str, Any]) -> CSRResolveOutcome:
    """Strictly parse and validate a RESOLVING stage result dictionary."""
    raw = _require_mapping(data, "resolve_result")
    status = _require_non_empty_str(raw, "status", "resolve_result").lower()
    if status not in VALID_RESOLVE_STATUSES:
        allowed = ", ".join(sorted(VALID_RESOLVE_STATUSES))
        raise CSRVerificationError(
            f"Unsupported resolve_result.status {status!r}; expected one of: {allowed}"
        )

    if "modified_working_tree" in raw and raw["modified_working_tree"] is not None:
        raw_mod = raw["modified_working_tree"]
        if not isinstance(raw_mod, bool):
            raise CSRVerificationError(
                "resolve_result.modified_working_tree must be a bool, "
                f"got {type(raw_mod).__name__}"
            )
        modified_working_tree = raw_mod
    else:
        modified_working_tree = status == "resolved"

    if status == "dismissed_only" and modified_working_tree:
        raise CSRVerificationError(
            "resolve_result with status='dismissed_only' cannot have modified_working_tree=True"
        )

    post_push: dict[str, Any] | None = None
    if "csr_post_push_resolve" in raw and raw["csr_post_push_resolve"] is not None:
        raw_post = raw["csr_post_push_resolve"]
        if not isinstance(raw_post, Mapping):
            raise CSRVerificationError(
                "resolve_result.csr_post_push_resolve must be a JSON object or null"
            )
        comments = _optional_str(raw_post, "comments", "csr_post_push_resolve") or _optional_str(
            raw_post, "comments_path", "csr_post_push_resolve"
        )
        decisions = (
            _optional_str(raw_post, "decisions", "csr_post_push_resolve")
            or _optional_str(raw_post, "decisions_path", "csr_post_push_resolve")
            or _optional_str(raw_post, "triage_path", "csr_post_push_resolve")
        )
        resolutions = _optional_str(
            raw_post, "resolutions", "csr_post_push_resolve"
        ) or _optional_str(raw_post, "resolutions_path", "csr_post_push_resolve")
        if not (comments and decisions and resolutions):
            raise CSRVerificationError(
                "resolve_result.csr_post_push_resolve requires non-empty string paths for "
                "'comments', 'decisions', and 'resolutions' (or set csr_post_push_resolve to null)"
            )
        post_push = dict(raw_post)

    summary = _optional_str(raw, "summary", "resolve_result") or ""
    if not summary and status == "needs_human":
        summary = _optional_str(raw, "needs_human_reason", "resolve_result") or ""

    return CSRResolveOutcome(
        status=status,
        modified_working_tree=modified_working_tree,
        triage_report_path=_optional_str(raw, "triage_report_path", "resolve_result"),
        csr_post_push_resolve=post_push,
        summary=summary,
    )
