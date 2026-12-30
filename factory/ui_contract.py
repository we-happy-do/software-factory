"""Offline validation of audit requirements and repository-defined UI plans."""

from __future__ import annotations

import hashlib
import json
from typing import Any

Doc = dict[str, Any]
Slot = tuple[str, str]


def digest(doc: Doc) -> str:
    payload = json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _object(value: Any, fields: str, label: str) -> Doc:
    if not isinstance(value, dict) or set(value) != set(fields.split()):
        raise ValueError(f"{label} 需要字段 {fields}")
    return value


def _list(value: Any, label: str, *, allow_empty: bool = False) -> list[Any]:
    if not isinstance(value, list) or (not allow_empty and not value):
        raise ValueError(f"{label} 需要有效数组")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip() or "\x00" in value:
        raise ValueError(f"{label} 需要非空文本且无首尾空白")
    return value


def _source(value: Any, required: set[str]) -> str:
    source = _text(value, "source")
    kind, _, ref = source.partition(":")
    if source in required:
        return source
    relative = "\\" not in ref and ":" not in ref and not {"", ".", ".."}.intersection(ref.split("/"))
    if ref and ref.strip() == ref and (kind == "design" or (kind == "diff" and relative)):
        return source
    raise ValueError(f"来源无效 {source}")


def validate_scope(scope: Doc, criteria: list[str]) -> None:
    _object(scope, "items non_visual", "ui_scope")
    required = {f"ac:{n}" for n in range(1, len(criteria) + 1)}
    accounted: set[str] = set()
    ids: set[str] = set()
    for raw in _list(scope["items"], "items"):
        item = _object(raw, "id source expected exclusive_group", "item")
        key = _text(item["id"], "item.id")
        if key in ids:
            raise ValueError(f"重复必验项 {key}")
        ids.add(key)
        _text(item["expected"], f"{key}.expected")
        if item["exclusive_group"] not in ("", None):
            _text(item["exclusive_group"], f"{key}.exclusive_group")
        accounted.add(_source(item["source"], required))
    for raw in _list(scope["non_visual"], "non_visual", allow_empty=True):
        entry = _object(raw, "source reason", "non_visual")
        source = _source(entry["source"], required)
        _text(entry["reason"], f"{source}.reason")
        if source in accounted:
            raise ValueError(f"重复或矛盾的非视觉来源 {source}")
        accounted.add(source)
    if required - accounted:
        raise ValueError(f"验收条款未覆盖 {sorted(required - accounted)}")
    digest(scope)


def require_scope(scope: Doc | None, criteria: list[str], baseline: Doc | None = None) -> Doc:
    """Bind only after UI triggering and capability checks, including on resume."""
    try:
        if scope is None:
            raise ValueError("缺少 ui_scope")
        validate_scope(scope, criteria)
        if baseline is not None:
            validate_scope(baseline, criteria)
            candidates = {item["id"]: item for item in scope["items"]}
            changed = [item["id"] for item in baseline["items"] if candidates.get(item["id"]) != item]
            if changed:
                raise ValueError(f"不得删除或改写已有必验项 {changed}")
    except ValueError as exc:
        raise ValueError(f"{exc}，请重做验收（AUDIT_AND_WIKI）") from exc
    return scope


def validate_plan(scope: Doc, plan: Doc) -> set[Slot]:
    """Check a stable plan body against the independently validated scope."""
    if isinstance(plan, dict) and "uncovered" in plan:
        _object(plan, "scenes uncovered", "plan")
        if _list(plan["uncovered"], "uncovered", allow_empty=True):
            raise ValueError(f"计划声明无法覆盖 {plan['uncovered']}")
    else:
        _object(plan, "scenes", "plan")
    groups = {item["id"]: item["exclusive_group"] for item in scope["items"]}
    covered: set[str] = set()
    scenes: set[str] = set()
    orders: set[int] = set()
    slots: set[Slot] = set()
    for raw in _list(plan["scenes"], "scenes", allow_empty=True):
        scene = _object(raw, "id title region state expected item_ids viewports order", "scene")
        key = _text(scene["id"], "scene.id")
        order = scene["order"]
        if key in scenes or type(order) is not int or order in orders:
            raise ValueError(f"场景 ID 或顺序无效或重复 {key}")
        scenes.add(key)
        orders.add(order)
        for field in ("title", "region", "state", "expected"):
            _text(scene[field], f"{key}.{field}")
        seen: set[str] = set()
        exclusive: set[str] = set()
        for ref in _list(scene["item_ids"], f"{key}.item_ids"):
            item = _text(ref, f"{key}.item_id")
            if item not in groups or item in seen:
                raise ValueError(f"{key} 未知或重复引用 {item}")
            seen.add(item)
            group = groups[item]
            if group:
                if group in exclusive:
                    raise ValueError(f"{key} 合并互斥项 {item}，组 {group}")
                exclusive.add(group)
        covered.update(seen)
        for raw_view in _list(scene["viewports"], f"{key}.viewports"):
            view = _object(raw_view, "id width height", "viewport")
            slot = key, _text(view["id"], f"{key}.viewport.id")
            if slot in slots:
                raise ValueError(f"重复视口 {slot}")
            for dimension in ("width", "height"):
                if type(view[dimension]) is not int or view[dimension] <= 0:
                    raise ValueError(f"{slot} 的 {dimension} 须为正整数")
            slots.add(slot)
    if groups.keys() - covered:
        raise ValueError(f"缺少必验项 {sorted(groups.keys() - covered)}")
    digest(plan)
    return slots
