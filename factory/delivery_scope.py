"""Check caller-supplied Git facts against a validated delivery plan, without I/O."""

import re
from typing import Any

from .delivery_contract import DeliveryError, Doc, array, fields

_SNAPSHOT = (
    "plan_sha256 unit_id canonical_id pinned_base_sha head_sha merge_bases diff_base "
    "committed index worktree untracked"
)


def _commit(value: Any, label: str) -> None:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}", value) or value == "0" * 40:
        raise DeliveryError("INVALID_COMMIT", f"{label} 请重新采集完整提交 SHA")


def _path(value: Any, label: str) -> str:
    # A Git name may contain trailing spaces. Never trim it into an approved path.
    if not isinstance(value, str) or not value or "\x00" in value:
        raise DeliveryError("INVALID_GIT_PATH", f"{label} 请重新采集非空 Git 原始路径")
    return value


def _paths(delta: Any, label: str) -> set[str]:
    fields(delta, "status old new", label)
    status, old, new = delta["status"], delta["old"], delta["new"]
    if status == "A" and old is None:
        return {_path(new, f"{label}.new")}
    if status == "D" and new is None:
        return {_path(old, f"{label}.old")}
    if status in ("M", "T") and old == new:
        return {_path(old, f"{label}.old")}
    if status in ("R", "C") and old != new:
        return {_path(old, f"{label}.old"), _path(new, f"{label}.new")}
    raise DeliveryError("INVALID_DELTA", f"{label} 请核实 status、old、new 并重新采集变化")


def check_scope(plan: Doc, unit_id: str, pinned_base_sha: str, head_sha: str, snapshot: Doc) -> Doc:
    """Compare only this unit's paths. Each call uses the current trusted pin."""
    unit = next((item for item in plan["units"] if item["id"] == unit_id), None)
    if unit is None:
        raise DeliveryError("UNKNOWN_UNIT", f"unit_id {unit_id} 请使用清单中的单元 ID")
    label = f"snapshot[{unit_id}]"
    fields(snapshot, _SNAPSHOT, label)
    _commit(pinned_base_sha, f"{label}.pinned_base_sha")
    _commit(head_sha, f"{label}.head_sha")
    bindings = {
        "plan_sha256": plan["plan_sha256"],
        "unit_id": unit_id,
        "canonical_id": plan["pins"][unit["repo"]]["canonical_id"],
        "pinned_base_sha": pinned_base_sha,
        "head_sha": head_sha,
    }
    for key, expected in bindings.items():
        if snapshot[key] != expected:
            raise DeliveryError("STALE_SCOPE", f"{label}.{key} 不匹配，请按本轮清单和提交重新取证")
    _commit(snapshot["diff_base"], f"{label}.diff_base (merge-base)")
    if snapshot["merge_bases"] != [snapshot["diff_base"]]:
        raise DeliveryError(
            "INVALID_MERGE_BASE",
            f"{label}.merge_bases 请核实 merge-base --all 唯一且等于 diff_base 后重新取证",
        )

    changed: set[str] = set()
    for layer in ("committed", "index", "worktree"):
        location = f"{label}.{layer}"
        for i, delta in enumerate(array(snapshot[layer], location, empty=True)):
            changed.update(_paths(delta, f"{location}[{i}]"))
    for i, path in enumerate(array(snapshot["untracked"], f"{label}.untracked", empty=True)):
        changed.add(_path(path, f"{label}.untracked[{i}]"))

    outside = changed.difference(unit["paths"])
    if outside:
        guidance = "保留现场，停止外发，下游保持等待。按原范围纠正后复验，扩权或新目标须另行批准。"
    elif not changed:
        guidance = "无实际变化，不能视为已交付，请核实本轮差异。"
    else:
        guidance = "请独立验收改动语义，确认同一文件中没有夹带其他目标。"
    return {
        "changed": sorted(changed),
        "outside": sorted(outside),
        "blocked": bool(outside) or not changed,
        "needs_semantic_review": bool(changed),
        "guidance": guidance,
    }
