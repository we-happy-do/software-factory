"""Read-only discovery of configured and standalone repositories without following links."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from factory import repo_registry as registry
from factory.models import IntakeSpec, RepoConfig, RunState
from factory.queue_models import QueueRegistryEntry
from factory.queue_store import QueueStore, resolve_queue_dir
from factory.registry_queue import _parse_defaults_queue

_DIR = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW


@contextmanager
def directory(path: Path) -> Iterator[int]:
    """Open each component relative to a pinned parent, including the root."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("invalid path")
    fd = os.open("/", _DIR)
    try:
        for component in path.parts[1:]:
            child = os.open(component, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _normalized(path: Path) -> Path:
    absolute = path.expanduser().absolute()
    if ".." in absolute.parts:
        # Check even components cancelled by ".." before using the canonical path.
        current = Path(absolute.anchor)
        for part in absolute.parts[1:]:
            if part == "..":
                with directory(current):
                    pass
                current = current.parent
            else:
                current /= part
        return current
    return absolute


def read_object(fd: int, name: str) -> dict:
    if "/" in name or not stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
        raise ValueError("invalid file")
    file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(file_fd, "rb") as stream:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("unsafe file")
        value = json.loads(stream.read().decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("expected object")
        return value


def _read(path: Path, *, required: bool = False) -> dict:
    try:
        with directory(path.parent) as fd:
            return read_object(fd, path.name)
    except FileNotFoundError:
        if required:
            raise
        return {}


def _registry(config: Path | None) -> dict:
    path = _normalized(config or registry.DEFAULT_USER_CONFIG_PATH)
    data = _read(path, required=True)
    registry._validate_registry_envelope(data, path)
    return data


def queue_entries(config: Path | None) -> dict[str, QueueRegistryEntry]:
    defaults = _registry(config).get("defaults") or {}
    queue = QueueStore(resolve_queue_dir(_parse_defaults_queue(defaults), _normalized(config) if config else None, follow_symlinks=False))
    return queue.load_registry(reader=_read)


def queue_roots(entries: dict[str, QueueRegistryEntry]) -> dict[Path, str]:
    """Derive each root from one matching <root>/.factory/runs/<id> intake."""
    roots = {}
    for entry in entries.values():
        try:
            path = Path(entry.run_dir)
            if not path.is_absolute() or path.parts[-3:] != (".factory", "runs", entry.run_id):
                continue
            root = _normalized(path.parents[2])
            if root in roots:
                continue
            with directory(root / ".factory/runs" / entry.run_id) as fd:
                intake = IntakeSpec.from_dict(read_object(fd, "intake.json"))
            if (intake.run_id == entry.run_id and intake.target_repo.name == entry.repo_name
                    and intake.target_repo.root == str(root)):
                roots[root] = entry.repo_name
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return roots


def _config(name: str | None, root: Path, user: dict) -> RepoConfig:
    # Keep the authorization snapshot immutable and isolate other invalid entries.
    def reader(path: Path, *, required: bool) -> dict:
        if path == registry.DEFAULT_EXAMPLE_CONFIG_PATH:
            return _read(path, required=True)
        if path == registry.DEFAULT_USER_CONFIG_PATH:
            return {**user, "repos": {name: user["repos"][name]} if name else {}}
        if path != root / ".factory/repo.json":
            raise ValueError("unexpected configuration path")
        override = _read(path)
        if override.get("root", str(root)) != str(root):
            raise ValueError("root override")
        return override

    cfg = registry.load_repo_config(name or root, reader=reader)
    if cfg.root != str(root):
        raise ValueError("root changed")
    return cfg


def _records(root: Path, name: str | None, user: dict):
    try:
        cfg = _config(name, root, user)
    except Exception:
        cfg = None
        yield None, None, None, "CONFIG_FALLBACK"
    runs = root / ".factory/runs"
    with directory(root):
        try:
            with directory(runs) as fd:
                ids = sorted(os.listdir(fd))
        except FileNotFoundError:
            return
    for rid in ids:
        try:
            with directory(runs / rid) as fd:
                st = RunState.from_dict(read_object(fd, "state.json"))
                intake = IntakeSpec.from_dict(read_object(fd, "intake.json"))
            if (st.run_id != rid or intake.run_id != rid or st.schema_version != 1
                    or intake.target_repo.root != str(root) or intake.target_repo.name != st.repo_name):
                raise ValueError("identity mismatch")
            yield st, intake, cfg, str(runs / rid)
        except Exception:
            yield None, None, None, "INVALID_RUN"


def iter_managed_runs(
    config_path: Path | None, repo: str | None, *, queue: dict[str, QueueRegistryEntry] | None = None,
) -> Iterator[tuple[RunState | None, IntakeSpec | None, RepoConfig | None, str]]:
    try:
        user = _registry(config_path)
    except Exception:
        yield None, None, None, "CONFIG_UNAVAILABLE"
        return
    entries = user.get("repos") or {}
    roots = {}
    selected = None
    for name, entry in entries.items():
        try:
            raw = entry["root"]
            if not isinstance(raw, str) or not raw.strip() or not name.strip():
                raise ValueError("invalid registration")
            root = _normalized(Path(raw))
            # An alias selects a root. It must not change the root's configuration.
            roots.setdefault(root, name)
            if name == repo:
                selected = root
        except Exception:
            if repo is None or repo == name:
                yield None, None, None, "INVALID_ROOT"
    if repo is None:
        try:
            for root in queue_roots(queue if queue is not None else queue_entries(config_path)):
                roots.setdefault(root, None)
        except Exception:
            yield None, None, None, "QUEUE_UNAVAILABLE"
    else:
        if repo not in entries and repo.strip():
            try:
                selected = _normalized(Path(repo))
                if selected not in roots:
                    with directory(selected / ".factory/runs"):
                        roots[selected] = None
            except (ValueError, OSError, RuntimeError):
                selected = None
        if selected not in roots:
            yield None, None, None, "REPO_NOT_REGISTERED"
            return
        roots = {selected: roots[selected]}
    for root, name in roots.items():
        try:
            yield from _records(root, name, user)
        except Exception:
            yield None, None, None, "INVALID_ROOT"
