"""L4 read-only retrospective aggregator for compound-engineering signals."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from factory.models import IntakeSpec, RunState
from factory.overview_store import iter_managed_runs
from factory.states import PAUSED_STATES, State

_TOP_DEFECTS = 5
_TOP_RUNS = 5
_TOP_INTERVENTIONS = 10
_BUDGET_KEYS: tuple[str, ...] = (
    "dev_fix_rounds",
    "review_rounds",
    "local_fix_rounds",
    "ci_fix_rounds",
    "rebase_rounds",
)


def _truncate(text: str | None, limit: int = 120) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def _parse_ts(raw: str | None) -> datetime | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _run_timestamp(st: RunState, intake: IntakeSpec) -> datetime | None:
    for candidate in (st.updated_at, st.created_at, intake.created_at):
        parsed = _parse_ts(candidate)
        if parsed is not None:
            return parsed
    return None


def _collect_defects(st: RunState, defect_counts: Counter[tuple[str, str]]) -> None:
    has_review_rework = st.budgets.review_rounds >= 1 or any(
        isinstance(e, dict) and e.get("event") == "review_failed" for e in st.history
    )
    if not has_review_rework:
        return
    raw_items: list[dict[str, Any]] = [
        d for d in st.last_review_blocking_details if isinstance(d, dict)
    ]
    for entry in st.history:
        if isinstance(entry, dict) and isinstance(entry.get("blocking_details"), list):
            raw_items.extend(d for d in entry["blocking_details"] if isinstance(d, dict))

    seen_fps: set[str] = set()
    for item in raw_items:
        fp = str(item.get("fp") or "").strip()
        if fp:
            if fp in seen_fps:
                continue
            seen_fps.add(fp)
        file_name = str(item.get("file") or item.get("path") or "<unknown>").strip() or "<unknown>"
        category = str(item.get("category") or "<unknown>").strip() or "<unknown>"
        defect_counts[(file_name, category)] += 1


def _collect_interventions(
    st: RunState,
    waiting_items: list[dict[str, Any]],
    esc_by_code: Counter[str],
    esc_items: list[dict[str, Any]],
    accept_items: list[dict[str, Any]],
) -> None:
    found_waiting = False
    found_escalate = False
    for entry in st.history:
        if not isinstance(entry, dict):
            continue
        event = entry.get("event")
        to_state = entry.get("to")
        if event == "waiting_human" or to_state == State.WAITING_HUMAN.value:
            found_waiting = True
            waiting_items.append(
                {
                    "run_id": st.run_id,
                    "repo": st.repo_name,
                    "from_state": str(entry.get("from") or ""),
                    "reason": _truncate(str(entry.get("reason") or "")),
                    "active": False,
                }
            )
        elif event == "escalate" or to_state == State.ESCALATED.value:
            found_escalate = True
            code = str(entry.get("code") or (st.escalation.code if st.escalation else "") or "UNKNOWN").strip() or "UNKNOWN"
            reason = str(entry.get("reason") or (st.escalation.reason if st.escalation else "") or "")
            esc_by_code[code] += 1
            esc_items.append(
                {
                    "run_id": st.run_id,
                    "repo": st.repo_name,
                    "code": code,
                    "reason": _truncate(reason),
                    "active": False,
                }
            )
        elif event == "resume" and entry.get("accept_review") is True:
            waived = entry.get("waived_blocking_fps")
            accept_items.append(
                {
                    "run_id": st.run_id,
                    "repo": st.repo_name,
                    "reason": _truncate(str(entry.get("accept_review_reason") or "")),
                    "waived_count": len(waived) if isinstance(waived, list) else 0,
                }
            )

    if st.state == State.WAITING_HUMAN:
        if found_waiting:
            waiting_items[-1]["active"] = True
        else:
            esc = st.escalation
            waiting_items.append(
                {
                    "run_id": st.run_id,
                    "repo": st.repo_name,
                    "from_state": esc.paused_from_state.value if (esc and esc.paused_from_state) else "",
                    "reason": _truncate(esc.reason if esc else ""),
                    "active": True,
                }
            )
    if st.state == State.ESCALATED:
        if found_escalate:
            esc_items[-1]["active"] = True
        else:
            esc = st.escalation
            code = (esc.code if esc else "UNKNOWN") or "UNKNOWN"
            esc_by_code[code] += 1
            esc_items.append(
                {
                    "run_id": st.run_id,
                    "repo": st.repo_name,
                    "code": code,
                    "reason": _truncate(esc.reason if esc else ""),
                    "active": True,
                }
            )


def run_retro(args: argparse.Namespace, *, now: datetime | None = None) -> tuple[int, dict[str, Any]]:
    """Aggregate read-only retrospective metrics across managed factory runs."""
    days = int(getattr(args, "days", 7))
    if days < 1:
        return 2, {"ok": False, "error_code": "INVALID_ARGUMENTS", "message": "--days must be >= 1"}

    scope = "repo" if args.repo is not None else "all"
    try:
        config = Path(args.config).expanduser().absolute() if args.config is not None else None
    except (ValueError, RuntimeError):
        return 1, {"ok": False, "error_code": "CONFIG_UNAVAILABLE"}

    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = current - timedelta(days=days)

    warnings: Counter[str] = Counter()
    total_runs = 0
    merged_runs = 0
    aborted_runs = 0
    paused_runs = 0
    first_pass_runs = 0
    budget_totals: dict[str, int] = {k: 0 for k in _BUDGET_KEYS}
    defect_counts: Counter[tuple[str, str]] = Counter()
    rework_runs: list[dict[str, Any]] = []
    waiting_items: list[dict[str, Any]] = []
    esc_by_code: Counter[str] = Counter()
    esc_items: list[dict[str, Any]] = []
    accept_items: list[dict[str, Any]] = []

    for st, intake, _cfg, path in iter_managed_runs(config, args.repo):
        if st is None or intake is None:
            if path in {"CONFIG_UNAVAILABLE", "REPO_NOT_REGISTERED"}:
                return 1, {"ok": False, "error_code": path}
            warnings[path] += 1
            continue

        ts = _run_timestamp(st, intake)
        if ts is None:
            warnings["MISSING_TIMESTAMP"] += 1
            continue
        if ts < cutoff:
            continue

        total_runs += 1
        b = st.budgets
        for key in _BUDGET_KEYS:
            budget_totals[key] += int(getattr(b, key, 0))

        if st.state == State.MERGED:
            merged_runs += 1
            if b.review_rounds == 0 and b.ci_fix_rounds == 0 and b.local_fix_rounds == 0:
                first_pass_runs += 1
        elif st.state == State.ABORTED:
            aborted_runs += 1
        elif st.state in PAUSED_STATES:
            paused_runs += 1

        _collect_defects(st, defect_counts)
        rework_total = b.review_rounds + b.ci_fix_rounds + b.local_fix_rounds + b.dev_fix_rounds
        if rework_total >= 1:
            rework_runs.append(
                {
                    "run_id": st.run_id,
                    "repo": st.repo_name,
                    "state": st.state.value,
                    "review_rounds": b.review_rounds,
                    "ci_fix_rounds": b.ci_fix_rounds,
                    "local_fix_rounds": b.local_fix_rounds,
                    "dev_fix_rounds": b.dev_fix_rounds,
                    "run_dir": path,
                    "_score": rework_total,
                }
            )
        _collect_interventions(st, waiting_items, esc_by_code, esc_items, accept_items)

    top_defects = [
        {"file": f, "category": c, "count": cnt}
        for (f, c), cnt in sorted(defect_counts.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))[:_TOP_DEFECTS]
    ]
    rework_runs.sort(key=lambda r: (-r["_score"], -r["review_rounds"], -r["ci_fix_rounds"], r["run_id"]))
    top_runs = [{k: v for k, v in r.items() if k != "_score"} for r in rework_runs[:_TOP_RUNS]]

    avg_rounds = {
        k: (round(budget_totals[k] / total_runs, 2) if total_runs > 0 else 0.0)
        for k in _BUDGET_KEYS
    }
    payload: dict[str, Any] = {
        "ok": True,
        "scope": scope,
        "days": days,
        "baseline": {
            "total_runs": total_runs,
            "merged_runs": merged_runs,
            "aborted_runs": aborted_runs,
            "paused_runs": paused_runs,
            "first_pass_runs": first_pass_runs,
            "first_pass_rate": round(first_pass_runs / merged_runs, 4) if merged_runs > 0 else 0.0,
            "avg_rounds": avg_rounds,
        },
        "rework": {
            "top_defects": top_defects,
            "top_runs": top_runs,
        },
        "interventions": {
            "waiting_human": waiting_items[:_TOP_INTERVENTIONS],
            "escalated": {
                "by_code": dict(sorted(esc_by_code.items(), key=lambda kv: (-kv[1], kv[0]))),
                "items": esc_items[:_TOP_INTERVENTIONS],
            },
            "accept_review": accept_items[:_TOP_INTERVENTIONS],
        },
        "partial": bool(warnings),
        "warnings": dict(warnings),
    }
    return 0, payload
