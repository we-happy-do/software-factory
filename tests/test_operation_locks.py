"""Cross-process operation group and verification slot boundaries."""

import errno
import fcntl
import multiprocessing
import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from factory.operation_locks import acquire_operation, probe_operation_locks
from factory.phase_locks import PhaseLockManager
from factory.repo_identity import repo_identity_lock_key

GROUP = "前端/网站"


def _worker(queue_dir, group, operation, pipe, counts):
    reported = False

    def on_wait(kind, holders):
        nonlocal reported
        if not reported:
            pipe.send((kind, holders))
            reported = True

    with acquire_operation(
        PhaseLockManager(queue_dir), group=group, operation=operation, run_id=operation,
        repo_name=operation, repo_identity="/" + operation, max_slots=2,
        on_wait=on_wait, sleep_fn=time.sleep,
    ) as fds:
        if group == GROUP:
            with counts.get_lock():
                counts[0] += 1
                counts[1] = max(counts[1], counts[0])
        pipe.send(("entered", len(fds)))
        if pipe.poll(15):
            pipe.recv()
        if group == GROUP:
            with counts.get_lock():
                counts[0] -= 1


class TestOperationLocks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.mgr = PhaseLockManager(tmp.name)
        self.mgr.lock_dir.mkdir()
        self.ctx = multiprocessing.get_context("spawn")
        self.counts = self.ctx.Array("i", 2)

    def _start(self, op, group=GROUP):
        parent, child = self.ctx.Pipe()
        self.addCleanup(parent.close)
        p = self.ctx.Process(target=_worker, args=(self.mgr.queue_dir, group, op, child, self.counts))
        p.start()
        child.close()

        def cleanup():
            if p.is_alive():
                p.kill()
            p.join(5)
            p.close()

        self.addCleanup(cleanup)
        return p, parent

    def _receive(self, pipe):
        self.assertTrue(pipe.poll(5))
        return pipe.recv()

    def _acquire(self, operation="verify", on_wait=None, sleep_fn=None):
        return acquire_operation(
            self.mgr, group=GROUP, operation=operation, run_id="new",
            repo_name="repo", repo_identity="/repo", max_slots=1,
            on_wait=on_wait or self.fail_wait, sleep_fn=sleep_fn or self.fail,
        )

    def fail_wait(self, kind, holders):
        self.fail((kind, holders))

    def test_group_is_shared_across_operations(self):
        setup, gate = self._start("workspace_setup")
        self.assertEqual(self._receive(gate), ("entered", 1))
        waiters = [self._start(op) for op in ("ui_evidence", "verify")]
        other, other_gate = self._start("ui_evidence", "other-group")
        self.assertEqual(self._receive(other_gate), ("entered", 1))
        for _, pipe in waiters:
            self.assertEqual(self._receive(pipe), ("WAITING_GROUP_LOCK", ["workspace_setup"]))
        self.assertEqual(self.mgr.probe_verify_slots(2), [])
        self.assertEqual({m["group"] for m in probe_operation_locks(self.mgr)}, {GROUP, "other-group"})
        other_gate.send(True)
        gate.send(True)
        for _, pipe in waiters:
            pipe.send(True)
        for worker in (setup, other, *(p for p, _ in waiters)):
            worker.join(5)
            self.assertEqual(worker.exitcode, 0)
        self.assertEqual([self._receive(pipe) for _, pipe in waiters], [("entered", 1), ("entered", 2)])
        self.assertEqual(self.counts[1], 1)

    def test_contention_releases_partial_claims(self):
        for name in ("verify-select", "verify-slot-0", "verify-slot-2"):
            path = self.mgr.lock_dir / (name + ".lock")
            with self.subTest(name=name), path.open("w+") as blocker:
                blocker.write('{"run_id": "old"}')
                blocker.flush()
                fcntl.flock(blocker, fcntl.LOCK_EX)
                waits = []

                def waiting(kind, holders, events=waits):
                    self.assertEqual(probe_operation_locks(self.mgr), [])
                    with self._acquire("workspace_setup"):
                        events.append((kind, holders))

                def release(dt, fd=blocker):
                    self.assertEqual(dt, 0.25)
                    self.assertEqual(probe_operation_locks(self.mgr), [])
                    fcntl.flock(fd, fcntl.LOCK_UN)

                with self._acquire(on_wait=waiting, sleep_fn=release):
                    self.assertEqual(waits, [("WAITING_VERIFY_SLOT", [] if name == "verify-select" else ["old"])])

    def test_release_on_error_and_kill(self):
        for target in ("operation_locks", "phase_locks"):
            with (
                patch(f"factory.{target}._write_metadata_fd", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
                self._acquire(),
            ):
                self.fail()
            self.assertEqual(probe_operation_locks(self.mgr), [])
            self.assertEqual(self.mgr.probe_verify_slots(2), [])
        with self.assertRaises(ValueError), self._acquire():
            raise ValueError
        p, pipe = self._start("verify")
        self.assertEqual(self._receive(pipe), ("entered", 2))
        self.assertEqual(probe_operation_locks(self.mgr)[0]["pid"], p.pid)
        p.kill()
        p.join(5)
        self.assertEqual(probe_operation_locks(self.mgr), [])
        self.assertEqual(self.mgr.probe_verify_slots(2), [])

    def test_shared_fds_preserve_locks_and_metadata_until_last_close(self):
        with ExitStack() as stack:
            with self._acquire() as fds:
                for fd in fds:
                    stack.callback(os.close, os.dup(fd))
            self.assertEqual(probe_operation_locks(self.mgr)[0]["operation"], "verify")
            self.assertEqual(self.mgr.probe_verify_slots(1)[0]["run_id"], "new")
        self.assertEqual(probe_operation_locks(self.mgr), [])
        self.assertEqual(self.mgr.probe_verify_slots(1), [])

    def test_corrupt_metadata_and_flock_failure(self):
        path = self.mgr.lock_dir / f"group-{repo_identity_lock_key(GROUP)}.lock"
        with path.open("w") as blocker:
            blocker.write("bad")
            blocker.flush()
            fcntl.flock(blocker, fcntl.LOCK_EX)
            self.assertEqual(probe_operation_locks(self.mgr)[0]["run_id"], "unknown")
            waits = []
            with self._acquire(on_wait=lambda *args: waits.append(args),
                               sleep_fn=lambda _: fcntl.flock(blocker, fcntl.LOCK_UN)):
                self.assertEqual(waits, [("WAITING_GROUP_LOCK", ["unknown"])])
        self.assertTrue(path.is_file())
        with patch("fcntl.flock", side_effect=OSError(errno.EIO, "io")), self.assertRaises(OSError), self._acquire():
            self.fail()
