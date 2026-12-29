"""Unit and real multi-process tests for L1 cross-process phase locks."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

_WORKER_SCRIPT = r"""
import json
import os
import signal
import sys
import time
from pathlib import Path

from factory.phase_locks import PhaseLockManager


def _sigterm_handler(_signum, _frame):
    raise SystemExit(143)


signal.signal(signal.SIGTERM, _sigterm_handler)

cfg = json.loads(sys.argv[1])
mgr = PhaseLockManager(Path(cfg["queue_dir"]))
ready_file = Path(cfg["ready_file"])
wait_file = Path(cfg["wait_file"]) if cfg.get("wait_file") else None
release_file = Path(cfg["release_file"]) if cfg.get("release_file") else None
result_file = Path(cfg["result_file"]) if cfg.get("result_file") else None


def _write_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


def _on_wait_start(holders: list[str]) -> None:
    if wait_file is not None:
        _write_json(wait_file, {"waiting": True, "holders": holders, "pid": os.getpid()})


kind = cfg["kind"]
if kind == "verify":
    with mgr.acquire_verify_slot(
        cfg["max_slots"],
        run_id=cfg["run_id"],
        repo_name=cfg["repo_name"],
        repo_identity=cfg["repo_identity"],
        on_wait_start=_on_wait_start,
        poll_interval_sec=0.05,
    ) as acq:
        payload = {
            "pid": os.getpid(),
            "slot": acq.slot,
            "waited_sec": acq.waited_sec,
            "holders_seen": acq.holders_seen,
        }
        _write_json(ready_file, payload)
        if release_file is not None:
            while not release_file.exists():
                time.sleep(0.02)
        if result_file is not None:
            _write_json(result_file, payload)
elif kind == "merge":
    with mgr.acquire_merge_lock(
        cfg["repo_identity"],
        run_id=cfg["run_id"],
        repo_name=cfg["repo_name"],
        base_branch=cfg.get("base_branch", "main"),
        on_wait_start=_on_wait_start,
        poll_interval_sec=0.05,
    ) as acq:
        payload = {
            "pid": os.getpid(),
            "repo_identity": acq.repo_identity,
            "waited_sec": acq.waited_sec,
            "holders_seen": acq.holders_seen,
        }
        _write_json(ready_file, payload)
        if release_file is not None:
            while not release_file.exists():
                time.sleep(0.02)
        if result_file is not None:
            _write_json(result_file, payload)
"""


def _wait_for_file(path: Path, *, timeout_sec: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for marker file {path}")


class TestPhaseLocks(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.queue_dir = Path(self._tmp.name) / "queue"
        self.procs: list[subprocess.Popen[str]] = []

    def tearDown(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()
        self._tmp.cleanup()

    def _spawn_worker(self, cfg: dict[str, Any]) -> subprocess.Popen[str]:
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{REPO_ROOT}:{existing_pp}" if existing_pp else str(REPO_ROOT)
        proc = subprocess.Popen(
            [sys.executable, "-W", "error", "-c", _WORKER_SCRIPT, json.dumps(cfg)],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            close_fds=True,
        )
        self.procs.append(proc)
        return proc

    def test_pre_verify_merge_wait_controlled_clock_branches(self) -> None:
        from factory.phase_locks import PhaseLockManager

        mgr = PhaseLockManager(self.queue_dir)
        repo_id = "/tmp/fake-repo/.git"

        # 1. Disabled (max_wait_sec=0)
        res_disabled = mgr.wait_for_active_merge(
            repo_id,
            "main",
            max_wait_sec=0,
            self_run_id="run-b",
        )
        self.assertFalse(res_disabled.waited)
        self.assertEqual(res_disabled.waited_sec, 0.0)
        self.assertEqual(res_disabled.reason, "disabled")
        self.assertIsNone(res_disabled.target_holder)

        # 2. No active merge
        res_none = mgr.wait_for_active_merge(
            repo_id,
            "main",
            max_wait_sec=60,
            self_run_id="run-b",
        )
        self.assertFalse(res_none.waited)
        self.assertEqual(res_none.waited_sec, 0.0)
        self.assertEqual(res_none.reason, "no_active_merge")
        self.assertIsNone(res_none.target_holder)

        # 3. Different base_branch -> no_active_merge
        with mgr.acquire_merge_lock(
            repo_id,
            run_id="run-a",
            repo_name="repo-a",
            base_branch="release",
        ):
            res_diff_branch = mgr.wait_for_active_merge(
                repo_id,
                "main",
                max_wait_sec=60,
                self_run_id="run-b",
            )
            self.assertFalse(res_diff_branch.waited)
            self.assertEqual(res_diff_branch.reason, "no_active_merge")
            self.assertIsNone(res_diff_branch.target_holder)

            # Self holding merge lock -> no_active_merge
            res_self = mgr.wait_for_active_merge(
                repo_id,
                "release",
                max_wait_sec=60,
                self_run_id="run-a",
            )
            self.assertFalse(res_self.waited)
            self.assertEqual(res_self.reason, "no_active_merge")

        # 4. Holder released (with origin/ normalization) + zero locks held during wait
        now_box = [100.0]
        holder_ctx = mgr.acquire_merge_lock(
            repo_id,
            run_id="run-a",
            repo_name="repo-a",
            base_branch="main",
        )
        holder_ctx.__enter__()
        wait_started_holders: list[list[str]] = []

        def fake_clock() -> float:
            return now_box[0]

        def sleep_and_release(dt: float) -> None:
            # Verify waiter holds zero verify slots while waiting.
            self.assertEqual(mgr.probe_verify_slots(2), [])
            now_box[0] += dt
            if now_box[0] >= 110.0:
                holder_ctx.__exit__(None, None, None)

        res_released = mgr.wait_for_active_merge(
            repo_id,
            "origin/main",
            max_wait_sec=60,
            self_run_id="run-b",
            on_wait_start=lambda holders: wait_started_holders.append(list(holders)),
            clock_fn=fake_clock,
            sleep_fn=sleep_and_release,
            poll_interval_sec=5.0,
        )
        self.assertTrue(res_released.waited)
        self.assertEqual(res_released.reason, "holder_released")
        self.assertAlmostEqual(res_released.waited_sec, 10.0)
        self.assertEqual(res_released.target_holder, "run-a")
        self.assertEqual(wait_started_holders, [["run-a"]])
        self.assertIsNone(mgr.probe_merge_lock(repo_id))

        # 5. Holder swapped to another run -> exits immediately with holder_changed (never renews timer)
        now_box[0] = 200.0
        holder_a = mgr.acquire_merge_lock(
            repo_id,
            run_id="run-a",
            repo_name="repo-a",
            base_branch="main",
        )
        holder_c = mgr.acquire_merge_lock(
            repo_id,
            run_id="run-c",
            repo_name="repo-a",
            base_branch="main",
        )
        holder_a.__enter__()
        swapped = [False]

        def sleep_and_swap(dt: float) -> None:
            now_box[0] += dt
            if not swapped[0] and now_box[0] >= 210.0:
                swapped[0] = True
                holder_a.__exit__(None, None, None)
                holder_c.__enter__()

        try:
            res_swapped = mgr.wait_for_active_merge(
                repo_id,
                "main",
                max_wait_sec=60,
                self_run_id="run-b",
                clock_fn=fake_clock,
                sleep_fn=sleep_and_swap,
                poll_interval_sec=5.0,
            )
            self.assertTrue(res_swapped.waited)
            self.assertEqual(res_swapped.reason, "holder_changed")
            self.assertAlmostEqual(res_swapped.waited_sec, 10.0)
            self.assertEqual(res_swapped.target_holder, "run-a")
        finally:
            if swapped[0]:
                holder_c.__exit__(None, None, None)
            else:
                holder_a.__exit__(None, None, None)

        # 6. Timeout at exact deadline (60.0s)
        now_box[0] = 300.0
        with mgr.acquire_merge_lock(
            repo_id,
            run_id="run-a",
            repo_name="repo-a",
            base_branch="main",
        ):
            def sleep_advance(dt: float) -> None:
                self.assertEqual(mgr.probe_verify_slots(2), [])
                now_box[0] += dt

            res_timeout = mgr.wait_for_active_merge(
                repo_id,
                "main",
                max_wait_sec=60,
                self_run_id="run-b",
                clock_fn=fake_clock,
                sleep_fn=sleep_advance,
                poll_interval_sec=15.0,
            )
            self.assertTrue(res_timeout.waited)
            self.assertEqual(res_timeout.reason, "timeout")
            self.assertAlmostEqual(res_timeout.waited_sec, 60.0)
            self.assertEqual(res_timeout.target_holder, "run-a")

    def test_verify_slots_limit_multiprocess_and_sigkill_recovery(self) -> None:
        from factory.phase_locks import PhaseLockManager

        mgr = PhaseLockManager(self.queue_dir)
        marker_dir = Path(self._tmp.name) / "markers-verify"
        marker_dir.mkdir(parents=True, exist_ok=True)

        p1 = self._spawn_worker(
            {
                "kind": "verify",
                "queue_dir": str(self.queue_dir),
                "max_slots": 2,
                "run_id": "run-v1",
                "repo_name": "repo-a",
                "repo_identity": "/tmp/repo-a/.git",
                "ready_file": str(marker_dir / "v1.ready"),
                "release_file": str(marker_dir / "v1.release"),
            }
        )
        p2 = self._spawn_worker(
            {
                "kind": "verify",
                "queue_dir": str(self.queue_dir),
                "max_slots": 2,
                "run_id": "run-v2",
                "repo_name": "repo-b",
                "repo_identity": "/tmp/repo-b/.git",
                "ready_file": str(marker_dir / "v2.ready"),
                "release_file": str(marker_dir / "v2.release"),
            }
        )

        r1 = _wait_for_file(marker_dir / "v1.ready")
        r2 = _wait_for_file(marker_dir / "v2.ready")
        self.assertEqual({r1["slot"], r2["slot"]}, {0, 1})

        active = mgr.probe_verify_slots(2)
        self.assertEqual({item["run_id"] for item in active}, {"run-v1", "run-v2"})

        # verify-select.lock must NOT be held across yield.
        select_lock = self.queue_dir / "phase-locks" / "verify-select.lock"
        fd = os.open(select_lock, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

        # Spawn 3rd process; it must wait because both slots are occupied.
        p3 = self._spawn_worker(
            {
                "kind": "verify",
                "queue_dir": str(self.queue_dir),
                "max_slots": 2,
                "run_id": "run-v3",
                "repo_name": "repo-c",
                "repo_identity": "/tmp/repo-c/.git",
                "ready_file": str(marker_dir / "v3.ready"),
                "wait_file": str(marker_dir / "v3.wait"),
                "release_file": str(marker_dir / "v3.release"),
            }
        )
        w3 = _wait_for_file(marker_dir / "v3.wait")
        self.assertTrue(w3["waiting"])
        self.assertEqual(set(w3["holders"]), {"run-v1", "run-v2"})
        self.assertFalse((marker_dir / "v3.ready").exists())

        # SIGKILL p1 so stale metadata remains in its lock file.
        slot1_path = self.queue_dir / "phase-locks" / f"verify-slot-{r1['slot']}.lock"
        self.assertIn("run-v1", slot1_path.read_text(encoding="utf-8"))
        os.kill(p1.pid, signal.SIGKILL)
        p1.wait(timeout=5)

        # p3 must recover immediately and claim p1's freed slot.
        r3 = _wait_for_file(marker_dir / "v3.ready")
        self.assertEqual(r3["slot"], r1["slot"])
        self.assertGreater(r3["waited_sec"], 0.0)
        self.assertIn("run-v1", r3["holders_seen"])

        active_after = mgr.probe_verify_slots(2)
        self.assertEqual({item["run_id"] for item in active_after}, {"run-v2", "run-v3"})

        # Cleanly release p2 and p3; probe must be empty.
        (marker_dir / "v2.release").write_text("go", encoding="utf-8")
        (marker_dir / "v3.release").write_text("go", encoding="utf-8")
        self.assertEqual(p2.wait(timeout=5), 0)
        self.assertEqual(p3.wait(timeout=5), 0)
        self.assertEqual(mgr.probe_verify_slots(2), [])

        # Simulate stale metadata on disk with no flock held -> probe must still return [].
        slot1_path.write_text(json.dumps({"run_id": "stale-dead", "pid": 999999}), encoding="utf-8")
        self.assertEqual(mgr.probe_verify_slots(2), [])

    def test_merge_lock_per_repo_serial_cross_repo_parallel_and_sigterm_abort(self) -> None:
        from factory.phase_locks import PhaseLockManager

        mgr = PhaseLockManager(self.queue_dir)
        marker_dir = Path(self._tmp.name) / "markers-merge"
        marker_dir.mkdir(parents=True, exist_ok=True)
        repo_a = "/tmp/repo-a/.git"
        repo_b = "/tmp/repo-b/.git"

        # A1 and B1 acquire merge locks on different repos in parallel.
        pa1 = self._spawn_worker(
            {
                "kind": "merge",
                "queue_dir": str(self.queue_dir),
                "run_id": "run-a1",
                "repo_name": "repo-a",
                "repo_identity": repo_a,
                "base_branch": "main",
                "ready_file": str(marker_dir / "a1.ready"),
                "release_file": str(marker_dir / "a1.release"),
            }
        )
        pb1 = self._spawn_worker(
            {
                "kind": "merge",
                "queue_dir": str(self.queue_dir),
                "run_id": "run-b1",
                "repo_name": "repo-b",
                "repo_identity": repo_b,
                "base_branch": "main",
                "ready_file": str(marker_dir / "b1.ready"),
                "release_file": str(marker_dir / "b1.release"),
            }
        )
        _wait_for_file(marker_dir / "a1.ready")
        _wait_for_file(marker_dir / "b1.ready")

        all_merges = mgr.probe_all_merge_locks()
        self.assertEqual({item["run_id"] for item in all_merges}, {"run-a1", "run-b1"})
        probe_a = mgr.probe_merge_lock(repo_a)
        self.assertIsNotNone(probe_a)
        assert probe_a is not None
        self.assertEqual(probe_a["run_id"], "run-a1")

        # A2 tries to merge repo_a -> must wait while A1 holds it.
        pa2 = self._spawn_worker(
            {
                "kind": "merge",
                "queue_dir": str(self.queue_dir),
                "run_id": "run-a2",
                "repo_name": "repo-a",
                "repo_identity": repo_a,
                "base_branch": "main",
                "ready_file": str(marker_dir / "a2.ready"),
                "wait_file": str(marker_dir / "a2.wait"),
                "release_file": str(marker_dir / "a2.release"),
            }
        )
        wa2 = _wait_for_file(marker_dir / "a2.wait")
        self.assertEqual(wa2["holders"], ["run-a1"])
        self.assertFalse((marker_dir / "a2.ready").exists())

        # Send SIGTERM to waiting A2 -> must abort cleanly without holding any lock.
        os.kill(pa2.pid, signal.SIGTERM)
        rc_a2 = pa2.wait(timeout=5)
        self.assertEqual(rc_a2, 143)
        self.assertFalse((marker_dir / "a2.ready").exists())

        # A3 waits on repo_a, then A1 releases -> A3 acquires serially.
        pa3 = self._spawn_worker(
            {
                "kind": "merge",
                "queue_dir": str(self.queue_dir),
                "run_id": "run-a3",
                "repo_name": "repo-a",
                "repo_identity": repo_a,
                "base_branch": "main",
                "ready_file": str(marker_dir / "a3.ready"),
                "wait_file": str(marker_dir / "a3.wait"),
                "release_file": str(marker_dir / "a3.release"),
            }
        )
        _wait_for_file(marker_dir / "a3.wait")
        (marker_dir / "a1.release").write_text("go", encoding="utf-8")
        self.assertEqual(pa1.wait(timeout=5), 0)

        ra3 = _wait_for_file(marker_dir / "a3.ready")
        self.assertEqual(ra3["holders_seen"], ["run-a1"])
        self.assertGreater(ra3["waited_sec"], 0.0)

        # Release B1 and A3 cleanly.
        (marker_dir / "b1.release").write_text("go", encoding="utf-8")
        (marker_dir / "a3.release").write_text("go", encoding="utf-8")
        self.assertEqual(pb1.wait(timeout=5), 0)
        self.assertEqual(pa3.wait(timeout=5), 0)
        self.assertEqual(mgr.probe_all_merge_locks(), [])
        self.assertIsNone(mgr.probe_merge_lock(repo_a))

    def test_busy_selector_notifies_before_sleep(self) -> None:
        from factory.phase_locks import PhaseLockManager

        mgr = PhaseLockManager(self.queue_dir)
        mgr.lock_dir.mkdir(parents=True)
        waits = []
        with (mgr.lock_dir / "verify-select.lock").open("w") as selector:
            fcntl.flock(selector, fcntl.LOCK_EX)

            def release(dt: float) -> None:
                self.assertEqual(waits, [[]])
                self.assertEqual(dt, 0.25)
                fcntl.flock(selector, fcntl.LOCK_UN)

            with mgr.acquire_verify_slot(
                1, run_id="a", repo_name="a", repo_identity="/a",
                on_wait_start=waits.append, sleep_fn=release,
            ) as claim:
                self.assertEqual(claim.slot, 0)

    def test_validation_guards(self) -> None:
        from factory.phase_locks import PhaseLockManager

        mgr = PhaseLockManager(self.queue_dir)
        with self.assertRaises(ValueError):
            mgr.probe_verify_slots(0)
        with self.assertRaises(ValueError):
            mgr.probe_verify_slots(True)
        with (
            self.assertRaises(ValueError),
            mgr.acquire_merge_lock("   ", run_id="r1", repo_name="a", base_branch="main"),
        ):
            pass
        with self.assertRaises(ValueError):
            mgr.wait_for_active_merge("/tmp/a/.git", "main", max_wait_sec=-1, self_run_id="r1")
        with self.assertRaises(ValueError):
            mgr.wait_for_active_merge("/tmp/a/.git", "main", max_wait_sec=True, self_run_id="r1")

    def test_lowering_verify_quota_counts_and_probes_active_high_slots(self) -> None:
        from factory.phase_locks import PhaseLockManager

        mgr = PhaseLockManager(self.queue_dir)
        marker_dir = Path(self._tmp.name) / "markers-high-slot"
        marker_dir.mkdir(parents=True, exist_ok=True)

        # Spawn 3 workers under old quota=3 so verify-slot-2.lock is occupied.
        p0 = self._spawn_worker(
            {
                "kind": "verify",
                "queue_dir": str(self.queue_dir),
                "max_slots": 3,
                "run_id": "run-hi-0",
                "repo_name": "repo-a",
                "repo_identity": "/tmp/repo-a/.git",
                "ready_file": str(marker_dir / "p0.ready"),
                "release_file": str(marker_dir / "p0.release"),
            }
        )
        p1 = self._spawn_worker(
            {
                "kind": "verify",
                "queue_dir": str(self.queue_dir),
                "max_slots": 3,
                "run_id": "run-hi-1",
                "repo_name": "repo-b",
                "repo_identity": "/tmp/repo-b/.git",
                "ready_file": str(marker_dir / "p1.ready"),
                "release_file": str(marker_dir / "p1.release"),
            }
        )
        p2 = self._spawn_worker(
            {
                "kind": "verify",
                "queue_dir": str(self.queue_dir),
                "max_slots": 3,
                "run_id": "run-hi-2",
                "repo_name": "repo-c",
                "repo_identity": "/tmp/repo-c/.git",
                "ready_file": str(marker_dir / "p2.ready"),
                "release_file": str(marker_dir / "p2.release"),
            }
        )
        r0 = _wait_for_file(marker_dir / "p0.ready")
        r1 = _wait_for_file(marker_dir / "p1.ready")
        r2 = _wait_for_file(marker_dir / "p2.ready")
        self.assertEqual({r0["slot"], r1["slot"], r2["slot"]}, {0, 1, 2})

        # Release slots 0 and 1 so ONLY the high slot (slot 2) stays occupied.
        by_slot = {r0["slot"]: (p0, "p0.release"), r1["slot"]: (p1, "p1.release"), r2["slot"]: (p2, "p2.release")}
        high_proc, high_rel = by_slot[2]
        high_run_id = {0: "run-hi-0", 1: "run-hi-1", 2: "run-hi-2"}[
            [r0["slot"], r1["slot"], r2["slot"]].index(2)
        ]
        for s in (0, 1):
            proc, rel_name = by_slot[s]
            (marker_dir / rel_name).write_text("go", encoding="utf-8")
            self.assertEqual(proc.wait(timeout=5), 0)

        # Now quota is lowered to 1: probe_verify_slots(1) MUST still report the active high slot!
        active = mgr.probe_verify_slots(1)
        self.assertEqual([item["run_id"] for item in active], [high_run_id])
        self.assertEqual([item["slot"] for item in active], [2])

        # New worker with quota=1 must WAIT while the high slot is held, not oversubscribe slot 0!
        p_new = self._spawn_worker(
            {
                "kind": "verify",
                "queue_dir": str(self.queue_dir),
                "max_slots": 1,
                "run_id": "run-low-quota",
                "repo_name": "repo-d",
                "repo_identity": "/tmp/repo-d/.git",
                "ready_file": str(marker_dir / "pnew.ready"),
                "wait_file": str(marker_dir / "pnew.wait"),
                "release_file": str(marker_dir / "pnew.release"),
            }
        )
        w_new = _wait_for_file(marker_dir / "pnew.wait")
        self.assertTrue(w_new["waiting"])
        self.assertIn(high_run_id, w_new["holders"])
        self.assertFalse((marker_dir / "pnew.ready").exists())

        # Releasing the high slot lets p_new proceed into slot 0.
        (marker_dir / high_rel).write_text("go", encoding="utf-8")
        self.assertEqual(high_proc.wait(timeout=5), 0)
        r_new = _wait_for_file(marker_dir / "pnew.ready")
        self.assertEqual(r_new["slot"], 0)
        (marker_dir / "pnew.release").write_text("go", encoding="utf-8")
        self.assertEqual(p_new.wait(timeout=5), 0)


if __name__ == "__main__":
    unittest.main()
