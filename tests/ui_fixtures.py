"""Lightweight offline UI capture fixture for tests."""

from __future__ import annotations

import os
import struct
import sys
import zlib
from pathlib import Path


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


def visual_result(_prompt: str = "", *, status: str = "passed", defects: list[str] | None = None) -> dict:
    return {
        "status": status,
        "defects": list(defects or []),
        "needs_human_reason": "need human check" if status == "needs_human" else None,
        "summary": f"visual {status}",
    }


def main(mode: str = "ok") -> None:
    if mode == "fail":
        sys.stderr.write("ui_evidence command failed\n")
        raise SystemExit(1)
    out_dir = Path(os.environ.get("FACTORY_UI_OUTPUT_DIR") or (Path.cwd() / "test-results" / "evidence"))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "shot-0.png").write_bytes(png(0))
    if mode == "multi":
        (out_dir / "shot-1.png").write_bytes(png(1))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "ok")
