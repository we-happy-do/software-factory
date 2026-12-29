"""Real worker, command, Git and queue contention in isolated repositories."""

from __future__ import annotations

import fcntl
import multiprocessing
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from factory import queue_relay, queue_relay_helpers
from factory.engine import FactoryEngine
from factory.models import QueueConfig, UIEvidenceConfig
from factory.operation_locks import probe_operation_locks
from factory.phase_locks import PhaseLockManager
from factory.queue_store import QueueStore
from factory.states import State
from factory.store import RunStore
from tests import ui_fixtures
from tests.test_phase_concurrency_e2e import (
    _create_git_env,
    _git,
    _GitBackedSCM,
    _make_repo_cfg,
    _make_standard_handler,
    _push_commit_to_origin_main,
    _seed_run,
    _StubRunner,
)
from tests.test_queue_relay_e2e import _invoke_cli

_TIMEOUT = 25
# This code runs inside the configured command, after admission and pre-verify sync.
_COMMAND = """
import fcntl, os, sys, time
from pathlib import Path

root, rid, op, web, fixture = sys.argv[1:]
root = Path(root)
prefix = root / (rid + "." + op)
if web == "True":
    guard = (root / "web.sentinel").open("a")
    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
attempt = len(list(root.glob(prefix.name + ".*.entered"))) + 1
name = prefix.name + "." + str(attempt)
if op == "ui_evidence":
    import runpy
    runpy.run_path(fixture)["main"]("ok")
marker = root / (name + ".tmp")
marker.write_text(str(os.getpid()))
marker.rename(root / (name + ".entered"))
deadline = time.monotonic() + 30
while (root / (name + ".hold")).exists():
    if time.monotonic() > deadline:
        raise TimeoutError(name)
    time.sleep(0.01)
if (root / (name + ".fail")).exists():
    sys.exit(1)
"""


def _until(predicate, description):
    deadline = time.monotonic() + _TIMEOUT
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timeout: {description}")
        time.sleep(0.01)


def _scheduler_probe(queue):
    with QueueStore(queue).lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _worker(root, path, cfg, stages=None):
    store = RunStore(path)
    state = store.load_state()
    rid = state.run_id
    queue = queue_relay_helpers.assert_foreground_admission_allowed(
        path, state, config_path=root / "repos.json",
    )
    scm = _GitBackedSCM(Path(cfg.root).parent / "origin.git", root)
    merge, ci = scm.merge_pr, scm.get_ci_status
    implementation = 0

    def rendezvous():
        if stages:
            barrier, events = stages
            events.put((rid, store.load_state().state.value), timeout=_TIMEOUT)
            barrier.wait(timeout=_TIMEOUT)

    def handle(spec, result, aid):
        nonlocal implementation
        stage = spec.labels["factory_stage"]
        if stage in {"planning", "implementing", "reviewing"}:
            rendezvous()
        if stage == "implementing":
            implementation += 1
            if implementation == 2:
                (root / f"{rid}.rework.entered").touch()
                _until(lambda: not (root / f"{rid}.rework.hold").exists(), "rework release")
        if stage == "verifying_visual":
            return ui_fixtures.visual_result(spec.prompt)
        response = _make_standard_handler(f"{rid}.txt", f"feature v{implementation}")(spec, result, aid)
        if stage == "verifying_audit" and cfg.ui_evidence:
            response["ui_scope"] = ui_fixtures.scope()
        return response

    def check_ci(*args):
        rendezvous()
        return ci(*args)

    def merge_pr(*args, **kwargs):
        with (Path(cfg.root).parent / "merge.sentinel").open("a") as sentinel:
            fcntl.flock(sentinel, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (root / f"{rid}.merge.entered").touch()
            _until(lambda: not (root / f"{rid}.merge.hold").exists(), "merge release")
            return merge(*args, **kwargs)

    scm.get_ci_status, scm.merge_pr = check_ci, merge_pr
    engine = FactoryEngine(store, cfg, _StubRunner(handle), scm, queue_dir=queue)
    final = engine.run_until_pause()
    if final.state != State.MERGED:
        raise AssertionError((rid, final.state, final.escalation))


def _relay(root, cfg, barrier, events):
    # Record this process as the worker lease. Run only after scheduler.lock exits.
    def spawn(run_dir, _cfg):
        return os.getpid(), run_dir / "worker.log"

    barrier.wait(timeout=_TIMEOUT)
    with mock.patch.object(queue_relay, "spawn_detached_worker", spawn):
        result = queue_relay.trigger_dispatch(config_path=root / "repos.json")
    events.put([d["run_id"] for d in result["dispatched"]], timeout=_TIMEOUT)
    # Both relays must finish dispatch before the first worker can take worker.lock.
    barrier.wait(timeout=_TIMEOUT)
    for launched in result["dispatched"]:
        _worker(root, Path(launched["run_dir"]), cfg)


class TestGroupConcurrency(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.queue = self.root / "queue"
        self.mgr = PhaseLockManager(self.queue)
        env = {"HOME": tmp.name, "XDG_CONFIG_HOME": tmp.name, "FACTORY_TEST_STUB_MODE": "1",
               "FACTORY_QUEUE_DIR": str(self.queue), "GIT_CONFIG_NOSYSTEM": "1"}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        self.ctx = multiprocessing.get_context("spawn")
        self.processes, self.barriers = [], []
        self.repos, self.stores, self.configs = {}, {}, {}
        self.config_path = self.root / "repos.json"
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for barrier in self.barriers:
            barrier.abort()
        for hold in self.root.glob("*.hold"):
            hold.unlink(missing_ok=True)
        for proc in self.processes:
            proc.join(3)
            if proc.is_alive():
                proc.kill()
                proc.join(5)

    def _spawn(self, target, *args):
        proc = self.ctx.Process(target=target, args=args)
        proc.start()
        self.processes.append(proc)
        return proc

    def _sync(self, count):
        barrier = self.ctx.Barrier(count)
        events = self.ctx.Queue(maxsize=10)
        self.barriers.append(barrier)
        self.addCleanup(events.close)
        return barrier, events

    def _seed(self, rid, *, web=True, setup=False, verify=True, ui=False, name=None, weight=1):
        name = name or rid
        (self.root / rid).mkdir()
        if name not in self.repos:
            _, repo, _ = _create_git_env(self.root / name)
            self.repos[name] = {"root": str(repo), "queue": {
                "weight": weight, "concurrency_group": "heavy-web" if web else None,
            }}
            RunStore.write_json_atomic(self.config_path, {"version": 1, "repos": self.repos})
        repo = Path(self.repos[name]["root"])
        store, intake, state = _seed_run(repo, rid)
        intake.target_repo.name = state.repo_name = name
        intake.ui_touched = ui
        if ui:
            intake.acceptance_criteria = ["panel"]
        store.save_intake(intake)
        store.save_state(state)
        queue = QueueConfig(pre_verify_merge_wait_sec=0, **self.repos[name]["queue"])
        cfg = _make_repo_cfg(repo, repo.parent / "csr-home", queue_cfg=queue)
        cfg.name = name

        def command(operation):
            return [sys.executable, "-c", _COMMAND, str(self.root), rid, operation, str(web), ui_fixtures.__file__]

        cfg.commands["verify"] = command("verify") if verify else None
        if ui:
            cfg.ui_evidence = UIEvidenceConfig(protocol_version=1)
            cfg.commands["ui_evidence"] = command("ui_evidence")
        if setup:
            cfg.workspace_setup = [command("workspace_setup")]
        self.configs[rid], self.stores[rid] = cfg, store
        return store

    def _start(self, rid, *, stages=None, **opts):
        store = self._seed(rid, **opts)
        return self._spawn(_worker, self.root, store.run_dir, self.configs[rid], stages)

    def _joined(self, *procs):
        for proc in procs:
            proc.join(_TIMEOUT)
            self.assertEqual(proc.exitcode, 0, {k: s.load_state().state for k, s in self.stores.items()})

    def _hold(self, *names):
        for name in names:
            (self.root / f"{name}.hold").touch()

    def _release(self, *names):
        for name in names:
            (self.root / f"{name}.hold").unlink()

    def _entered(self, name):
        marker = self.root / f"{name}.entered"
        _until(marker.exists, name)
        return marker

    def _waiting(self, rid, kind, holder=None):
        store = self.stores[rid]

        def ready():
            wait = store.load_state().phase_wait
            return wait and wait.kind == kind and (holder is None or holder in wait.holders)

        _until(ready, (rid, kind, holder))

    def _assert_free(self):
        self.assertEqual(probe_operation_locks(self.mgr), [])
        self.assertEqual(self.mgr.probe_verify_slots(2), [])
        self.assertEqual(self.mgr.probe_all_merge_locks(), [])
        self.assertEqual(queue_relay.get_queue_status(config_path=self.config_path)["used_weight"], 0)
        self.assertTrue(all(e.dispatched_pid is None for e in QueueStore(self.queue).load_registry().values()))

    def test_group_progress_multiprocess(self):
        stages = self._sync(2)
        workers = [self._start(rid, stages=stages, setup=True, ui=True) for rid in ("CodeLens", "TraceBoard")]
        self._joined(*workers)
        events = [stages[1].get(timeout=_TIMEOUT) for _ in range(8)]
        self.assertCountEqual(events, [
            (rid, state) for rid in ("CodeLens", "TraceBoard")
            for state in ("PLANNING", "IMPLEMENTING", "REVIEWING", "CI_WAITING")
        ])
        self._assert_free()

    def test_setup_blocks_verify_then_verify_blocks_capture_then_capture_blocks_setup(self):
        self._hold("install.workspace_setup.1", "check.verify.1", "capture.ui_evidence.1")
        install = self._start("install", setup=True, verify=False)
        self._entered("install.workspace_setup.1")
        installing = self.stores["install"].load_state()
        self.assertEqual(installing.state, State.DESIGN_FROZEN)
        self.assertTrue(installing.created_worktree_by_factory)
        self.assertEqual(installing.branch, "factory/install")
        check = self._start("check")
        self._waiting("check", "WAITING_GROUP_LOCK", "install")
        self._joined(self._spawn(_scheduler_probe, self.queue))
        self._hold("one.verify.1", "two.verify.1")
        non_web = [self._start(name, web=False) for name in ("one", "two")]
        for rid in ("one", "two"):
            self._entered(f"{rid}.verify.1")
        self.assertCountEqual([a["run_id"] for a in self.mgr.probe_verify_slots(2)], ["one", "two"])
        self._release("one.verify.1", "two.verify.1")
        self._joined(*non_web)
        self.assertEqual([a["run_id"] for a in probe_operation_locks(self.mgr)], ["install"])
        sha = _push_commit_to_origin_main(self.root / "check/origin.git", self.root, "peer", "ready", "feat: peer")
        self._release("install.workspace_setup.1")
        self._entered("check.verify.1")
        wt = Path(self.stores["check"].load_state().worktree_path)
        self.assertEqual(_git(wt, "merge-base", sha, "HEAD"), sha)
        capture = self._start("capture", verify=False, ui=True)
        self._waiting("capture", "WAITING_GROUP_LOCK", "check")
        self._release("check.verify.1")
        self._entered("capture.ui_evidence.1")
        last = self._start("last", setup=True, verify=False)
        self._waiting("last", "WAITING_GROUP_LOCK", "capture")
        self._release("capture.ui_evidence.1")
        self._joined(install, check, capture, last)
        self._assert_free()

    def test_full_slots_allow_same_group_capture_and_retry_reacquires(self):
        self._hold("one.verify.1", "two.verify.1", "check.verify.1", "check.rework", "check.verify.2")
        non_web = [self._start(name, web=False) for name in ("one", "two")]
        for rid in ("one", "two"):
            self._entered(f"{rid}.verify.1")
        (self.root / "check.verify.1.fail").touch()
        check = self._start("check")
        self._waiting("check", "WAITING_VERIFY_SLOT")
        self._joined(self._start("capture", verify=False, ui=True))
        self._entered("capture.ui_evidence.1")
        self._release("one.verify.1", "two.verify.1")
        for attempt in (1, 2):
            key = f"check.verify.{attempt}"
            self._entered(key)
            self.assertEqual([a["run_id"] for a in probe_operation_locks(self.mgr)], ["check"])
            self.assertIn("check", [a["run_id"] for a in self.mgr.probe_verify_slots(2)])
            self._release(key)
            if attempt == 1:
                self._entered("check.rework")
                self.assertEqual(self.stores["check"].load_state().state, State.IMPLEMENTING)
                self.assertEqual(probe_operation_locks(self.mgr), [])
                self.assertNotIn("check", [a["run_id"] for a in self.mgr.probe_verify_slots(2)])
                self._release("check.rework")
        self._joined(check, *non_web)
        self.assertEqual(self.stores["check"].load_state().budgets.dev_fix_rounds, 1)
        self._assert_free()

    def test_same_repo_serial_merge_then_reverify_takes_group_and_slot(self):
        self._hold("first.merge", "next.verify.2")
        first = self._start("first")
        self._entered("first.merge")
        second = self._start("next", name="first")
        self._waiting("next", "WAITING_MERGE_LOCK", "first")
        self.assertEqual([a["run_id"] for a in self.mgr.probe_all_merge_locks()], ["first"])
        self._release("first.merge")
        self._entered("next.verify.2")
        self.assertEqual(self.mgr.probe_all_merge_locks(), [])
        self.assertEqual([a["run_id"] for a in probe_operation_locks(self.mgr)], ["next"])
        self.assertEqual([a["run_id"] for a in self.mgr.probe_verify_slots(2)], ["next"])
        self._release("next.verify.2")
        self._joined(first, second)
        self.assertEqual(self.stores["next"].load_state().budgets.rebase_rounds, 1)
        self._assert_free()

    def _abort_setup_waiter(self, waiter, wt, branch, *, factory_owned):
        config = ["--config", str(self.config_path)]
        store = self.stores["waiter"]
        self._waiting("waiter", "WAITING_GROUP_LOCK", "owner")
        waiting = store.load_state()
        self.assertEqual(waiting.state, State.DESIGN_FROZEN)
        self.assertEqual(_git(wt, "branch", "--show-current"), branch)
        with self.subTest("ownership"):
            self.assertEqual(
                (waiting.worktree_path, waiting.branch, waiting.created_worktree_by_factory),
                (str(wt.resolve()), branch, factory_owned),
            )
        with self.subTest("duplicate claim"):
            rc, result = _invoke_cli([
                "init", "--repo", "waiter", "--title", "duplicate", "--use-existing-worktree", str(wt), *config,
            ], {})
            self.assertNotEqual(rc, 0, result)
            self.assertEqual(result["error_code"], "WORKTREE_CONFLICT")
        rc, result = _invoke_cli(["abort", "--run", str(store.run_dir), *config], {})
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["terminated_pid"], waiter.pid)
        waiter.join(_TIMEOUT)
        self.assertFalse(waiter.is_alive())
        aborted = store.load_state()
        self.assertEqual((aborted.state, aborted.phase_wait), (State.ABORTED, None))

    def test_abort_setup_wait_preserves_external_worktree(self):
        self._hold("owner.verify.1")
        owner = self._start("owner")
        self._entered("owner.verify.1")
        store = self._seed("waiter", setup=True)
        cfg = self.configs["waiter"]
        wt = self.root / "external"
        _git(Path(cfg.root), "worktree", "add", "-b", "feature/external", str(wt), "main")
        state = store.load_state()
        state.worktree_path = str(wt)
        store.save_state(state)
        waiter = self._spawn(_worker, self.root, store.run_dir, cfg)
        self._abort_setup_waiter(waiter, wt, "feature/external", factory_owned=False)
        self.assertEqual(_git(wt, "branch", "--show-current"), "feature/external")
        self._release("owner.verify.1")
        self._joined(owner)
        self._assert_free()

    def test_wait_abort_crash_resume(self):
        self._hold("owner.verify.1")
        owner = self._start("owner")
        marker = self._entered("owner.verify.1")
        waiter = self._start("waiter", setup=True)
        wt = Path(self.configs["waiter"].root) / ".worktrees" / "factory-waiter"
        self._abort_setup_waiter(waiter, wt, "factory/waiter", factory_owned=True)
        self.assertFalse(wt.exists())
        config = ["--config", str(self.config_path)]
        owner.kill()
        owner.join(_TIMEOUT)
        self.assertFalse(owner.is_alive())
        _until(lambda: not probe_operation_locks(self.mgr), "guard cleanup")
        self.assertEqual(self.mgr.probe_verify_slots(2), [])
        if sys.platform == "linux":
            self.assertFalse(Path("/proc", marker.read_text()).exists())
        rc, result = _invoke_cli(["watchdog", "--repo", "owner", *config], {})
        self.assertEqual(rc, 0, result)
        self.assertEqual([e["run_id"] for e in result["escalated"]], ["owner"])
        owner_dir = self.stores["owner"].run_dir
        full = self._seed("full", web=False, weight=6)
        queue_relay_helpers.assert_foreground_admission_allowed(
            full.run_dir, full.load_state(), config_path=self.config_path,
        )
        rc, result = _invoke_cli(["resume", "--run", str(owner_dir), "--detach", *config], {})
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["blocking_reason"], "CONCURRENCY_LIMIT")
        self.assertEqual(result["resume_target_state"], "VERIFYING")
        QueueStore(self.queue).clear_dispatched("full")
        barrier, events = self._sync(2)
        relays = [self._spawn(_relay, self.root, self.configs["owner"], barrier, events) for _ in range(2)]
        self._joined(*relays)
        self.assertCountEqual([events.get(timeout=_TIMEOUT) for _ in relays], [[], ["owner"]])
        self.assertEqual(self.stores["owner"].load_state().state, State.MERGED)
        self._assert_free()
