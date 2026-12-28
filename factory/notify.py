"""L1 best-effort desktop notifications via `notify-send`."""

from __future__ import annotations

import shutil
import subprocess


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
