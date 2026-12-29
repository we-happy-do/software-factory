"""Guarded command results, FD isolation and worker cancellation."""

import contextlib
import ctypes
import fcntl
import multiprocessing
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path

from factory.cmd_runner import run_logged_command
from factory.operation_locks import acquire_operation, probe_operation_locks
from factory.phase_locks import PhaseLockManager


def _verify(mgr, run_id):
    deadline = time.monotonic() + 5

    def wait(kind, holders):
        if time.monotonic() > deadline:
            raise AssertionError((kind, holders))

    return acquire_operation(
        mgr, group="heavy-web", operation="verify", run_id=run_id, repo_name="demo",
        repo_identity="demo", max_slots=2, on_wait=wait, sleep_fn=lambda _: time.sleep(0.005),
    )


def _run_worker(tmp):
    def cancel(*_):
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, cancel)
    with _verify(PhaseLockManager(tmp), "old") as fds:
        run_logged_command(
            ["sh", "wrapper.sh", sys.executable], tmp, tmp / "log", guard_fds=fds, timeout_sec=30,
        )


class TestOperationCommands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.mgr = PhaseLockManager(self.tmp)

    @unittest.skipUnless(sys.platform == "linux", "Linux subreaper")
    def test_guard_reaps_orphans_while_leader_runs(self):
        script = """
import os, time
from pathlib import Path
child = os.fork()
if child == 0:
    orphan = os.fork()
    if orphan:
        Path("orphan").write_text(str(orphan))
    os._exit(0)
os.waitpid(child, 0)
pid = Path("orphan").read_text()
for _ in range(100):
    if not Path("/proc", pid).exists():
        raise SystemExit(0)
    time.sleep(0.01)
raise SystemExit("orphan still present")
"""
        with _verify(self.mgr, "verify") as fds:
            result = run_logged_command(
                [sys.executable, "-c", script], self.tmp, self.tmp / "log", guard_fds=fds, timeout_sec=5,
            )
        self.assertEqual(result.returncode, 0, result.tail)

    def test_exit_status_timeout_and_start_error(self):
        with _verify(self.mgr, "verify") as fds:
            for cmd, rc, timeout in (
                ([sys.executable, "-c", "exit(124)"], 124, False),
                (["sleep", "10"], 124, True),
                (["./missing"], 127, False),
                (["."], 126, False),
                ([sys.executable, "-c", "import os; os.kill(os.getpid(), 9)"], -9, False),
            ):
                with self.subTest(cmd=cmd):
                    result = run_logged_command(cmd, self.tmp, self.tmp / "log", guard_fds=fds, timeout_sec=1)
                    self.assertEqual((result.returncode, result.timed_out), (rc, timeout))
                    self.assertEqual("timed out" in result.tail, timeout)
                    if rc in (126, 127):
                        self.assertIn("Failed to execute command", result.tail)

    def test_guard_preserves_argv_logs_and_clean_env_without_forwarding_locks(self):
        script = """
import os, sys
for fd in sys.argv[2:]:
    try:
        os.fstat(int(fd))
    except OSError:
        continue
    raise SystemExit("inherited FD")
print(sys.argv[1], os.environ['DEMO'], 'PYTHONPATH' in os.environ, flush=True)
print('stderr', file=sys.stderr)
"""
        with _verify(self.mgr, "verify") as fds:
            result = run_logged_command(
                [sys.executable, "-c", script, "a b;$*", *map(str, fds)],
                self.tmp, self.tmp / "log", guard_fds=fds,
                env_overrides={"DEMO": "yes", "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            )
            self.assertEqual(result.returncode, 0, result.tail)
            self.assertEqual(result.tail, "a b;$* yes False\nstderr")

    def test_wrapped_command_worker_killed(self):
        self._check_wrapper(signal.SIGKILL)

    def test_wrapped_command_worker_cancelled(self):
        self._check_wrapper(signal.SIGTERM)

    def test_wrapper_exiting_before_background_command(self):
        self._check_wrapper(None)

    def _adopt_orphans(self):
        # Adopt any orphan the guard leaves behind so waitpid can distinguish a
        # running process from a zombie, even if its file locks have gone away.
        prctl = ctypes.CDLL(None).prctl
        previous = ctypes.c_int()
        self.assertEqual(prctl(37, ctypes.byref(previous), 0, 0, 0), 0)  # PR_GET_CHILD_SUBREAPER
        self.assertEqual(prctl(36, 1, 0, 0, 0), 0)  # PR_SET_CHILD_SUBREAPER
        self.addCleanup(prctl, 36, previous.value, 0, 0, 0)

    @unittest.skipUnless(sys.platform == "linux", "Linux subreaper semantics")
    def test_new_holder_can_enter_only_after_same_group_descendant_exits(self):
        self._adopt_orphans()
        (self.tmp / "nested.py").write_text("""
import os, resource, time
with open('pid', 'w') as f:
    for _ in range(min(150000, resource.getrlimit(resource.RLIMIT_NOFILE)[0] - 32)):
        os.open(os.devnull, os.O_RDONLY)
    print(os.getpid(), file=f, flush=True)
    time.sleep(15)
""")
        cmd = ["sh", "-c", '"$1" nested.py & while [ ! -s pid ]; do sleep 0.01; done', "wrapper", sys.executable]
        with _verify(self.mgr, "old") as fds:
            result = run_logged_command(cmd, self.tmp, self.tmp / "log", guard_fds=fds, timeout_sec=5)
            self.assertEqual(result.returncode, 0, result.tail)
        pid = int((self.tmp / "pid").read_text())
        with _verify(self.mgr, "new"):
            try:
                adopted = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                return
            if adopted == (0, 0):
                os.waitpid(pid, 0)
            self.fail(f"guard released both locks without reaping the descendant: waitpid={adopted}")

    @unittest.skipUnless(sys.platform == "linux", "Linux subreaper semantics")
    def test_guard_does_not_kill_or_wait_for_detached_session(self):
        self._adopt_orphans()
        script = """
import os, time
if os.fork() == 0:
    os.setsid()
    with open("detached", "w") as f:
        print(os.getpid(), file=f)
    time.sleep(4)
else:
    while not os.path.isfile("detached") or not os.stat("detached").st_size:
        time.sleep(0.01)
"""
        with _verify(self.mgr, "old") as fds:
            result = run_logged_command(
                [sys.executable, "-c", script], self.tmp, self.tmp / "log", guard_fds=fds, timeout_sec=5,
            )
        pid = int((self.tmp / "detached").read_text())
        self.assertEqual(os.waitpid(pid, os.WNOHANG), (0, 0))
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        self.assertEqual(result.returncode, 0, result.tail)

    def _check_wrapper(self, sig):
        wait = "wait" if sig else 'while [ ! -s sentinel ]; do sleep 0.01; done'
        (self.tmp / "wrapper.sh").write_text(f'"$1" nested.py &\n{wait}\n')
        (self.tmp / "nested.py").write_text("""
import fcntl, os, time
with open('sentinel', 'w') as f:
    fcntl.flock(f, fcntl.LOCK_EX)
    print(os.getpgrp(), file=f, flush=True)
    time.sleep(25)
""")
        sentinel = self.tmp / "sentinel"
        worker = multiprocessing.get_context("spawn").Process(target=_run_worker, args=(self.tmp,))
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while worker.is_alive() and time.monotonic() < deadline:
                if sentinel.exists() and sentinel.read_text().strip():
                    break
                time.sleep(0.01)
            self.assertTrue(sentinel.is_file())
            if sig:
                self.assertEqual(len(self.mgr.probe_verify_slots(2)), 1)
                self.assertEqual(len(probe_operation_locks(self.mgr)), 1)
                os.kill(worker.pid, sig)
            worker.join(timeout=5)
            self.assertEqual(worker.exitcode, {signal.SIGKILL: -9, signal.SIGTERM: 143, None: 0}[sig])
            with _verify(self.mgr, "new"), sentinel.open("r") as probe:
                # Even the grandchild must have released its own file before the next operation.
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual([m["run_id"] for m in self.mgr.probe_verify_slots(2)], ["new"])
            self.assertEqual(probe_operation_locks(self.mgr), [])
            self.assertEqual(self.mgr.probe_verify_slots(2), [])
        finally:
            if worker.is_alive():
                worker.kill()
                worker.join(timeout=5)
            if sentinel.is_file() and sentinel.read_text().strip():
                with sentinel.open() as probe, contextlib.suppress(ProcessLookupError):
                    try:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        os.killpg(int(sentinel.read_text()), signal.SIGKILL)
