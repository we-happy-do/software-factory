"""Publish only the approved batch for this verification cycle."""

from __future__ import annotations

import html
import re
import tempfile
from dataclasses import replace
from pathlib import Path

from factory import git_ops, machine, ui_store
from factory.engine_helpers import (
    StageContext,
    base_branch_for,
    ui_capability_error,
    ui_required,
    wt_path,
)
from factory.engine_ui_flow import check_cycle_identity
from factory.models import RunState, UploadedAsset
from factory.scm.base import SCMError
from factory.states import State
from factory.ui_contract import Doc, digest, require_scope
from factory.ui_review import evaluate

_START = "<!-- factory-ui:start -->"
_END = "<!-- factory-ui:end -->"
_MARKER = re.compile(rf"^(?:{re.escape(_START)}|{re.escape(_END)})(?=\r?$)", re.M)
_SECTION = re.compile(
    rf"^{re.escape(_START)}(?=\r?$).*?^{re.escape(_END)}(?=\r?$)|"
    r'^## UI 视觉验证证据\r?\n(?:\r?\n### `[^\r\n]+`\r?\n<img src="[^"\r\n]+" alt="[^"\r\n]+" />(?:\r?\n|$))+',
    re.M | re.S,
)
_ID = re.compile(r"[A-Za-z0-9_-]+")
_RAW = re.compile(r"https://gist\.githubusercontent\.com/([A-Za-z0-9-]+)/([^/]+)/raw/([0-9a-f]{40})/([^/]+)")


def replace_ui_section(body: str, section: str) -> str:
    """Preserve text around generated blocks, including manual notes after old images."""
    markers = _MARKER.findall(body)
    if markers != [_START, _END] * (len(markers) // 2):
        raise SCMError("UI 证据段标记未配对，请检查 PR 正文", code="PR_UPDATE_FAILED")
    if first := _SECTION.search(body):
        separator = "\n" if section and first[0].endswith("\n") else ""
        return body[:first.start()] + section + separator + _SECTION.sub("", body[first.end():])
    return body + ("\n\n" + section if section else "")


def _approved(ctx: StageContext, state: RunState, cp: Doc, base: str) -> Doc:
    root = ctx.store.run_dir
    doc = ui_store.read_json(root, base + "/approved.json")
    if cp["phase"] != "approved" or digest(doc) != cp["approved_sha256"]:
        raise ValueError("缺少当轮批准或清单已变化")
    if doc["base_sha"] != git_ops.change_scope(wt_path(state), base_branch_for(state, ctx.repo_cfg))[0]:
        raise ValueError("UI 批准后合并基点已变化")
    batch, review = doc["batch"], doc["review"]
    scope = require_scope(state.ui_scope, ctx.intake.acceptance_criteria, state.ui_scope_baseline)
    for key in ("schema_version", "run_id", "head_sha", "cycle", "attempt", "batch_sha256"):
        if doc[key] != cp[key] or batch[key] != cp[key]:
            raise ValueError("批准批次身份不符")
    if (doc["tree_sha"] != cp["tree_sha"] or doc["scope"] != scope or digest(batch) != cp["batch_digest"]
            or doc["review_ref"] != cp["review_ref"] or doc["review_sha256"] != cp["review_sha256"]
            or digest(review) != cp["review_sha256"] or doc["items"] != review["items"]
            or digest(ui_store.read_json(root, cp["review_ref"])) != cp["review_sha256"]):
        raise ValueError("批准记录与本轮巡检不符")
    result = evaluate(scope, batch["plan"], batch, review)
    files = [dict(f, order=i, review_ref=cp["review_ref"]) for i, f in enumerate(result["approved"])]
    if result["outcome"] != "approved" or not files or doc["files"] != files:
        raise ValueError("批准清单未覆盖全部必验项或视口")
    return doc


def _receipts(gid: str, assets: list[UploadedAsset], names: list[str]) -> dict[str, str]:
    if not isinstance(gid, str) or not _ID.fullmatch(gid) or not isinstance(assets, list):
        raise ValueError("上传回执格式错误")
    urls = {}
    revisions = set()
    for asset in assets:
        match = _RAW.fullmatch(asset.raw_url)
        if (not match or asset.gist_id != gid or asset.filename in urls
                or match.groups()[1:] != (gid, asset.commit_sha, asset.filename)):
            raise ValueError("上传回执身份重复或链接不可信")
        revisions.add((match[1], asset.commit_sha))
        urls[asset.filename] = asset.raw_url
    if len(revisions) != 1 or set(urls) != set(names):
        raise ValueError("上传回执存在缺项、多项或混合版本")
    return urls


def upload_ui_assets(ctx: StageContext, state: RunState, cp: Doc, paths: list[Path]) -> dict[str, str]:
    known = state.ui_evidence_gist_id
    names = [p.name for p in paths]
    if "delivery" in cp:
        cached = cp["delivery"]
        if cached["approved_sha256"] != cp["approved_sha256"]:
            raise ValueError("上传回执不属于当轮批准清单")
        return _receipts(known, [UploadedAsset.from_dict(d) for d in cached["assets"]], names)
    desc = f"{ctx.repo_cfg.name} UI evidence ({ctx.intake.run_id})"
    try:
        gid, assets = ctx.scm.upload_evidence(paths, gist_id=known, description=desc)
    except SCMError as exc:
        partial = getattr(exc, "gist_id", None)
        if not known and isinstance(partial, str) and _ID.fullmatch(partial):
            state.ui_evidence_gist_id = partial
            ctx.save_state(state)
        raise
    if known and known != gid:
        raise ValueError("回执试图更换已登记 Gist")
    urls = _receipts(gid, assets, names)
    state.ui_evidence_gist_id = gid
    cp["delivery"] = dict(approved_sha256=cp["approved_sha256"], assets=[a.to_dict() for a in assets])
    ctx.save_state(state)
    return urls


def _label(text: str) -> str:
    return re.sub(r"([\\`*_{}\[\]()#!|~])", r"\\\1", html.escape(" ".join(text.split())))


def _render(doc: Doc, urls: dict[str, str], names: list[str]) -> str:
    images = {(f["scene_id"], f["viewport_id"]): urls[n] for f, n in zip(doc["files"], names, strict=True)}
    lines = [_START, "## UI 视觉验证证据", ""]
    for scene in sorted(doc["batch"]["plan"]["scenes"], key=lambda s: s["order"]):
        lines.extend([f"### {_label(scene['title'])} · {_label(scene['state'])}", ""])
        for view in scene["viewports"]:
            url = images[scene["id"], view["id"]]
            lines.extend([f"{_label(view['id'])}（{view['width']} × {view['height']}） · 视觉验收通过",
                          "", f'<img src="{url}" alt="视觉验收截图" />', ""])
    return "\n".join([*lines, _END])


def needs_ui_update(state: RunState, section: str) -> bool:
    return bool(section or state.ui_evidence_gist_id or (state.ui_checkpoint or {}).get("published"))


def prepare_ui_section(ctx: StageContext, state: RunState) -> str | RunState:
    cp = state.ui_checkpoint
    base = "ui"
    try:
        if not cp or not cp["required"]:
            if ui_required(wt_path(state), base_branch_for(state, ctx.repo_cfg), ctx.intake, ctx.repo_cfg):
                raise ValueError("缺少当轮 UI 触发记录")
            if not cp:
                return ""
        verified = replace(state, state=State.VERIFYING) if state.state == State.PR_OPENING else state
        check_cycle_identity(verified, cp)
        if not cp["required"]:
            return ""
        if error := ui_capability_error(ctx.repo_cfg):
            raise ValueError(error)
        base = f"ui/{cp['head_sha']}/{cp['cycle']}"
        doc = _approved(ctx, state, cp, base)
        with tempfile.TemporaryDirectory(prefix="factory-ui-") as temp:
            paths = []
            for entry in doc["files"]:
                raw, sha = ui_store.read_png(ctx.store.run_dir, entry["path"])
                if sha != entry["sha256"]:
                    raise ValueError(f"快照已变化 {entry['scene_id']}/{entry['viewport_id']}")
                path = Path(temp) / f"{entry['order']:06d}-{sha}.png"
                path.write_bytes(raw)
                paths.append(path)
            if not ctx.repo_cfg.ui_evidence.embed_in_pr_body:
                return ""
            urls = upload_ui_assets(ctx, state, cp, paths)
            check_cycle_identity(verified, cp)
            return _render(doc, urls, [p.name for p in paths])
    except SCMError as exc:
        return machine.escalate(state, exc.code, str(exc), [base])
    except (git_ops.GitError, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "UI 清单、快照、版本或回执无效"
        return machine.escalate(state, "INVALID_STAGE_OUTPUT", f"{reason}，请 --reverify", [base])
