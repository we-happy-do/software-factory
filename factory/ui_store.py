"""Descriptor-relative access to repository evidence and controlled snapshots."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import struct
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from factory.store import RunStore

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_PNG = 64 << 20
_MAX_PIXELS_BYTES = 128 << 20


def _parts(relative: str) -> list[str]:
    parts = relative.split("/")
    if "\\" in relative or "\0" in relative or {"", ".", ".."}.intersection(parts):
        raise ValueError("UI 文件路径必须为规范相对路径")
    return parts


@contextlib.contextmanager
def _parent(root: Path, relative: str, *, create: bool = False) -> Iterator[tuple[int, str]]:
    *parents, leaf = _parts(relative)
    absolute = root.absolute()
    fd = os.open(absolute.anchor, _DIR)
    try:
        for part in [*absolute.parts[1:], *parents]:
            if part == "..":
                raise ValueError("UI 根目录包含上级路径")
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, leaf
    finally:
        os.close(fd)


def create_attempt(root: Path, relative: str) -> None:
    with _parent(root, relative, create=True) as (fd, name):
        os.mkdir(name, 0o700, dir_fd=fd)
    with _parent(root, relative + "/out") as (fd, name):
        os.mkdir(name, 0o700, dir_fd=fd)


def write_json(root: Path, relative: str, doc: dict[str, Any]) -> None:
    with _parent(root, relative) as (fd, name):
        RunStore.write_json_atomic(Path(name), doc, dir_fd=fd)


def _finish_publication(fd: int, name: str) -> None:
    # A crash between link and unlink leaves exactly one private alias.
    target = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if target.st_nlink != 2 or not stat.S_ISREG(target.st_mode):
        return
    for entry in os.listdir(fd):
        if not re.fullmatch(rf"\.{re.escape(name)}-[0-9a-f]{{32}}\.tmp", entry):
            continue
        with contextlib.suppress(FileNotFoundError):
            if os.path.samestat(target, os.stat(entry, dir_fd=fd, follow_symlinks=False)):
                os.unlink(entry, dir_fd=fd)
                return


def snapshot(root: Path, relative: str, data: bytes) -> None:
    with _parent(root, relative) as (fd, name):
        temp = f".{name}-{secrets.token_hex(16)}.tmp"
        target = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            with os.fdopen(target, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            # Publish without replacing a snapshot from an earlier registration.
            try:
                os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError:
                _finish_publication(fd, name)
                if _read(root, relative, _MAX_PNG) != data:
                    raise ValueError("已有 UI 快照与当轮内容冲突") from None
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=fd)
        os.fsync(fd)


def _read(root: Path, relative: str, limit: int) -> bytes:
    with _parent(root, relative) as (fd, name):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("UI 证据必须为普通文件")
        target = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(target, "rb") as stream:
            actual = os.fstat(target)
            if not os.path.samestat(info, actual) or actual.st_nlink != 1 or actual.st_size > limit:
                raise ValueError("UI 文件已替换、有别名或过大")
            data = stream.read(limit + 1)
            if len(data) != actual.st_size:
                raise ValueError("UI 文件大小已变化")
            return data


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("UI JSON 含重复字段")
    return obj


def read_json(root: Path, relative: str) -> dict[str, Any]:
    raw = _read(root, relative, 8 << 20)
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        json.dumps(doc, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise ValueError("UI JSON 非法或含重复字段") from None
    if not isinstance(doc, dict):
        raise ValueError("UI JSON 必须为对象")
    return doc


_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
          (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))


def _rows(header: bytes) -> list[tuple[int, int]]:
    if len(header) != 13:
        raise ValueError("PNG IHDR 长度无效")
    w, h, depth, color, method, filters, interlace = struct.unpack(">IIBBBBB", header)
    if (not min(w, h) or max(w, h) >= 2**31 or depth not in _DEPTHS.get(color, ())
            or method or filters or interlace > 1):
        raise ValueError("PNG 图像参数无效")
    bits = depth * _CHANNELS[color]
    rows = []
    for x, y, dx, dy in (_ADAM7 if interlace else ((0, 0, 1, 1),)):
        if w > x and h > y:
            width, height = (w - x + dx - 1) // dx, (h - y + dy - 1) // dy
            rows.append((1 + (width * bits + 7) // 8, height))
    return rows


def _pixels(header: bytes, compressed: bytearray) -> None:
    rows = _rows(header)
    size = sum(width * height for width, height in rows)
    if size > _MAX_PIXELS_BYTES:
        raise ValueError("PNG 解压大小超过限制")
    stream = zlib.decompressobj()
    try:
        pixels = stream.decompress(compressed, size + 1)
    except zlib.error:
        raise ValueError("PNG 压缩数据损坏") from None
    if len(pixels) != size or not stream.eof or stream.unused_data:
        raise ValueError("PNG 像素数据长度异常")
    start = 0
    for width, height in rows:
        end = start + width * height
        if max(pixels[start:end:width]) > 4:
            raise ValueError("PNG 过滤器无效")
        start = end


def _validate_png(data: bytes) -> None:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("PNG 签名错误")
    cursor, header, palette, seen_idat, closed = 8, b"", False, False, False
    compressed = bytearray()
    while cursor + 12 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, cursor)
        end = cursor + 8 + length
        if end + 4 > len(data) or not kind.isalpha() or kind[2] & 32:
            raise ValueError("PNG 块边界或类型错误")
        if zlib.crc32(data[cursor + 4:end]) != struct.unpack_from(">I", data, end)[0]:
            raise ValueError("PNG 校验失败")
        body = data[cursor + 8:end]
        cursor = end + 4
        if not header:
            if kind != b"IHDR" or length != 13:
                raise ValueError("PNG 缺少合法 IHDR")
            header = body
        elif kind == b"PLTE":
            if (palette or seen_idat or header[9] in (0, 4) or not 0 < length <= 768 or length % 3
                    or (header[9] == 3 and length // 3 > 2 ** header[8])):
                raise ValueError("PNG 调色板无效")
            palette = True
        elif kind == b"IDAT":
            if closed or (header[9] == 3 and not palette):
                raise ValueError("PNG IDAT 顺序错误")
            compressed.extend(body)
            seen_idat = True
        elif kind == b"IEND" and not length and cursor == len(data) and seen_idat:
            _pixels(header, compressed)
            return
        elif not kind[0] & 32:
            raise ValueError("PNG 关键块非法")
        elif seen_idat:
            closed = True
    raise ValueError("PNG 缺少结束块")


def read_png(root: Path, relative: str) -> tuple[bytes, str]:
    if not relative.lower().endswith(".png"):
        raise ValueError("仅允许 PNG 证据")
    data = _read(root, relative, _MAX_PNG)
    _validate_png(data)
    return data, hashlib.sha256(data).hexdigest()
