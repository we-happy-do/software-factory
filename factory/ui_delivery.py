"""Publish collected UI evidence PNGs to gist_git and embed them in the PR body."""

from __future__ import annotations

import hashlib
import html
import re
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from factory import git_ops, machine
from factory.engine_helpers import (
    StageContext,
    base_branch_for,
    ui_capability_error,
    ui_required,
    wt_path,
)
from factory.engine_ui import check_cycle_identity
from factory.models import RunState, UploadedAsset
from factory.scm.base import SCMError
from factory.states import State

_START = "<!-- factory-ui:start -->"
_END = "<!-- factory-ui:end -->"
_MARKER = re.compile(rf"^(?:{re.escape(_START)}|{re.escape(_END)})(?=\r?$)", re.M)
_SECTION = re.compile(
    rf"^{re.escape(_START)}(?=\r?$).*?^{re.escape(_END)}(?=\r?$)|"
    r'^## UI 视觉验证证据\r?\n(?:\r?\n### `[^\r\n]+`\r?\n<img src="[^"\r\n]+" alt="[^"\r\n]+" />(?:\r?\n|$))+',
    re.M | re.S,
)
_ID = re.compile(r"[A-Za-z0-9_-]+")
_SAFE_UPLOAD_NAME = re.compile(r"[A-Za-z0-9._-]+")
_RAW = re.compile(r"https://gist\.githubusercontent\.com/([A-Za-z0-9-]+)/([^/]+)/raw/([0-9a-f]{40})/([^/]+)")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def replace_ui_section(body: str, section: str) -> str:
    """Preserve text around generated blocks, including manual notes after old images."""
    markers = _MARKER.findall(body)
    if markers != [_START, _END] * (len(markers) // 2):
        raise SCMError("UI 证据段标记未配对，请检查 PR 正文", code="PR_UPDATE_FAILED")
    if first := _SECTION.search(body):
        separator = "\n" if section and first[0].endswith("\n") else ""
        return body[:first.start()] + section + separator + _SECTION.sub("", body[first.end():])
    return body + ("\n\n" + section if section else "")


def _receipts(gid: str | None, assets: list[UploadedAsset], names: list[str]) -> dict[str, str]:
    if not isinstance(gid, str) or not _ID.fullmatch(gid) or not isinstance(assets, list):
        raise ValueError("上传回执格式错误")
    urls: dict[str, str] = {}
    revisions: set[tuple[str, str]] = set()
    for asset in assets:
        match = _RAW.fullmatch(asset.raw_url)
        if (
            not match
            or asset.gist_id != gid
            or asset.filename in urls
            or match.groups()[1:] != (gid, asset.commit_sha, asset.filename)
        ):
            raise ValueError("上传回执身份重复或链接不可信")
        revisions.add((match[1], asset.commit_sha))
        urls[asset.filename] = asset.raw_url
    if len(revisions) != 1 or set(urls) != set(names):
        raise ValueError("上传回执存在缺项、多项或混合版本")
    return urls


def _assign_upload_names(labels: list[str]) -> list[str]:
    counts: dict[str, int] = {}
    for label in labels:
        counts[label] = counts.get(label, 0) + 1
    used: set[str] = set()
    result: list[str] = []
    for idx, label in enumerate(labels):
        if "/" not in label and _SAFE_UPLOAD_NAME.fullmatch(label) and counts[label] == 1 and label not in used:
            name = label
        else:
            stem = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(label).stem).strip("-") or f"img-{idx}"
            digest = hashlib.sha256(f"{idx}:{label}".encode()).hexdigest()[:10]
            suffix = Path(label).suffix if _SAFE_UPLOAD_NAME.fullmatch(Path(label).suffix or "") else ".png"
            name = f"{stem[:40]}-{digest}{suffix or '.png'}"
        used.add(name)
        result.append(name)
    return result


def upload_ui_assets(
    ctx: StageContext,
    state: RunState,
    cp: dict[str, Any],
    paths: list[Path],
    *,
    labels: list[str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    known = state.ui_evidence_gist_id
    display_labels = labels if labels is not None else [p.name for p in paths]
    upload_names = _assign_upload_names(display_labels)
    cached = cp.get("delivery")
    if isinstance(cached, dict) and cached.get("head_sha") == cp.get("head_sha") and cached.get("names") == upload_names:
        return upload_names, _receipts(known, [UploadedAsset.from_dict(d) for d in cached["assets"]], upload_names)
    desc = f"{ctx.repo_cfg.name} UI evidence ({ctx.intake.run_id})"
    needs_stage = any(p.name != uname for p, uname in zip(paths, upload_names, strict=True))
    try:
        if needs_stage:
            with tempfile.TemporaryDirectory(prefix="factory-ui-upload-") as stage_dir:
                staged: list[Path] = []
                for src, uname in zip(paths, upload_names, strict=True):
                    dst = Path(stage_dir) / uname
                    shutil.copy2(src, dst)
                    staged.append(dst)
                gid, assets = ctx.scm.upload_evidence(staged, gist_id=known, description=desc)
        else:
            gid, assets = ctx.scm.upload_evidence(paths, gist_id=known, description=desc)
    except SCMError as exc:
        partial = getattr(exc, "gist_id", None)
        if not known and isinstance(partial, str) and _ID.fullmatch(partial):
            state.ui_evidence_gist_id = partial
            ctx.save_state(state)
        raise
    if known and known != gid:
        raise ValueError("回执试图更换已登记 Gist")
    urls = _receipts(gid, assets, upload_names)
    state.ui_evidence_gist_id = gid
    cp["delivery"] = {
        "head_sha": cp.get("head_sha"),
        "names": upload_names,
        "assets": [a.to_dict() for a in assets],
    }
    ctx.save_state(state)
    return upload_names, urls


def _render(labels: list[str], upload_names: list[str], urls: dict[str, str]) -> str:
    lines = [_START, "## UI 视觉验证证据", ""]
    for label, uname in zip(labels, upload_names, strict=True):
        safe = html.escape(label)
        lines.extend([f"### `{safe}`", f'<img src="{urls[uname]}" alt="{safe}" />', ""])
    return "\n".join([*lines, _END])


def needs_ui_update(state: RunState, section: str) -> bool:
    return bool(section or state.ui_evidence_gist_id or (state.ui_checkpoint or {}).get("published"))


def prepare_ui_section(ctx: StageContext, state: RunState) -> str | RunState:
    cp = state.ui_checkpoint
    try:
        if not cp:
            if ui_required(wt_path(state), base_branch_for(state, ctx.repo_cfg), ctx.intake, ctx.repo_cfg):
                raise ValueError("缺少当轮 UI 验收记录")
            return ""
        verified = replace(state, state=State.VERIFYING) if state.state == State.PR_OPENING else state
        check_cycle_identity(verified, cp)
        if not cp.get("required"):
            if ui_required(wt_path(state), base_branch_for(state, ctx.repo_cfg), ctx.intake, ctx.repo_cfg):
                raise ValueError("缺少当轮 UI 验收记录")
            return ""
        if cp.get("phase") != "approved":
            raise ValueError("UI 视觉验收尚未通过")
        ui_cfg = ctx.repo_cfg.ui_evidence
        if not (ui_cfg and ui_cfg.embed_in_pr_body):
            return ""
        if error := ui_capability_error(ctx.repo_cfg):
            raise ValueError(error)
        rel_images = cp.get("images") or []
        ui_prefix = str(cp.get("ui_dir") or "").rstrip("/") + "/"
        paths: list[Path] = []
        labels: list[str] = []
        for rel in rel_images:
            path = ctx.store.run_dir / rel
            if not path.is_file() or not path.read_bytes().startswith(_PNG_MAGIC):
                raise ValueError(f"UI 截图缺失或损坏: {rel}")
            paths.append(path)
            labels.append(rel.removeprefix(ui_prefix) if ui_prefix != "/" else path.name)
        if not paths:
            raise ValueError("缺少可上传的 UI 截图")
        upload_names, urls = upload_ui_assets(ctx, state, cp, paths, labels=labels)
        return _render(labels, upload_names, urls)
    except SCMError as exc:
        return machine.escalate(state, exc.code, str(exc), [])
    except (git_ops.GitError, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        return machine.escalate(state, "INVALID_STAGE_OUTPUT", f"{exc}，请 --reverify", [])
