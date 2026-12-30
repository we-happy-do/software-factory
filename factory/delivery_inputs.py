"""Read-only material snapshots and local Git facts for delivery previews."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from functools import cache
from pathlib import Path
from typing import Any

from . import git_ops, repo_identity, repo_registry

Doc = dict[str, Any]
MATERIAL_LIMIT = 4 * 1024 * 1024


class InputError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _read(path: Path, *, registry: bool = False) -> bytes:
    path = path.expanduser().absolute()
    blocked = {"claude.md", ".git", ".ssh", ".aws", ".netrc", "credentials", "credentials.json"}
    if not registry:
        blocked.update({".factory", ".worktrees"})
    if git_ops._is_secret_path(str(path)) or any(
        part.lower().startswith(".env") or part.lower() in blocked for part in path.parts
    ):
        raise ValueError("protected path")
    # Traverse using directory descriptors so an ancestor cannot be swapped for a link.
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        if not stat.S_ISREG(os.stat(path.name, dir_fd=directory, follow_symlinks=False).st_mode):
            raise ValueError("regular file required")
        fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("single regular file required")
        data = stream.read(MATERIAL_LIMIT + 1)
        if len(data) > MATERIAL_LIMIT:
            raise ValueError("material too large")
        return data


def read_material(path: Path) -> bytes:
    return _read(path)


def _unique(pairs: list[tuple[str, Any]]) -> Doc:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def parse_object(data: bytes) -> Doc:
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        raise ValueError("object required")
    json.dumps(obj, allow_nan=False, ensure_ascii=False).encode("utf-8")
    return obj


def _git(root: Path, *args: str) -> bytes:
    env = {key: val for key, val in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1")
    return subprocess.run(
        ["git", "-C", str(root), "--literal-pathspecs", *args],
        env=env,
        check=True,
        capture_output=True,
        timeout=15,
    ).stdout


def _pin(root: Path, branch: str, name: str) -> str:
    ref = f"refs/remotes/origin/{branch}"
    try:
        if _git(root, "rev-parse", "--show-toplevel") != os.fsencode(root) + b"\n":
            raise InputError("INVALID_BASE", f"{name} 请将注册根目录设为 Git 工作树顶层")
        _git(root, "check-ref-format", ref)
        oid = _git(root, "show-ref", "--verify", "--hash", ref).decode("ascii").strip()
        return _git(root, "rev-parse", "--verify", oid + "^{commit}").decode("ascii").strip()
    except InputError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise InputError("INVALID_BASE", f"{name} 请核实本地 {ref} 提交") from exc


def check_pinned_path(root: Path, sha: str, path: str, name: str) -> None:
    """Inspect every existing prefix without reading blobs or following links."""
    prefix = Path()
    for part in Path(path).parts:
        prefix /= part
        try:
            entry = _git(root, "ls-tree", "-z", sha, "--", str(prefix))
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise InputError("INVALID_BASE", f"{name} 请核实基线 {sha} 的路径 {path}") from exc
        if not entry:
            return
        mode = entry.partition(b" ")[0]
        allowed = (b"100644", b"100755") if str(prefix) == path else (b"040000",)
        if mode not in allowed:
            raise InputError(
                "FORBIDDEN_PATH", f"{name}.paths 请在固定基线使用无链接的普通文件路径 {path}"
            )


def repo_facts(
    names: list[str], config: Path | None, *, roots: dict[str, Path] | None = None
) -> Doc:
    """Collect only approved fields. Keep working paths out of frozen facts."""

    @cache
    def reader(path: Path, *, required: bool) -> Doc:
        try:
            return parse_object(_read(path, registry=path != config))
        except FileNotFoundError:
            if required or path == config:
                raise
            return {}

    if {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"} & os.environ.keys():
        raise InputError("INVALID_BASE", "请清除重定向仓库的 Git 环境变量后重试")
    facts = {}
    try:
        registered = repo_registry.list_registered_repo_names(config, reader=reader)
        for name in dict.fromkeys(names):
            if name not in registered or "/" in name or "\\" in name or name in {".", ".."}:
                raise InputError("UNKNOWN_REPO", f"targets.repo {name} 请使用已注册的仓名")
            cfg = repo_registry.load_repo_config(name, config, reader=reader)
            root = Path(cfg.root)
            identity, _ = repo_identity.resolve_repo_identity(root)
            if not identity:
                raise InputError("INVALID_BASE", f"{name} 请核实配置的 Git 仓库")
            facts[name] = {
                "canonical_id": identity,
                "base_branch": cfg.base_branch,
                "pinned_base_sha": _pin(root, cfg.base_branch, name),
                "command_keys": sorted(
                    k
                    for k, argv in cfg.commands.items()
                    if k.strip()
                    and argv
                    and argv[0].strip()
                    and all("\x00" not in arg for arg in argv)
                ),
                "forbidden_path_globs": cfg.forbidden_path_globs,
                "ratchet_paths": cfg.ratchet_paths,
            }
            if roots is not None:
                roots[name] = root
    except InputError:
        raise
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        raise InputError("INVALID_CONFIG", "config 请核实注册表、仓级配置和文件路径") from exc
    return facts
