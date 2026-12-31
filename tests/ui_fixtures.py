"""Lightweight offline UI visual fixture helpers for tests."""

from __future__ import annotations

import re
import struct
import zlib
from pathlib import Path

_UI_DIR_RE = re.compile(r"UI 截图目录：`([^`]+)`")


def chunk(name: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))


def png(pixel: int = 1, *, pixels: bytes | None = None, interlace: int = 0) -> bytes:
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, interlace)
    data = bytes([0, pixel]) if pixels is None else pixels
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(data))
        + chunk(b"IEND", b"")
    )


def visual_result(
    prompt: str = "",
    *,
    status: str = "passed",
    defects: list[str] | None = None,
    write_png: bool = True,
    filename: str = "shot-0.png",
    pixel: int = 0,
) -> dict:
    if write_png and status == "passed":
        match = _UI_DIR_RE.search(prompt)
        if match:
            ui_dir = Path(match.group(1))
            ui_dir.mkdir(parents=True, exist_ok=True)
            (ui_dir / filename).write_bytes(png(pixel))
    return {
        "status": status,
        "defects": list(defects or []),
        "needs_human_reason": "need human check" if status == "needs_human" else None,
        "summary": f"visual {status}",
    }
