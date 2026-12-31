"""Focused regression tests for per-repo MERGING serial lock and legacy config/state compatibility."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import multiprocessing
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.models import QueueConfig, RunState
from factory.phase_locks import MergeLockAcquisition, PhaseLockManager
from factory.repo_registry import load_repo_config
from factory.states import State
from factory.store import RunStore


def _hold_merge_lock_worker(
    queue_dir: str,
    repo_identity: str,
    run_id: str,
    ready_evt: multiprocessing.Event,
    release_evt: multiprocessing.Event,
) -> None:
    mgr = PhaseLockManager(queue_dir)
    with mgr.acquire_merge_lock(
        repo_identity,
        run_id=run_id,
        repo_name="demo",
        base_branch="main",
    ):
        ready_evt.set()
        release_evt.wait(timeout=10.0)


class TestMergeLockAndSlimSurface(unittest.TestCase):
    def test_removed_concurrency_modules_absent_and_phase_locks_slim(self) -> None:
        for mod in (
            "factory.operation_locks",
            "factory.command_guard",
            "factory.engine_concurrency",
            "factory.concurrency_models",
        ):
            self.assertIsNone(importlib.util.find_spec(mod), f"{mod} should be removed")

        phase_locks_path = Path(__file__).resolve().parents[1] / "factory" / "phase_locks.py"
        line_count = len(phase_locks_path.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(line_count, 120, f"phase_locks.py has {line_count} lines (limit 120)")

        for removed_attr in ("acquire_verify_slot", "probe_verify_slots", "wait_for_active_merge"):
            self.assertFalse(hasattr(PhaseLockManager, removed_attr), f"PhaseLockManager.{removed_attr} should be removed")

    def test_merge_lock_serializes_same_repo_and_allows_other_repos(self) -> None:
        ctx = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as tmp:
            qdir = Path(tmp) / "queue"
            mgr = PhaseLockManager(qdir)
            ready = ctx.Event()
            release = ctx.Event()
            proc = ctx.Process(
                target=_hold_merge_lock_worker,
                args=(str(qdir), "repo-a", "run-holder", ready, release),
            )
            proc.start()
            try:
                self.assertTrue(ready.wait(timeout=5.0))
                probed = mgr.probe_merge_lock("repo-a")
                self.assertIsNotNone(probed)
                assert probed is not None
                self.assertEqual(probed["run_id"], "run-holder")
                self.assertEqual(probed["base_branch"], "main")
                self.assertEqual(len(mgr.probe_all_merge_locks()), 1)

                # Different repo identity can acquire immediately without waiting.
                with mgr.acquire_merge_lock("repo-b", run_id="run-b", repo_name="other", base_branch="main") as acq_b:
                    self.assertIsInstance(acq_b, MergeLockAcquisition)
                    self.assertEqual(acq_b.repo_identity, "repo-b")
                    self.assertEqual(acq_b.holders_seen, [])
                    self.assertEqual(acq_b.waited_sec, 0.0)

                # Same repo identity waits until holder releases.
                wait_holders: list[list[str]] = []

                def _on_wait_start(holders: list[str]) -> None:
                    wait_holders.append(list(holders))
                    release.set()

                with mgr.acquire_merge_lock(
                    "repo-a",
                    run_id="run-waiter",
                    repo_name="demo",
                    base_branch="origin/main",
                    on_wait_start=_on_wait_start,
                    poll_interval_sec=0.05,
                ) as acq_a:
                    self.assertEqual(acq_a.repo_identity, "repo-a")
                    self.assertEqual(wait_holders, [["run-holder"]])
                    self.assertEqual(acq_a.holders_seen, ["run-holder"])
                    self.assertGreaterEqual(acq_a.waited_sec, 0.0)
                    current = mgr.probe_merge_lock("repo-a")
                    self.assertIsNotNone(current)
                    assert current is not None
                    self.assertEqual(current["run_id"], "run-waiter")

                self.assertIsNone(mgr.probe_merge_lock("repo-a"))
                self.assertEqual(mgr.probe_all_merge_locks(), [])
            finally:
                release.set()
                proc.join(timeout=5.0)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=2.0)

    def test_merge_lock_rejects_empty_repo_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PhaseLockManager(Path(tmp) / "queue")
            with (
                self.assertRaises(ValueError),
                mgr.acquire_merge_lock("   ", run_id="r1", repo_name="demo", base_branch="main"),
            ):
                pass

    def test_release_does_not_clear_metadata_while_lock_still_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PhaseLockManager(Path(tmp) / "queue")
            observed: list[dict[str, object] | None] = []
            orig_flock = fcntl.flock

            def _inspect_on_unlock(fd: int, operation: int) -> None:
                if operation == fcntl.LOCK_UN:
                    observed.append(mgr.probe_merge_lock("repo-a"))
                orig_flock(fd, operation)

            with (
                patch("factory.phase_locks.fcntl.flock", side_effect=_inspect_on_unlock),
                mgr.acquire_merge_lock("repo-a", run_id="run-holder", repo_name="demo", base_branch="main"),
            ):
                pass

            self.assertEqual(len(observed), 1)
            self.assertIsNotNone(observed[0])
            assert observed[0] is not None
            self.assertEqual(observed[0].get("run_id"), "run-holder")


class TestLegacyConfigAndStateCompatibility(unittest.TestCase):
    def test_legacy_repos_json_fields_are_tolerated_without_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "demo"
            repo_dir.mkdir()
            user_cfg = tmp_path / "repos.json"
            user_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {
                            "queue": {
                                "max_concurrent_runs": 4,
                                "max_concurrent_runs_per_repo": 2,
                                "max_concurrent_verifications": 3,
                                "pre_verify_merge_wait_sec": 90,
                                "group_policies": {"heavy-web": "operation"},
                                "weight": 1,
                                "auto_pull_on_merge": True,
                            }
                        },
                        "repos": {
                            "demo": {
                                "root": str(repo_dir),
                                "queue": {
                                    "max_concurrent_runs_per_repo": 1,
                                    "weight": 2,
                                    "concurrency_group": "heavy-web",
                                    "max_concurrent_verifications": 1,
                                    "pre_verify_merge_wait_sec": 30,
                                    "group_policies": {"legacy": "run"},
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_repo_config("demo", user_config_path=user_cfg)
            self.assertEqual(cfg.queue.max_concurrent_runs, 4)
            self.assertEqual(cfg.queue.max_concurrent_runs_per_repo, 1)
            self.assertEqual(cfg.queue.weight, 2)
            self.assertEqual(cfg.queue.concurrency_group, "heavy-web")
            self.assertFalse(hasattr(cfg.queue, "max_concurrent_verifications"))
            self.assertFalse(hasattr(cfg.queue, "pre_verify_merge_wait_sec"))
            self.assertFalse(hasattr(cfg.queue, "group_policies"))

    def test_legacy_state_json_with_phase_wait_and_concurrency_metrics_loads_cleanly(self) -> None:
        legacy_payload = {
            "run_id": "legacy-run-1",
            "repo_name": "demo",
            "state": "IMPLEMENTING",
            "phase_wait": {
                "kind": "WAITING_VERIFY_SLOT",
                "started_at": "2026-01-01T00:00:00Z",
                "holders": ["run-0"],
                "resource_key": "verify_slot",
                "reason": "waiting_for_verify_slot",
                "group": "heavy-web",
                "operation": "verify",
            },
            "concurrency_metrics": {
                "queued_wait_sec": 12.5,
                "pre_verify_merge_wait_sec": 3.0,
                "verify_slot_wait_sec": 4.2,
                "merge_lock_wait_sec": 1.1,
                "auto_rebase_count": 2,
                "counted_event_keys": ["queued_wait:2026-01-01T00:00:00Z"],
            },
        }
        state = RunState.from_dict(legacy_payload)
        self.assertEqual(state.run_id, "legacy-run-1")
        self.assertEqual(state.state, State.IMPLEMENTING)
        self.assertFalse(hasattr(state, "phase_wait"))
        self.assertFalse(hasattr(state, "concurrency_metrics"))

        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(Path(tmp) / "run-1")
            store.ensure_layout()
            store.state_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
            loaded = store.load_state()
            self.assertEqual(loaded.run_id, "legacy-run-1")
            store.save_state(loaded)
            reserialized = json.loads(store.state_path.read_text(encoding="utf-8"))
            self.assertNotIn("phase_wait", reserialized)
            self.assertNotIn("concurrency_metrics", reserialized)

    def test_queue_config_from_dict_ignores_legacy_fields(self) -> None:
        qcfg = QueueConfig.from_dict(
            {
                "max_concurrent_runs": 5,
                "max_concurrent_runs_per_repo": 2,
                "max_concurrent_verifications": 2,
                "pre_verify_merge_wait_sec": 60,
                "group_policies": {"heavy-web": "operation"},
                "weight": 2,
                "concurrency_group": "gpu",
                "auto_pull_on_merge": False,
            }
        )
        self.assertEqual(qcfg.max_concurrent_runs, 5)
        self.assertEqual(qcfg.max_concurrent_runs_per_repo, 2)
        self.assertEqual(qcfg.weight, 2)
        self.assertEqual(qcfg.concurrency_group, "gpu")
        self.assertFalse(qcfg.auto_pull_on_merge)


if __name__ == "__main__":
    unittest.main()
