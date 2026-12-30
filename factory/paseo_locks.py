"""Cross-process locks shared by Paseo registration and launch."""

import contextlib
import fcntl
import os
from collections.abc import Iterator
from pathlib import Path

from factory.repo_identity import repo_identity_lock_key, resolve_repo_identity


@contextlib.contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    fd: int | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        raise
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


@contextlib.contextmanager
def registration_lock(root: Path, target_key: str) -> Iterator[Path]:
    """Serialize registration across aliases, providers and runs of the same daemon."""
    identity, _ = resolve_repo_identity(root)
    if not identity or not target_key:
        raise ValueError("Cannot determine registration lock")
    base = Path(identity) / "info" / f".factory-paseo-{repo_identity_lock_key(target_key)}"
    with exclusive_lock(base.with_suffix(".lock")):
        yield base.with_suffix(".json")
