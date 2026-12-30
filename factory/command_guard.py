"""One-command lock owner. Run as an isolated script with only stdlib imports."""

from __future__ import annotations

import contextlib
import os
import select
import signal
import subprocess
import sys
import time


def _adopt_orphans() -> None:
    """On Linux, orphaned descendants report to this guard instead of init."""
    if sys.platform == "linux":
        import ctypes

        pr_set_child_subreaper = 36
        if ctypes.CDLL(None, use_errno=True).prctl(pr_set_child_subreaper, 1, 0, 0, 0) != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))


def _leader_running(proc: subprocess.Popen[bytes]) -> bool:
    # Leave the leader waitable until after killpg so its PGID cannot be reused.
    if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
        flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
        # This isolated guard owns only the leader and its adopted descendants.
        # Bound each drain so a busy fork loop cannot starve timeout/cancellation.
        for _ in range(256):
            exited = os.waitid(os.P_ALL, 0, flags)
            if exited is None:
                return True
            if exited.si_pid == proc.pid:
                return False
            os.waitpid(exited.si_pid, 0)
        return os.waitid(os.P_PID, proc.pid, flags) is None
    return proc.poll() is None


def main() -> int:
    """Hold inherited lock FDs through command cleanup, even if the worker disappears."""
    parent = select.poll()
    parent_fd = int(sys.argv[1])
    parent.register(parent_fd, select.POLLIN)
    # Gated senders must register with their dispatcher before launching the CLI.
    args = sys.argv[2:]
    if args[0] == "--gated":
        if os.read(parent_fd, 1) != b"1":
            return 125
        args = args[1:]
    ready_fd = None
    if args[0] == "--ready":
        ready_fd = int(args[1])
        args = args[2:]
    timeout = float(args[0])
    cmd = args[1:]
    if parent.poll(0):
        return 125
    _adopt_orphans()
    try:
        # stderr is the worker's log. Only the guard can write to the status pipe.
        proc = subprocess.Popen(cmd, start_new_session=True, close_fds=True, stdout=sys.stderr)
    except OSError as exc:
        print(f"\n[factory:cmd_runner] Failed to execute command {cmd[0]!r}: {exc}", file=sys.stderr)
        return 126 if isinstance(exc, PermissionError) else 127

    deadline = time.monotonic() + timeout
    try:
        if ready_fd is not None:
            with contextlib.suppress(OSError):
                os.write(ready_fd, f"{proc.pid}\n".encode("ascii"))
            os.close(ready_fd)
        while _leader_running(proc):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(f"\n[factory:cmd_runner] Command timed out after {args[0]}s", file=sys.stderr)
                print("timeout")
                return 124
            if parent.poll(max(1, int(min(50, remaining * 1000)))):
                return 125
    finally:
        # A successful wrapper can exit while commands it spawned are still running.
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        rc = proc.wait()
        if sys.platform == "linux":
            # Wait for exit, not merely for delivery of SIGKILL. Ignore detached groups.
            with contextlib.suppress(ChildProcessError):
                while True:
                    os.waitpid(-proc.pid, 0)
    # POSIX exit status cannot represent a negative signal number.
    if rc < 0:
        print(rc)
    return rc


if __name__ == "__main__":
    sys.exit(main())
