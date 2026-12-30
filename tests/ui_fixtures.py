"""Offline v1 repository command with actual PNG pixels."""

import hashlib
import json
import os
import struct
import sys
import zlib
from pathlib import Path


def chunk(name, data):
    return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))


def png(pixel=1, *, pixels=None, interlace=0):
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, interlace)
    data = bytes([0, pixel]) if pixels is None else pixels
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(data)) + chunk(b"IEND", b""))


def scope():
    return {"items": [
        {"id": key, "source": "ac:1", "expected": key, "exclusive_group": "mode"}
        for key in ["open", "closed"]
    ], "non_visual": []}


def plan():
    return {"scenes": [
        {"id": key, "order": i, "title": key, "region": "panel", "state": key,
         "expected": key, "item_ids": [key],
         "viewports": [{"id": v, "width": 800, "height": 600} for v in ["a", "b", "c"]]}
        for i, key in enumerate(["open", "closed"])
    ], "uncovered": []}


# A tiny bitmap font keeps names and warnings visible without a browser or fonts.
_FONT = {
    "A": "25755", "B": "65656", "C": "34443", "D": "65556", "E": "74647",
    "F": "74644", "I": "72227", "L": "44447", "M": "57755", "N": "57775",
    "O": "25552", "P": "65644", "R": "65655", "T": "72222", "U": "55552",
    "Y": "55222", "2": "61247", " ": "00000", "?": "61202",
}
_TEXT = {"fold": "OFF 2", "expand": "OFF 2 ADA LEO", "delete": "DELETE ADA? CANNOT UNDO",
         "empty": "CART EMPTY", "wrong": "OFF  2"}
_VIEWS = {"desk": (1280, 800), "wide": (1920, 1080), "phone": (390, 844)}


def screen(key, view):
    width, height = _VIEWS[view]
    scale = width // 150
    lines = []
    for y in range(5):
        ink = b"".join(bytes([0 if int(_FONT[ch][y]) & mask else 255]) * scale
                       for ch in _TEXT[key] for mask in (4, 2, 1, 0))
        lines.append((b"\0" + ink.center(width, b"\xff")) * scale)
    inside = width * 4 // 5
    pad = (b"\0" + (b"\xff" * inside).center(width, b"\xcc")) * (4 * scale)
    card = pad + b"".join(lines) + pad
    margin = b"\0" + bytes([144 if key == "delete" else 204]) * width
    top = (height - 13 * scale) // 2
    pixels = margin * top + card + margin * (height - top - 13 * scale)
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


def repository_capture(request, out, env, mode):
    scenes = []
    for i, item in enumerate(request["scope"]["items"]):
        key = item["id"]
        region, views = ("cart", ["phone"]) if key == "empty" else ("accounts", ["desk", "wide"])
        scenes.append(dict(id=key, order=i, region=region, state=key, title=item["expected"],
                           expected=_TEXT[key], item_ids=[key],
                           viewports=[dict(id=v, width=_VIEWS[v][0], height=_VIEWS[v][1]) for v in views]))
    plan_body = dict(scenes=scenes, uncovered=[])
    if mode == "stale" and env["cycle"] > 1:
        env["head_sha"] = request["base_sha"]
    (out / "plan.json").write_text(json.dumps({**env, **plan_body}))
    canonical = json.dumps(plan_body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    targets = {(g["scene_id"], g["viewport_id"]) for g in request["gaps"]}
    files = []
    for scene in scenes:
        key = scene["id"]
        for viewport in scene["viewports"]:
            view = viewport["id"]
            if env["attempt"] and (key, view) not in targets:
                continue
            if mode == "dialog" and key == "delete" and not env["attempt"]:
                continue
            path = f"{len(files)}.png"
            actual = "wrong" if mode == "impostor" and key == "expand" else key
            (out / path).write_bytes(screen(actual, view))
            files.append(dict(scene_id=key, viewport_id=view, path=path, source="fresh"))
    for i in range(40):
        (out / f"other-{i}.png").write_bytes(png(i))
    capture = dict(**env, plan_sha256=hashlib.sha256(canonical.encode()).hexdigest(), files=files, gaps=[])
    (out / "tmp").write_text(json.dumps(capture))
    (out / "tmp").replace(out / "capture.json")


def main(mode):
    request = json.loads(Path(os.environ["FACTORY_UI_REQUEST"]).read_bytes())
    out = Path(request["output_dir"])
    (out / "called").touch(exist_ok=False)
    if mode == "fail":
        sys.exit("sensitive error")
    if mode == "stamp":
        Path(".git/verify-pass-tree").unlink()
    if mode == "dirty":
        Path("dirty").touch()
    if mode == "legacy":
        return
    env = {k: request[k] for k in ["schema_version", "run_id", "head_sha", "cycle", "attempt"]}
    if request["scope"]["items"][0]["id"] in _TEXT:
        return repository_capture(request, out, env, mode)
    if mode == "version":
        env["schema_version"] = True
    body = plan()
    if env["attempt"] and mode == "shrink":
        body["scenes"][0]["viewports"].pop()
    if env["attempt"] and mode == "expand":
        body["scenes"].append(dict(body["scenes"][0], id="disabled", item_ids=["disabled"], order=2,
                                   viewports=[{"id": "a", "width": 800, "height": 600}]))
    (out / "plan.json").write_text(json.dumps({**env, **body}))
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    files = []
    for i, key in enumerate(["open", "closed"]):
        for j, view in enumerate(["a", "b", "c"]):
            path = f"{key}-{view}.png"
            (out / path).write_bytes(png(j if mode == "same" else i * 3 + j))
            files.append({"scene_id": key, "viewport_id": view, "path": path, "source": "fresh"})
    for i in range(40):
        (out / f"other-{i}.png").write_bytes(png())
    if mode == "conflict":
        files[1]["viewport_id"] = files[0]["viewport_id"]
    if mode == "dup":
        files[1]["path"] = files[0]["path"]
    if mode == "gap":
        files.pop()
        files.append(dict(files[0], scene_id="other", path="outside.png"))
    if mode == "missing":
        (out / files[0]["path"]).unlink()
    if mode == "partial" and not env["attempt"]:
        files.pop()
    if mode == "empty" and not env["attempt"]:
        files.clear()
    if env["attempt"] and mode in ("partial", "wrong", "shrink"):
        files = files[-1:]
    if env["attempt"] and mode == "expand":
        files = [dict(files[0], scene_id="disabled", path="disabled.png")]
        (out / "disabled.png").write_bytes(png(7))
    raw = json.dumps({**env, "plan_sha256": digest, "files": files, "gaps": []})
    if mode == "keys":
        raw = '{"files":[],' + raw[1:]
    (out / "tmp").write_text(raw)
    (out / "tmp").replace(out / "capture.json")


if __name__ == "__main__":
    main(sys.argv[1])


def visual_result(prompt, verdict="pass"):
    path = prompt.split("审查输入引用：`")[1].split("`")[0]
    data = json.loads(Path(path).read_text())
    batch = data["batch"]
    images, items = [], []
    for file in batch["files"]:
        slot = {k: file[k] for k in ("scene_id", "viewport_id", "sha256")}
        decision = verdict if (slot["scene_id"], slot["viewport_id"]) == ("closed", "c") else "pass"
        facts = "panel"
        if slot["scene_id"] in _TEXT:
            raw = (Path(data["snapshot_root"]) / file["path"]).read_bytes()
            actual = next((k for k in _TEXT if raw == screen(k, slot["viewport_id"])), None)
            facts = _TEXT.get(actual, "unknown")
            decision = "pass" if actual == slot["scene_id"] else "gap"
        images.append(dict(slot, facts=facts, relevant=True, region_ok=True, state_ok=decision != "gap",
                           layout_ok=decision != "defect", typography_ok=True, unclipped=True,
                           style_ok=True, readable=True, verdict=decision, reason="panel " + decision))
    for scene in batch["plan"]["scenes"]:
        slots = [dict(scene_id=i["scene_id"], viewport_id=i["viewport_id"]) for i in images
                 if i["scene_id"] == scene["id"] and i["verdict"] == "pass"]
        items.append(dict(id=scene["id"], slots=slots, covered=len(slots) == len(scene["viewports"]), reason="panel"))
    return dict(images=images, items=items, batch_sha256=batch["batch_sha256"],
                status="passed" if all(i["covered"] for i in items) else "failed", additions=[],
                defects=["layout"] if verdict == "defect" else [], needs_human_reason=None)
