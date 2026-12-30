"""Run only the configured v1 command and register its declared evidence."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from factory import git_ops, ui_store
from factory.engine_concurrency import hold_operation
from factory.engine_helpers import StageContext, run_cmd, ui_capability_error, wt_path
from factory.models import RunState
from factory.ui_contract import Doc, Slot, digest, validate_plan, validate_scope

_ENVELOPE = ("schema_version", "run_id", "head_sha", "cycle", "attempt")


_REQUIRED = {
    *_ENVELOPE, "base_sha", "scope", "criteria", "design_context", "changed_files", "gaps",
    "prior_plan_sha256",
}
_OPTIONAL = {"output_dir", "prior_plan", "additions"}


def _check_tree(wt: Path, head: str, *, required: bool = False) -> None:
    if git_ops.current_head_sha(wt) != head or not git_ops.check_verify_stamp(wt, required=required)[0]:
        raise ValueError("UI 采集的 HEAD、工作树或验证印章已变化，请重新验证")


def _prepare(ctx: StageContext, state: RunState, request: Doc, directory: Path) -> tuple[str, Doc]:
    error = ui_capability_error(ctx.repo_cfg)
    if error:
        raise ValueError(error)
    if _REQUIRED - request.keys() or request.keys() - _REQUIRED - _OPTIONAL:
        raise ValueError("UI 请求包含未知字段或缺少必要字段")
    if (type(request["schema_version"]) is not int or request["schema_version"] != 1
            or request["run_id"] != state.run_id or type(request["cycle"]) is not int
            or request["cycle"] < 0 or type(request["attempt"]) is not int
            or request["attempt"] not in (0, 1)):
        raise ValueError("UI 请求身份或版本无效")
    if not isinstance(request["criteria"], list) or not isinstance(request["changed_files"], list):
        raise ValueError("UI 请求的条款和路径应为数组")
    for path in request["changed_files"]:
        if not isinstance(path, str) or "\\" in path or {"", ".", ".."}.intersection(path.split("/")):
            raise ValueError("UI 请求的变更路径应为规范相对路径")
    validate_scope(request["scope"], request["criteria"])
    _check_tree(wt_path(state), request["head_sha"])
    relative = f"ui/{request['head_sha']}/{request['cycle']}/a{request['attempt']}"
    if directory.absolute() != (ctx.store.run_dir / relative).absolute():
        raise ValueError("UI 采集目录与当轮身份不符")
    return relative, {**request, "output_dir": str(directory.absolute() / "out")}


def capture(
    ctx: StageContext, state: RunState, request: Doc, directory: Path,
    *, on_success: Callable[[], None] | None = None,
) -> Doc:
    relative, payload = _prepare(ctx, state, request, directory)
    root, wt = ctx.store.run_dir, wt_path(state)
    stamped = git_ops.check_verify_stamp(wt)[0]
    ui_store.create_attempt(root, relative)
    ui_store.write_json(root, f"{relative}/request.json", payload)
    log = f"ui-{request['cycle']}-a{request['attempt']}.log"
    with hold_operation(ctx, wt, state, "ui_evidence") as fds:
        _check_tree(wt, request["head_sha"], required=stamped)
        ok, _, _ = run_cmd(
            ctx, wt, "ui_evidence", log, state=state, guard_fds=fds,
            env_overrides={"FACTORY_UI_REQUEST": str(directory.absolute() / "request.json")},
        )
        _check_tree(wt, request["head_sha"], required=stamped)
        if not ok:
            raise ValueError(f"UI 定向采集命令失败，请检查配置与 logs/{log}")
        if on_success is not None:
            on_success()
        return register(ctx, state, request, directory)


def _manifest(root: Path, name: str, envelope: Doc, fields: set[str]) -> Doc:
    try:
        data = ui_store.read_json(root, name)
    except FileNotFoundError:
        raise ValueError(f"缺少 {name}，请迁移至 UI 定向协议 v1") from None
    if set(data) != fields.union(_ENVELOPE):
        raise ValueError(f"{name} 字段不符合定向协议 v1")
    if digest({key: data.pop(key) for key in _ENVELOPE}) != digest(envelope):
        raise ValueError(f"{name} 与当前运行、HEAD、轮次或版本不符")
    return data


def _entries(data: Doc, field: str, seen: set[Slot]) -> list[tuple[Slot, Doc]]:
    keys = {"scene_id", "viewport_id"} | ({"path", "source"} if field == "files" else {"reason"})
    entries = data[field]
    if not isinstance(entries, list):
        raise ValueError(f"capture.json 的 {field} 必须为数组")
    result = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != keys or not all(
            isinstance(value, str) and value.strip() and "\x00" not in value for value in entry.values()
        ):
            raise ValueError(f"capture.json 的 {field} 条目无效")
        slot = entry["scene_id"], entry["viewport_id"]
        if slot in seen:
            raise ValueError(f"槽位重复或冲突 {slot}")
        seen.add(slot)
        result.append((slot, entry))
    return result


def check_exclusive(scope: Doc, plan: Doc, files: list[Doc]) -> None:
    """A byte-identical image cannot attest two mutually exclusive states."""
    groups = {item["id"]: item["exclusive_group"] for item in scope["items"]}
    scenes = {scene["id"]: scene["item_ids"] for scene in plan["scenes"]}
    observed: dict[tuple[str, str], str] = {}
    for image in files:
        for item in scenes[image["scene_id"]]:
            group = groups[item]
            if group and observed.setdefault((image["sha256"], group), item) != item:
                raise ValueError(f"互斥状态 {group} 重复使用同一图片，涉及必验项 {item}")


def output_digest(root: Path, relative: str, request: Doc) -> str:
    """Seal only declared, planned files at command completion, before registration."""
    envelope = {key: request[key] for key in _ENVELOPE}
    out = f"{relative}/out"
    plan = _manifest(root, f"{out}/plan.json", envelope, {"scenes", "uncovered"})
    slots = validate_plan(request["scope"], plan)
    data = _manifest(root, f"{out}/capture.json", envelope, {"plan_sha256", "files", "gaps"})
    hashes = []
    for slot, entry in _entries(data, "files", set()):
        if slot in slots:
            try:
                hashes.append(ui_store.read_png(root, f"{out}/{entry['path']}")[1])
            except FileNotFoundError:
                raise ValueError(f"槽位 {slot} 已登记图片但文件缺失") from None
    return digest(dict(plan=plan, data=data, hashes=hashes))


def register(ctx: StageContext, state: RunState, request: Doc, directory: Path) -> Doc:
    """Resume after a recorded command success without launching another process."""
    relative, payload = _prepare(ctx, state, request, directory)
    root = ctx.store.run_dir
    if digest(ui_store.read_json(root, f"{relative}/request.json")) != digest(payload):
        raise ValueError("UI 采集请求已被替换")
    envelope = {key: request[key] for key in _ENVELOPE}
    out = f"{relative}/out"
    plan = _manifest(root, f"{out}/plan.json", envelope, {"scenes", "uncovered"})
    slots = validate_plan(request["scope"], plan)
    data = _manifest(root, f"{out}/capture.json", envelope, {"plan_sha256", "files", "gaps"})
    if data["plan_sha256"] != digest(plan):
        raise ValueError("采集结果引用的计划摘要无效")

    seen: set[Slot] = set()
    paths: set[str] = set()
    files: list[Doc] = []
    excluded: list[Doc] = []
    gaps: list[Doc] = []
    for slot, entry in _entries(data, "files", seen):
        path = entry["path"]
        if path in paths:
            raise ValueError(f"登记路径重复，涉及槽位 {slot}")
        paths.add(path)
        if slot not in slots:
            excluded.append({"scene_id": slot[0], "viewport_id": slot[1], "reason": "非计划项"})
            continue
        try:
            raw, sha = ui_store.read_png(root, f"{out}/{path}")
        except FileNotFoundError:
            raise ValueError(f"槽位 {slot} 已登记图片但文件缺失") from None
        snapshot = f"{relative}/{len(files):06d}-{sha}.png"
        ui_store.snapshot(root, snapshot, raw)
        files.append({**entry, "path": snapshot, "sha256": sha, "attempt": request["attempt"]})
    cp = state.ui_checkpoint
    if cp and cp.get("phase") == "captured" and cp["output_sha256"] != digest(
        dict(plan=plan, data=data, hashes=[f["sha256"] for f in files])
    ):
        raise ValueError("命令成功后采集清单或图片已被替换")
    check_exclusive(request["scope"], plan, files)
    for slot, gap in _entries(data, "gaps", seen):
        if slot not in slots:
            raise ValueError(f"缺口未指向计划槽位 {slot}")
        gaps.append(gap)
    for scene, view in sorted(slots - seen):
        gaps.append({"scene_id": scene, "viewport_id": view, "reason": "未返回计划图片"})
    batch = {
        **envelope, "scope_sha256": digest(request["scope"]), "plan": plan,
        "plan_sha256": digest(plan), "files": files, "gaps": gaps, "excluded": excluded,
    }
    ui_store.write_json(root, f"{relative}/batch.json", batch)
    return batch
