"""Offline delivery request admission and reproducible freeze binding."""

from __future__ import annotations

import hashlib
import re
from copy import deepcopy
from fnmatch import fnmatchcase
from itertools import pairwise
from typing import Any

from .context_pack import validate_design_doc
from .ui_contract import digest as digest

Doc = dict[str, Any]
_REQUEST = (
    "schema_version delivery_id intent criteria targets risk_tier ui_touched operations "
    "human_required checks external_dependencies scenarios planner_id"
)
_BINDINGS = "facts design_sha256 freeze_sha256"
_FACT = "canonical_id base_branch pinned_base_sha command_keys forbidden_path_globs ratchet_paths"
_OPERATIONS = {"push", "open_pr", "update_pr", "merge", "publish_evidence"}


class DeliveryError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def fields(value: Any, names: str, label: str) -> Doc:
    if not isinstance(value, dict) or set(value) != set(names.split()):
        raise DeliveryError("INVALID_FIELDS", f"{label} 请严格提供字段 {names}")
    return value


def text(value: Any, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or re.search(r"[\x00\ud800-\udfff]", value)
    ):
        raise DeliveryError("INVALID_TEXT", f"{label} 请提供无首尾空白的非空 UTF-8 文本")
    return value


def array(value: Any, label: str, *, empty: bool = False) -> list[Any]:
    if not isinstance(value, list) or (not empty and not value):
        raise DeliveryError("INVALID_LIST", f"{label} 请提供{'可为空' if empty else '非空'}数组")
    return value


def strings(value: Any, label: str, *, empty: bool = False) -> set[str]:
    result = set()
    for index, item in enumerate(array(value, label, empty=empty)):
        entry = text(item, f"{label}[{index}]")
        if entry in result:
            raise DeliveryError("DUPLICATE", f"{label} 请移除重复项 {entry}")
        result.add(entry)
    return result


def _fnmatch_ci(value: str, pattern: str) -> bool:
    return fnmatchcase(value, pattern) or fnmatchcase(value.lower(), pattern.lower())


def _forbidden(path: str, parts: list[str], patterns: list[str], template: bool) -> bool:
    # Match git_ops' case-insensitive repository rules without an L2 -> L1 import.
    for raw in patterns:
        pat = raw.replace("\\", "/").strip()
        if template and ".env" in pat.lower() and any(c in pat for c in "*?["):
            continue
        if _fnmatch_ci(path, pat):
            return True
        if pat.startswith("**/") and any(_fnmatch_ci(p, pat[3:]) for p in (path, parts[-1])):
            return True
        if "/" not in pat and any(_fnmatch_ci(p, pat) for p in parts):
            return True
    return False


def admit_path(path: str, policy: Doc) -> None:
    text(path, "paths")
    parts = path.split("/")
    if re.search(r"[\\*?\[\x00-\x1f\x7f-\x9f]|^[a-zA-Z]:", path) or any(
        p in {"", ".", ".."} for p in parts
    ):
        raise DeliveryError("INVALID_PATH", f"paths {path!r} 请逐个列出规范仓内相对文件路径")
    base = parts[-1].lower()
    template = base.endswith((".example", ".sample")) and (
        base.startswith(".env.") or base.endswith((".env.example", ".env.sample"))
    )
    for i, part in enumerate(parts):
        if (
            part.lower() in {".git", ".factory", ".worktrees", "claude.md"}
            or re.fullmatch(r"\.config\.json|.*\.(?:pem|key)", part, re.I)
            or (part.lower().startswith(".env") and not (template and i == len(parts) - 1))
        ):
            raise DeliveryError("FORBIDDEN_PATH", f"paths 请移除受保护路径 {path!r}")
    if _forbidden(path, parts, policy["forbidden_path_globs"], template):
        raise DeliveryError("FORBIDDEN_PATH", f"paths 请移除仓库禁区路径 {path!r}")
    for raw in policy["ratchet_paths"]:
        target = raw.replace("\\", "/")
        while target.startswith("./"):
            target = target[2:]
        if fnmatchcase(path, target.strip("/")):
            raise DeliveryError("RATCHET_PATH", f"paths 请移除棘轮基线 {path!r}")


def _targets(request: Doc, facts: Doc) -> dict[str, set[str]]:
    paths: dict[str, set[str]] = {}
    canonical: dict[str, str] = {}
    for i, target in enumerate(array(request["targets"], "targets")):
        fields(target, "repo base_branch paths", f"targets[{i}]")
        name = text(target["repo"], f"targets[{i}].repo")
        label = f"facts[{name}]"
        if not isinstance(facts, dict) or name not in facts:
            raise DeliveryError("UNKNOWN_REPO", f"{label} 请核实仓名并提供可信仓库快照")
        policy = fields(facts[name], _FACT, label)
        identity = text(policy["canonical_id"], f"{label}.canonical_id")
        if identity in canonical:
            raise DeliveryError(
                "REPO_ALIAS", f"targets {name} 与 {canonical[identity]} 是同一仓，请只保留一项"
            )
        canonical[identity] = name
        if text(policy["base_branch"], f"{label}.base_branch") != target["base_branch"]:
            raise DeliveryError("BASE_BRANCH", f"targets {name} 请使用仓库配置的 base_branch")
        sha = text(policy["pinned_base_sha"], f"{label}.pinned_base_sha")
        if not re.fullmatch("[0-9a-f]{40}", sha) or sha == "0" * 40:
            raise DeliveryError("INVALID_BASE", f"{label}.pinned_base_sha 请核实基线提交")
        for key in ("command_keys", "forbidden_path_globs", "ratchet_paths"):
            strings(policy[key], f"{label}.{key}", empty=True)
        paths[name] = strings(target["paths"], f"targets[{name}].paths")
        for path in target["paths"]:
            admit_path(path, policy)
        # Sorting by segments keeps a file next to its first descendant, even with siblings like a.py.
        ordered = sorted(paths[name], key=lambda path: path.split("/"))
        for parent, child in pairwise(ordered):
            if child.startswith(parent + "/"):
                raise DeliveryError(
                    "INVALID_PATH",
                    f"targets[{name}].paths 文件 {parent} 不能同时作为 {child} 的目录",
                )
    return paths


def _references(request: Doc, criteria: set[str], paths: dict[str, set[str]]) -> None:
    checks = request["checks"]
    if not isinstance(checks, dict):
        raise DeliveryError("INVALID_CHECK", "checks 请按产物 ID 提供对象")
    for key, check in checks.items():
        label = f"checks[{text(key, 'checks.id')}]"
        fields(check, "repo criterion kind target", label)
        repo = text(check["repo"], f"{label}.repo")
        target = text(check["target"], f"{label}.target")
        if (
            repo not in paths
            or text(check["criterion"], f"{label}.criterion") not in criteria
            or check["kind"] not in ("file", "interface", "test")
            or (check["kind"] == "file" and target not in paths[repo])
        ):
            raise DeliveryError("INVALID_CHECK", f"{label} 请核实仓库、验收项、产物类型和授权路径")
    seen = set()
    for i, scenario in enumerate(array(request["scenarios"], "scenarios", empty=True)):
        fields(scenario, "id criteria expected", f"scenarios[{i}]")
        sid = text(scenario["id"], f"scenarios[{i}].id")
        text(scenario["expected"], f"scenarios[{sid}].expected")
        if (
            sid in seen
            or not strings(scenario["criteria"], f"scenarios[{sid}].criteria") <= criteria
        ):
            raise DeliveryError("INVALID_SCENARIO", f"scenarios {sid} 请使用唯一 ID 和已冻结验收项")
        seen.add(sid)


def freeze_request(request: Doc, design: bytes, facts: Doc) -> Doc:
    fields(request, _REQUEST, "request")
    if type(request["schema_version"]) is not int or request["schema_version"] != 1:
        raise DeliveryError("INVALID_VERSION", "request.schema_version 请使用整数 1")
    for key in ("delivery_id", "intent", "planner_id"):
        text(request[key], key)
    if request["risk_tier"] not in ("tier_a", "tier_b") or not isinstance(
        request["ui_touched"], bool
    ):
        raise DeliveryError("INVALID_RISK", "请提供 tier_a/tier_b 风险档位和布尔 ui_touched")
    for key in ("operations", "human_required"):
        if not strings(request[key], key, empty=True) <= _OPERATIONS:
            raise DeliveryError("INVALID_OPERATION", f"{key} 请移除未定义的操作")
    strings(request["external_dependencies"], "external_dependencies", empty=True)
    criteria = set()
    for i, item in enumerate(array(request["criteria"], "criteria")):
        fields(item, "id text", f"criteria[{i}]")
        cid = text(item["id"], f"criteria[{i}].id")
        text(item["text"], f"criteria[{cid}].text")
        if cid in criteria:
            raise DeliveryError("DUPLICATE", f"criteria 请为重复的 {cid} 指定唯一 ID")
        criteria.add(cid)
    paths = _targets(request, facts)
    _references(request, criteria, paths)
    if not isinstance(design, bytes):
        raise DeliveryError("INVALID_DESIGN", "design 请提供原始 UTF-8 字节")
    try:
        validate_design_doc(design.decode("utf-8"))
    except ValueError as exc:
        raise DeliveryError("INVALID_DESIGN", f"design 请核实 UTF-8 与五段正文，{exc}") from exc
    frozen = deepcopy(
        {
            **request,
            "facts": {name: facts[name] for name in paths},
            "design_sha256": hashlib.sha256(design).hexdigest(),
        }
    )
    frozen["freeze_sha256"] = digest(frozen)
    return frozen


def validate_frozen(frozen: Doc, design: bytes, facts: Doc) -> Doc:
    fields(frozen, f"{_REQUEST} {_BINDINGS}", "frozen")
    request = {key: frozen[key] for key in _REQUEST.split()}
    rebuilt = freeze_request(request, design, facts)
    if rebuilt != frozen:
        raise DeliveryError(
            "FREEZE_MISMATCH", f"{request['delivery_id']} 请核实原始冻结材料、授权与仓库基线"
        )
    return rebuilt
