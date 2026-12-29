"""Pure visual review validation against the complete set of planned slots."""

from __future__ import annotations

import re
from typing import Any

from factory.ui_contract import Doc, Slot, _list, _object, _source, _text, digest, validate_plan

_MATCH = ("relevant", "region_ok", "state_ok")
_QUALITY = ("layout_ok", "typography_ok", "unclipped", "style_ok", "readable")
_FLAGS = (*_MATCH, *_QUALITY)
_IMAGE = "scene_id viewport_id sha256 facts verdict reason " + " ".join(_FLAGS)
_FIELDS = "status batch_sha256 images items additions defects needs_human_reason"


def _slot(row: Doc) -> Slot:
    return _text(row["scene_id"], "scene_id"), _text(row["viewport_id"], "viewport_id")


def _boolean(value: Any, key: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{key} 必须为布尔值")
    return value


def _index(rows: Any, slots: set[Slot], fields: str | None) -> dict[Slot, Doc]:
    indexed = {}
    for row in _list(rows, "slots", allow_empty=True):
        if fields:
            _object(row, fields, "slot")
        elif not isinstance(row, dict) or not {"scene_id", "viewport_id", "sha256"} <= row.keys():
            raise ValueError("批次图片缺少身份或摘要")
        key = _slot(row)
        if key not in slots or key in indexed:
            raise ValueError(f"重复或未知槽 {key}")
        indexed[key] = row
    return indexed


def _check_image(image: Doc, file: Doc) -> str:
    key = _slot(image)
    sha = _text(image["sha256"], "sha256")
    if not re.fullmatch("[0-9a-f]{64}", sha) or sha != file["sha256"]:
        raise ValueError(f"{key} 图片摘要不匹配")
    for field in ("facts", "reason"):
        _text(image[field], f"{key}.{field}")
    for flag in _FLAGS:
        _boolean(image[flag], f"{key}.{flag}")
    matches = all(image[k] for k in _MATCH)
    quality = all(image[k] for k in _QUALITY)
    verdict = _text(image["verdict"], "verdict")
    if verdict == "pass" and matches and quality:
        return verdict
    if verdict == "defect" and image["relevant"] and not (matches and quality):
        return verdict
    if verdict == "exclude" and not image["relevant"]:
        return verdict
    if verdict in ("gap", "exclude") and quality:
        return verdict
    raise ValueError(f"{key} 结论矛盾或无法判断")


def _check_items(scope: Doc, plan: Doc, rows: Any, passed: set[Slot]) -> None:
    expected: dict[str, set[Slot]] = {item["id"]: set() for item in scope["items"]}
    for scene in plan["scenes"]:
        for key in scene["item_ids"]:
            expected[key].update((scene["id"], view["id"]) for view in scene["viewports"])
    for row in _list(rows, "items"):
        _object(row, "id covered slots reason", "item")
        key = _text(row["id"], "id")
        _text(row["reason"], f"{key}.reason")
        required = expected.pop(key, None)
        if not required:
            raise ValueError(f"重复或未知必验项 {key}")
        listed = _index(row["slots"], required, "scene_id viewport_id")
        if listed.keys() != required & passed or _boolean(row["covered"], key) != (required <= passed):
            raise ValueError(f"{key} 逐项覆盖与逐图结果矛盾")
    if expected:
        raise ValueError(f"缺少必验项结论 {sorted(expected)}")


def _check_additions(scope: Doc, rows: Any) -> list[Doc]:
    additions = _list(rows, "additions", allow_empty=True)
    ids = {item["id"] for item in scope["items"]}
    sources = {item["source"] for item in [*scope["items"], *scope["non_visual"]]}
    for item in additions:
        _object(item, "id source expected exclusive_group", "addition")
        key = _text(item["id"], "id")
        if key in ids:
            raise ValueError(f"重复新增项 {key}")
        ids.add(key)
        _source(item["source"], sources)
        _text(item["expected"], "expected")
        if item["exclusive_group"] not in (None, ""):
            _text(item["exclusive_group"], "exclusive_group")
    return additions


def evaluate(scope: Doc, plan: Doc, batch: Doc, review: Doc) -> Doc:
    """Validate raw review JSON. The caller provides an authenticated batch and scope."""
    if isinstance(review, dict) and review.get("status") == "needs_human":
        _text(review.get("needs_human_reason"), "needs_human_reason")
        return dict(outcome="needs_human", approved=[], gaps=[], defects=[], additions=[])
    _object(review, _FIELDS, "review")
    if review["needs_human_reason"] is not None:
        raise ValueError("非人工状态含人工请求")
    slots = validate_plan(scope, plan)
    if batch.get("scope_sha256") != digest(scope) or batch.get("plan_sha256") != digest(plan):
        raise ValueError("范围或计划摘要不匹配")
    fingerprint = digest({k: v for k, v in batch.items() if k != "batch_sha256"})
    if batch.get("batch_sha256") != fingerprint or review["batch_sha256"] != fingerprint:
        raise ValueError("巡检批次摘要不匹配")
    files = _index(batch.get("files"), slots, None)
    missing = _index(batch.get("gaps"), slots - files.keys(), "scene_id viewport_id reason")
    images = _index(review["images"], set(files), _IMAGE)
    if images.keys() != files.keys():
        raise ValueError(f"缺少逐图结论 {sorted(files.keys() - images.keys())}")
    gaps = []
    for scene, view in sorted(slots - files.keys()):
        reason = missing.get((scene, view), {}).get("reason", "缺少图片")
        gaps.append(dict(scene_id=scene, viewport_id=view, reason=_text(reason, "reason")))
    passed: set[Slot] = set()
    approved_hashes: set[str] = set()
    defects = [_text(d, "defect") for d in _list(review["defects"], "defects", allow_empty=True)]
    has_defect = False
    for slot, file in files.items():
        image = images[slot]
        verdict = _check_image(image, file)
        if verdict == "pass":
            if image["sha256"] in approved_hashes:
                raise ValueError(f"{slot} 重放已通过的图片摘要")
            approved_hashes.add(image["sha256"])
            passed.add(slot)
        elif verdict == "defect":
            has_defect = True
        else:
            gaps.append(dict(scene_id=slot[0], viewport_id=slot[1], reason=image["reason"]))
    if has_defect != bool(defects):
        raise ValueError("缺陷列表与逐图结论矛盾")
    _check_items(scope, plan, review["items"], passed)
    additions = _check_additions(scope, review["additions"])
    outcome = "defect" if defects else "gap" if gaps or additions else "approved"
    if review["status"] != ("passed" if outcome == "approved" else "failed"):
        raise ValueError("总体结论与逐图覆盖不一致")
    approved = [file for slot, file in files.items() if slot in passed]
    return dict(outcome=outcome, approved=approved, gaps=gaps, defects=defects, additions=additions)
