"""Explicit read-only delivery entrypoints. No queue or engine access."""

from __future__ import annotations

import argparse
import json
import stat
from pathlib import Path
from typing import Any

from . import delivery_inputs, git_ops
from .delivery_contract import (
    DeliveryError,
    Doc,
    array,
    fields,
    freeze_request,
    text,
    validate_frozen,
)
from .delivery_review import preview


def format_json(payload: Doc) -> str:
    """Use the exact stdout representation for the frozen file size check."""
    output = json.dumps(payload, ensure_ascii=False, indent=2)
    if len(output.splitlines()) > 25:
        output = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return output.translate({133: r"\u0085", 8232: r"\u2028", 8233: r"\u2029"}) + "\n"


def register_delivery(sub: Any) -> None:
    freeze = sub.add_parser("delivery-freeze", help="只读生成冻结材料")
    show = sub.add_parser("delivery-preview", help="只读校验交付清单")
    for parser in (freeze, show):
        parser.add_argument("--design-file", type=Path, required=True)
        parser.add_argument("--config", type=Path)
    freeze.add_argument("--request", type=Path, required=True)
    source = show.add_mutually_exclusive_group(required=True)
    source.add_argument("--request", type=Path)
    source.add_argument("--frozen", type=Path)
    show.add_argument("--expected-freeze-sha256")
    show.add_argument("--proposal", type=Path, action="append", required=True)
    show.add_argument("--review", type=Path, action="append", default=[])


def _material(path: Path, label: str) -> bytes:
    try:
        return delivery_inputs.read_material(path)
    except (OSError, ValueError, RuntimeError) as exc:
        raise DeliveryError(
            "INVALID_INPUT", f"{label} 请使用不超过 4 MiB 的非敏感普通文件，禁止链接"
        ) from exc


def _object(path: Path, label: str) -> Doc:
    data = _material(path, label)
    try:
        return delivery_inputs.parse_object(data)
    except (ValueError, RecursionError) as exc:
        raise DeliveryError(
            "INVALID_INPUT", f"{label} 请提供无重复键、无非有限数的 UTF-8 JSON 对象"
        ) from exc


def _check_paths(frozen: Doc, roots: dict[str, Path]) -> None:
    for target in frozen["targets"]:
        name = target["repo"]
        policy = frozen["facts"][name]
        for path in target["paths"]:
            if (
                git_ops._is_secret_path(path)
                or git_ops._is_forbidden_path(path, policy["forbidden_path_globs"])
                or git_ops._matches_ratchet_path(path, policy["ratchet_paths"])
            ):
                raise DeliveryError("FORBIDDEN_PATH", f"{name}.paths 请移除受保护路径 {path}")
            delivery_inputs.check_pinned_path(roots[name], policy["pinned_base_sha"], path, name)
            current = roots[name]
            target_file = current / path
            for part in Path(path).parts:
                current /= part
                try:
                    mode = current.lstat().st_mode
                except FileNotFoundError:
                    break
                except OSError as exc:
                    raise DeliveryError(
                        "FORBIDDEN_PATH", f"{name}.paths 请核实路径 {path}"
                    ) from exc
                valid = stat.S_ISREG(mode) if current == target_file else stat.S_ISDIR(mode)
                if not valid:
                    raise DeliveryError(
                        "FORBIDDEN_PATH", f"{name}.paths 请使用无链接的普通文件路径 {path}"
                    )


def _freeze(args: argparse.Namespace) -> Doc:
    design = _material(args.design_file, "design-file")
    if args.request is not None:
        source = _object(args.request, "request")
    else:
        envelope = fields(_object(args.frozen, "frozen"), "ok frozen", "frozen")
        source = envelope["frozen"]
        if (
            envelope["ok"] is not True
            or not isinstance(source, dict)
            or source.get("freeze_sha256") != args.expected_freeze_sha256
        ):
            raise DeliveryError("FREEZE_MISMATCH", "frozen.freeze_sha256 请核对人工批准的独立摘要")
    names = [
        text(fields(row, "repo base_branch paths", f"targets[{i}]")["repo"], f"targets[{i}].repo")
        for i, row in enumerate(array(source.get("targets"), "targets"))
    ]
    roots: dict[str, Path] = {}
    facts = delivery_inputs.repo_facts(names, args.config, roots=roots)
    if args.request is not None:
        source = freeze_request(source, design, facts)
    frozen = validate_frozen(source, design, facts)
    _check_paths(frozen, roots)
    return frozen


def run_delivery(args: argparse.Namespace) -> tuple[int, Doc]:
    if args.command == "delivery-preview" and (
        (args.frozen is None) != (args.expected_freeze_sha256 is None)
    ):
        return 2, {
            "ok": False,
            "error_code": "INVALID_ARGUMENTS",
            "message": "请配对使用 --frozen 和 --expected-freeze-sha256",
        }
    try:
        frozen = _freeze(args)
        if args.command == "delivery-freeze":
            envelope = {"ok": True, "frozen": frozen}
            if len(format_json(envelope).encode("utf-8")) > delivery_inputs.MATERIAL_LIMIT:
                raise DeliveryError("INVALID_INPUT", "frozen 冻结材料超过 4 MiB，请精简请求")
            return 0, envelope
        proposals = [_object(path, f"proposal[{i}]") for i, path in enumerate(args.proposal)]
        reviews = [_object(path, f"review[{i}]") for i, path in enumerate(args.review)]
        result = preview(frozen, proposals, reviews)
        return (0 if result["ok"] else 1), result
    except (DeliveryError, delivery_inputs.InputError) as exc:
        return 1, {"ok": False, "dispatchable": False, "error_code": exc.code, "message": str(exc)}
