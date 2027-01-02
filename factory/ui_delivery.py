"""Design diagram & UI evidence PR section rendering and staging helpers for `gh --attach`."""

from __future__ import annotations

import contextlib
import html
import re
import shutil
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path

from factory import git_ops, machine
from factory.engine_helpers import (
    StageContext,
    base_branch_for,
    ui_capability_error,
    ui_required,
    wt_path,
)
from factory.engine_ui import check_cycle_identity
from factory.models import IntakeSpec, RunState
from factory.scm.base import SCMError
from factory.scm.github_helpers import _body_matches_after_attach
from factory.states import State
from factory.store import RunStore

DESIGN_START = "<!-- factory-design-diagrams:start -->"
DESIGN_END = "<!-- factory-design-diagrams:end -->"
UI_START = "<!-- factory-ui:start -->"
UI_END = "<!-- factory-ui:end -->"
_START = UI_START
_END = UI_END
_BLOCK_MARKERS: tuple[str, ...] = (DESIGN_START, DESIGN_END, UI_START, UI_END)
_MARKER = re.compile(rf"^(?:{re.escape(_START)}|{re.escape(_END)})(?=\r?$)", re.M)
_SECTION = re.compile(
    rf"^{re.escape(_START)}(?=\r?$).*?^{re.escape(_END)}(?=\r?$)|"
    r'^## UI 视觉验证证据\r?\n(?:\r?\n### `[^\r\n]+`\r?\n(?:<img src="[^"\r\n]+" alt="[^"\r\n]+" />|!\[[^\]\r\n]*\]\([^\r\n]+\))(?:\r?\n|$))+',
    re.M | re.S,
)
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _is_valid_png(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        with path.open("rb") as fh:
            return fh.read(len(_PNG_MAGIC)) == _PNG_MAGIC
    except OSError:
        return False


def validate_design_diagrams(raw_paths: Sequence[str]) -> list[Path]:
    """Validate every `--design-diagram` argument is an existing regular PNG file."""
    validated: list[Path] = []
    for raw in raw_paths:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("Design diagram path must be a non-empty string")
        resolved = Path(raw).expanduser().resolve()
        if not resolved.is_file():
            raise ValueError(f"Design diagram file not found or not a regular file: {resolved}")
        if not _is_valid_png(resolved):
            raise ValueError(f"Design diagram is not a valid PNG file: {resolved}")
        validated.append(resolved)
    return validated


@contextlib.contextmanager
def staged_design_diagrams(run_dir: Path, sources: Sequence[Path]) -> Iterator[list[str]]:
    """Atomically stage design diagrams with backup & rollback until caller commits metadata."""
    payloads: list[tuple[str, bytes]] = []
    for idx, src in enumerate(sources, 1):
        stem = _SAFE_STEM_RE.sub("-", src.stem).strip("-")[:48] or "diagram"
        payloads.append((f"{idx:02d}-{stem}.png", src.read_bytes()))
    dest_dir = run_dir / "design-diagrams"
    token = uuid.uuid4().hex[:8]
    staging_dir = run_dir / f".design-diagrams.staging-{token}"
    backup_dir = run_dir / f".design-diagrams.backup-{token}"
    rel_paths: list[str] = []
    swapped = False
    backed_up = False
    try:
        staging_dir.mkdir(parents=True, exist_ok=False)
        for name, data in payloads:
            (staging_dir / name).write_bytes(data)
            rel_paths.append(f"design-diagrams/{name}")
        if dest_dir.exists():
            dest_dir.rename(backup_dir)
            backed_up = True
        staging_dir.rename(dest_dir)
        swapped = True
        yield rel_paths
    except BaseException:
        if swapped and dest_dir.exists():
            shutil.rmtree(dest_dir, ignore_errors=True)
        if backed_up and backup_dir.exists():
            backup_dir.rename(dest_dir)
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    else:
        if backed_up and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)


def stage_design_diagrams(run_dir: Path, sources: Sequence[Path]) -> list[str]:
    """Copy validated design diagrams into `<run_dir>/design-diagrams/`, replacing prior copies."""
    with staged_design_diagrams(run_dir, sources) as rel_paths:
        return rel_paths


def _render_image_section(
    start_marker: str,
    end_marker: str,
    heading: str,
    items: Sequence[tuple[str, Path]],
) -> str:
    lines = [start_marker, heading, ""]
    for label, path in items:
        safe_heading = html.escape(label)
        safe_alt = label.replace("[", r"\[").replace("]", r"\]")
        lines.extend([f"### `{safe_heading}`", f"![{safe_alt}]({path.resolve()})", ""])
    return "\n".join([*lines, end_marker])


def prepare_design_diagrams_section(store: RunStore, intake: IntakeSpec) -> tuple[str, list[Path]]:
    """Build the design diagrams PR section and attachment paths; degrade gracefully on missing/corrupt files."""
    rel_paths = list(intake.design.diagram_paths or [])
    if not rel_paths:
        return "", []
    items: list[tuple[str, Path]] = []
    warnings: list[str] = []
    for rel in rel_paths:
        path = (store.run_dir / rel).resolve()
        if not _is_valid_png(path):
            warnings.append(f"Skipped missing or invalid design diagram PNG: {rel} ({path})")
            continue
        items.append((Path(rel).name, path))
    if warnings:
        store.write_log("pr-attachments.log", "\n".join(warnings) + "\n")
    if not items:
        return "", []
    section = _render_image_section(DESIGN_START, DESIGN_END, "## 设计图", items)
    return section, [path for _, path in items]


def replace_ui_section(body: str, section: str) -> str:
    """Preserve text around generated UI blocks, including design diagrams and manual notes."""
    markers = _MARKER.findall(body)
    if markers != [_START, _END] * (len(markers) // 2):
        raise SCMError("UI 证据段标记未配对，请检查 PR 正文", code="PR_UPDATE_FAILED")
    if first := _SECTION.search(body):
        separator = "\n" if section and first[0].endswith("\n") else ""
        return body[: first.start()] + section + separator + _SECTION.sub("", body[first.end() :])
    return body + ("\n\n" + section if section else "")


def verify_pr_body_after_publish(
    actual_body: str,
    expected_body: str,
    attachments: Sequence[Path] = (),
    *,
    previous_body: str | None = None,
) -> bool:
    """Verify PR body after create/edit, allowing `gh --attach` to rewrite local paths into asset URLs."""
    resolved = [path.resolve() for path in attachments]
    return _body_matches_after_attach(
        actual_body, expected_body, resolved, attachments, previous_body=previous_body
    )


def needs_ui_update(state: RunState, section: str) -> bool:
    return bool(section or (state.ui_checkpoint or {}).get("published"))


def prepare_ui_section(ctx: StageContext, state: RunState) -> tuple[str, list[Path]] | RunState:
    cp = state.ui_checkpoint
    try:
        if not cp:
            if ui_required(
                wt_path(state), base_branch_for(state, ctx.repo_cfg), ctx.intake, ctx.repo_cfg
            ):
                raise ValueError("缺少当轮 UI 验收记录")
            return "", []
        verified = (
            replace(state, state=State.VERIFYING) if state.state == State.PR_OPENING else state
        )
        check_cycle_identity(verified, cp)
        if not cp.get("required"):
            if ui_required(
                wt_path(state), base_branch_for(state, ctx.repo_cfg), ctx.intake, ctx.repo_cfg
            ):
                raise ValueError("缺少当轮 UI 验收记录")
            return "", []
        if cp.get("phase") != "approved":
            raise ValueError("UI 视觉验收尚未通过")
        ui_cfg = ctx.repo_cfg.ui_evidence
        if not (ui_cfg and ui_cfg.embed_in_pr_body):
            return "", []
        if error := ui_capability_error(ctx.repo_cfg):
            raise ValueError(error)
        rel_images = cp.get("images") or []
        ui_prefix = str(cp.get("ui_dir") or "").rstrip("/") + "/"
        items: list[tuple[str, Path]] = []
        for rel in rel_images:
            path = (ctx.store.run_dir / rel).resolve()
            if not _is_valid_png(path):
                raise ValueError(f"UI 截图缺失或损坏: {rel}")
            label = rel.removeprefix(ui_prefix) if ui_prefix != "/" else path.name
            items.append((label, path))
        if not items:
            raise ValueError("缺少可上传的 UI 截图")
        section = _render_image_section(UI_START, UI_END, "## UI 视觉验证证据", items)
        return section, [path for _, path in items]
    except SCMError as exc:
        return machine.escalate(state, exc.code, str(exc), [])
    except (git_ops.GitError, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        return machine.escalate(state, "INVALID_STAGE_OUTPUT", f"{exc}，请 --reverify", [])
