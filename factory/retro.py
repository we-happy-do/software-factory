"""L4 read-only retrospective aggregator for compound-engineering signals."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from itertools import pairwise
from pathlib import Path
from typing import Any

from factory.models import IntakeSpec, RunState
from factory.overview_store import iter_managed_runs
from factory.review_budget import normalize_review_file
from factory.states import PAUSED_STATES, TERMINAL_STATES, State

_TOP_DEFECTS = 5
_TOP_RUNS = 5
_TOP_INTERVENTIONS = 10
_LOCAL_FIX_EVENTS: frozenset[str] = frozenset(
    {"reverify_failed_to_local_fix", "merge_conflict_to_local_fix"}
)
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
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _run_timestamp(st: RunState, intake: IntakeSpec) -> datetime | None:
    for candidate in (st.updated_at, st.created_at, intake.created_at):
        parsed = _parse_ts(candidate)
        if parsed is not None:
            return parsed
    return None


def _effective_local_fix_rounds(st: RunState) -> int:
    hist_count = sum(
        1
        for e in st.history
        if isinstance(e, dict) and isinstance(e.get("event"), str) and e["event"] in _LOCAL_FIX_EVENTS
    )
    return max(int(st.budgets.local_fix_rounds), hist_count)


def _collect_defects(
    st: RunState,
    defect_counts: Counter[tuple[str, str]],
    warnings: Counter[str],
) -> None:
    rework_entries: list[dict[str, Any]] = []
    snapshot_attributable: bool | None = None
    prev_was_osc_pause = False

    for entry in st.history:
        if not isinstance(entry, dict):
            prev_was_osc_pause = False
            continue
        event = entry.get("event")
        to_state = entry.get("to")
        from_state = entry.get("from")
        if event == "review_failed":
            rework_entries.append(entry)
            snapshot_attributable = True
            prev_was_osc_pause = False
        elif event == "resume" and to_state == State.RESOLVING.value:
            if (
                prev_was_osc_pause
                or isinstance(entry.get("blocking_details"), list)
                or isinstance(entry.get("review_rounds"), int)
            ):
                rework_entries.append(entry)
            snapshot_attributable = True
            prev_was_osc_pause = False
        elif event == "review_passed" or (event == "resume" and entry.get("accept_review") is True):
            snapshot_attributable = False
            prev_was_osc_pause = False
        elif (event == "waiting_human" or to_state == State.WAITING_HUMAN.value) and from_state == State.REVIEWING.value:
            snapshot_attributable = False
            prev_was_osc_pause = entry.get("review_oscillation") is True
        elif (event == "escalate" or to_state == State.ESCALATED.value) and from_state == State.REVIEWING.value:
            snapshot_attributable = False
            prev_was_osc_pause = False
        else:
            prev_was_osc_pause = False

    if st.state in PAUSED_STATES and st.escalation and st.escalation.paused_from_state == State.REVIEWING:
        snapshot_attributable = False

    if st.budgets.review_rounds < 1 and not rework_entries:
        return

    raw_items: list[dict[str, Any]] = []
    missing_in_history = False
    for entry in rework_entries:
        details = entry.get("blocking_details")
        if isinstance(details, list) and any(isinstance(d, dict) for d in details):
            raw_items.extend(d for d in details if isinstance(d, dict))
        else:
            missing_in_history = True

    if missing_in_history or (not rework_entries and st.budgets.review_rounds >= 1):
        snapshot_items = [d for d in st.last_review_blocking_details if isinstance(d, dict)]
        if snapshot_attributable is not False and snapshot_items:
            raw_items.extend(snapshot_items)
        else:
            warnings["MISSING_DEFECT_DETAILS"] += 1

    if not raw_items:
        return

    seen_fps: set[str] = set()
    for item in raw_items:
        fp = str(item.get("fp") or "").strip()
        if fp:
            if fp in seen_fps:
                continue
            seen_fps.add(fp)
        raw_file = str(item.get("file") or item.get("path") or "").strip()
        file_name = normalize_review_file(raw_file) or raw_file or "<unknown>"
        category = str(item.get("category") or "<unknown>").strip() or "<unknown>"
        defect_counts[(file_name, category)] += 1


def _collect_interventions(
    st: RunState,
    run_ts: float,
    waiting_items: list[dict[str, Any]],
    esc_by_code: Counter[str],
    esc_items: list[dict[str, Any]],
    accept_items: list[dict[str, Any]],
) -> None:
    found_waiting = False
    found_escalate = False
    for idx, entry in enumerate(st.history):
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
                    "_ts": run_ts,
                    "_idx": idx,
                }
            )
        elif event == "escalate" or to_state == State.ESCALATED.value:
            found_escalate = True
            code = str(entry.get("code") or "UNKNOWN").strip() or "UNKNOWN"
            reason = str(entry.get("reason") or "")
            esc_by_code[code] += 1
            esc_items.append(
                {
                    "run_id": st.run_id,
                    "repo": st.repo_name,
                    "code": code,
                    "reason": _truncate(reason),
                    "active": False,
                    "_ts": run_ts,
                    "_idx": idx,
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
                    "_ts": run_ts,
                    "_idx": idx,
                }
            )

    if st.state == State.WAITING_HUMAN:
        if found_waiting:
            waiting_items[-1]["active"] = True
            if not waiting_items[-1]["reason"] and st.escalation and st.escalation.reason:
                waiting_items[-1]["reason"] = _truncate(st.escalation.reason)
        else:
            esc = st.escalation
            waiting_items.append(
                {
                    "run_id": st.run_id,
                    "repo": st.repo_name,
                    "from_state": esc.paused_from_state.value if (esc and esc.paused_from_state) else "",
                    "reason": _truncate(esc.reason if esc else ""),
                    "active": True,
                    "_ts": run_ts,
                    "_idx": len(st.history),
                }
            )
    if st.state == State.ESCALATED:
        if found_escalate:
            esc_items[-1]["active"] = True
            if st.escalation:
                if not esc_items[-1]["reason"] and st.escalation.reason:
                    esc_items[-1]["reason"] = _truncate(st.escalation.reason)
                if esc_items[-1]["code"] == "UNKNOWN" and st.escalation.code:
                    esc_by_code["UNKNOWN"] -= 1
                    if esc_by_code["UNKNOWN"] <= 0:
                        del esc_by_code["UNKNOWN"]
                    esc_items[-1]["code"] = st.escalation.code
                    esc_by_code[st.escalation.code] += 1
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
                    "_ts": run_ts,
                    "_idx": len(st.history),
                }
            )


def _elapsed(start: str | None, end: str | None) -> float | None:
    first, last = _parse_ts(start), _parse_ts(end)
    if first is None or last is None or last < first:
        return None
    return (last - first).total_seconds()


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
    try:
        cutoff = current - timedelta(days=days)
    except OverflowError:
        return 2, {"ok": False, "error_code": "INVALID_ARGUMENTS", "message": "--days is out of range"}

    warnings: Counter[str] = Counter()
    durations: list[dict[str, Any]] = []
    stage_runs = 0
    stage_totals: Counter[str] = Counter()
    stage_counts: Counter[str] = Counter()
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
        if st.state in TERMINAL_STATES:
            duration = _elapsed(st.created_at, st.updated_at)
            if duration is not None:
                durations.append({
                    "run_id": st.run_id, "repo": st.repo_name,
                    "state": st.state.value, "duration_sec": duration,
                })

        sampled = False
        for previous, current_entry in pairwise(st.history):
            if not isinstance(previous, dict) or not isinstance(current_entry, dict):
                continue
            stage = previous.get("to")
            seconds = _elapsed(previous.get("at"), current_entry.get("at"))
            if not isinstance(stage, str) or not stage.strip() or seconds is None:
                continue
            stage_totals[stage] += seconds
            stage_counts[stage] += 1
            sampled = True
        if sampled:
            stage_runs += 1

        b = st.budgets
        local_fix_rounds = _effective_local_fix_rounds(st)
        for key in _BUDGET_KEYS:
            val = local_fix_rounds if key == "local_fix_rounds" else int(getattr(b, key, 0))
            budget_totals[key] += val

        if st.state == State.MERGED:
            merged_runs += 1
            if b.review_rounds == 0 and b.ci_fix_rounds == 0 and local_fix_rounds == 0:
                first_pass_runs += 1
        elif st.state == State.ABORTED:
            aborted_runs += 1
        elif st.state in PAUSED_STATES:
            paused_runs += 1

        _collect_defects(st, defect_counts, warnings)
        rework_total = b.review_rounds + b.ci_fix_rounds + local_fix_rounds + b.dev_fix_rounds
        if rework_total >= 1:
            rework_runs.append(
                {
                    "run_id": st.run_id,
                    "repo": st.repo_name,
                    "state": st.state.value,
                    "review_rounds": b.review_rounds,
                    "ci_fix_rounds": b.ci_fix_rounds,
                    "local_fix_rounds": local_fix_rounds,
                    "dev_fix_rounds": b.dev_fix_rounds,
                    "run_dir": path,
                    "_score": rework_total,
                }
            )
        _collect_interventions(st, ts.timestamp(), waiting_items, esc_by_code, esc_items, accept_items)

    durations.sort(key=lambda r: (-r["duration_sec"], r["run_id"]))
    duration_sum = sum(r["duration_sec"] for r in durations)
    stages = [
        {
            "stage": stage,
            "total_sec": round(total, 6),
            "avg_sec": round(total / stage_counts[stage], 2),
            "count": stage_counts[stage],
        }
        for stage, total in sorted(stage_totals.items(), key=lambda item: (-item[1], item[0]))
    ]
    top_defects = [
        {"file": f, "category": c, "count": cnt}
        for (f, c), cnt in sorted(defect_counts.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))[:_TOP_DEFECTS]
    ]
    rework_runs.sort(key=lambda r: (-r["_score"], -r["review_rounds"], -r["ci_fix_rounds"], r["run_id"]))
    top_runs = [{k: v for k, v in r.items() if k != "_score"} for r in rework_runs[:_TOP_RUNS]]

    waiting_items.sort(key=lambda it: (not it["active"], -it["_ts"], -it["_idx"], it["run_id"]))
    esc_items.sort(key=lambda it: (not it["active"], -it["_ts"], -it["_idx"], it["run_id"]))
    accept_items.sort(key=lambda it: (-it["_ts"], -it["_idx"], it["run_id"]))

    def _strip_meta(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: v for k, v in it.items() if not k.startswith("_")} for it in items[:_TOP_INTERVENTIONS]]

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
        "timing": {
            "duration_sec": {
                "sampled_runs": len(durations),
                "avg_sec": round(duration_sum / len(durations), 2) if durations else 0.0,
                "top_slow_runs": durations[:_TOP_RUNS],
            },
            "stages": {"sampled_runs": stage_runs, "items": stages},
        },
        "rework": {
            "top_defects": top_defects,
            "top_runs": top_runs,
        },
        "interventions": {
            "waiting_human": _strip_meta(waiting_items),
            "escalated": {
                "by_code": dict(sorted(esc_by_code.items(), key=lambda kv: (-kv[1], kv[0]))),
                "items": _strip_meta(esc_items),
            },
            "accept_review": _strip_meta(accept_items),
            "totals": {
                "waiting_human": len(waiting_items),
                "escalated": len(esc_items),
                "accept_review": len(accept_items),
            },
            "truncated": {
                "waiting_human": len(waiting_items) > _TOP_INTERVENTIONS,
                "escalated": len(esc_items) > _TOP_INTERVENTIONS,
                "accept_review": len(accept_items) > _TOP_INTERVENTIONS,
            },
        },
        "partial": bool(warnings),
        "warnings": dict(warnings),
    }
    return 0, payload
