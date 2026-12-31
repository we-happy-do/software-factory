"""L1 best-effort desktop notifications and shared notify.log error recording."""

from __future__ import annotations

import contextlib
import shutil
import subprocess
from datetime import datetime, timezone
from typing import Any


def log_notify_error(store: Any, event: str, caller_id: str, exc: Exception) -> None:
    """Best-effort append of a notification or title-sync error to notify.log."""
    if store is None:
        return
    with contextlib.suppress(Exception):
        store.logs_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with (store.logs_dir / "notify.log").open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] event={event} caller_agent_id={caller_id} error={type(exc).__name__}: {exc}\n")


def send_desktop_notification(title: str, body: str, *, enabled: bool = True) -> bool:
    """Send a best-effort desktop notification; silently return False if unavailable."""
    if not enabled:
        return False
    notify_bin = shutil.which("notify-send")
    if not notify_bin:
        return False
    try:
        proc = subprocess.run(
            [notify_bin, "--", title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0
