"""Unit and integration tests for L4 factory.watchdog (supervisor & deterministic watchdog)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from factory import models
from factory.cli_stubs import StubRunner
from factory.states import State
from factory.store import RunLockError, RunStore
from factory.watchdog import (
    SUPERVISOR_PID_FILE,
    WORKER_PID_FILE,
    escalate_dead_worker,
    format_exit_status,
    live_factory_pid_from_file,
    run_supervised_worker,
    run_watchdog,
    terminate_run_processes,
)

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _make_run(
    repo_root: Path,
    run_id: str,
    state: State,
    *,
    caller_agent_id: str | None = None,
    write_worker_pid: bool = False,
    write_supervisor_pid: bool = False,
) -> RunStore:
    run_dir = repo_root / ".factory" / "runs" / run_id
    store = RunStore(run_dir)
    store.ensure_layout()
    intake = models.IntakeSpec(
        run_id=run_id,
        created_at="2026-12-29T00:00:00Z",
        source=models.IntakeSource(type="conversation"),
        target_repo=models.TargetRepoRef(
            name=repo_root.name, root=str(repo_root), base_branch="main"
        ),
        title=f"Task {run_id}",
        summary="Test run summary",
        design=models.DesignRef(
            spec_path=str(run_dir / "design.md"),
            frozen=state not in {State.INTAKE, State.DESIGNING},
        ),
    )
    run_state = models.RunState(
        run_id=run_id,
        repo_name=repo_root.name,
        state=state,
        created_at="2026-12-29T00:00:00Z",
        updated_at="2026-12-29T00:00:00Z",
        base_branch="main",
        caller_agent_id=caller_agent_id,
    )
    store.save_intake(intake)
    store.save_state(run_state)
    if write_worker_pid:
        (run_dir / WORKER_PID_FILE).write_text("999999\n", encoding="utf-8")
    if write_supervisor_pid:
        (run_dir / SUPERVISOR_PID_FILE).write_text("999998\n", encoding="utf-8")
    return store


def _stop_proc(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)
    if proc.stdout is not None:
        proc.stdout.close()
    if proc.stderr is not None:
        proc.stderr.close()


def _spawn_lock_holder(lock_path: Path) -> subprocess.Popen[str]:
    script = (
        "import fcntl, os, sys, time;"
        "p = sys.argv[1];"
        "fd = os.open(p, os.O_CREAT | os.O_RDWR, 0o600);"
        "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB);"
        "os.ftruncate(fd, 0);"
        "os.write(fd, f'pid={os.getpid()}\\n'.encode('ascii'));"
        "os.fsync(fd);"
        "sys.stdout.write('LOCKED\\n'); sys.stdout.flush();"
        "time.sleep(30)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(lock_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    if line != "LOCKED":
        _stop_proc(proc)
        raise RuntimeError(f"Lock holder failed to start: {line!r}")
    return proc


class TestWatchdog(unittest.TestCase):
    def test_format_exit_status_formats_signals_and_codes(self) -> None:
        self.assertEqual(format_exit_status(-9), "SIGKILL (rc=-9)")
        self.assertEqual(format_exit_status(-15), "SIGTERM (rc=-15)")
        self.assertEqual(format_exit_status(1), "exit code 1")
        self.assertEqual(format_exit_status(0), "exit code 0")

    def test_supervisor_normal_exit_in_paused_or_terminal_state_does_not_escalate(self) -> None:
        for target_state in (State.MERGED, State.WAITING_HUMAN, State.ESCALATED):
            with (
                self.subTest(target_state=target_state.value),
                tempfile.TemporaryDirectory() as tmp,
            ):
                repo_dir = Path(tmp) / "demo-repo"
                repo_dir.mkdir()
                store = _make_run(
                    repo_dir,
                    f"run-{target_state.value.lower()}",
                    State.IMPLEMENTING,
                    caller_agent_id="agt-caller",
                )
                worker_script = (
                    "import json, pathlib, sys;"
                    "p = pathlib.Path(sys.argv[1]);"
                    "d = json.loads(p.read_text(encoding='utf-8'));"
                    "d['state'] = sys.argv[2];"
                    "p.write_text(json.dumps(d), encoding='utf-8')"
                )
                runner = StubRunner()
                with mock.patch("factory.reporting.send_desktop_notification") as mock_notify:
                    result = run_supervised_worker(
                        store.run_dir,
                        worker_cmd=[
                            sys.executable,
                            "-c",
                            worker_script,
                            str(store.state_path),
                            target_state.value,
                        ],
                        runner_factory=lambda _cfg, r=runner: r,
                    )

                self.assertFalse(result["escalated"])
                reloaded = store.load_state()
                self.assertEqual(reloaded.state, target_state)
                self.assertIsNone(reloaded.escalation)
                self.assertEqual(runner.sent_messages, [])
                mock_notify.assert_not_called()
                self.assertFalse((store.run_dir / SUPERVISOR_PID_FILE).exists())
                self.assertFalse((store.run_dir / WORKER_PID_FILE).exists())

    def test_supervisor_escalates_on_worker_sigkill_and_nonzero_exit(self) -> None:
        cases = [
            (
                "sigkill",
                State.IMPLEMENTING,
                "import os, signal; os.kill(os.getpid(), signal.SIGKILL)",
                "SIGKILL (rc=-9)",
            ),
            (
                "nonzero",
                State.VERIFYING,
                "import sys; sys.exit(2)",
                "exit code 2",
            ),
        ]
        for label, active_state, code_snippet, expected_exit_desc in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                repo_dir = Path(tmp) / "demo-repo"
                repo_dir.mkdir()
                store = _make_run(
                    repo_dir,
                    f"run-{label}",
                    active_state,
                    caller_agent_id=f"agt-{label}",
                )
                runner = StubRunner()
                with mock.patch("factory.reporting.send_desktop_notification") as mock_notify:
                    result = run_supervised_worker(
                        store.run_dir,
                        worker_cmd=[sys.executable, "-c", code_snippet],
                        runner_factory=lambda _cfg, r=runner: r,
                    )

                self.assertTrue(result["escalated"])
                reloaded = store.load_state()
                self.assertEqual(reloaded.state, State.ESCALATED)
                self.assertIsNotNone(reloaded.escalation)
                assert reloaded.escalation is not None
                self.assertEqual(reloaded.escalation.code, "WORKER_CRASHED")
                self.assertEqual(reloaded.escalation.paused_from_state, active_state)
                self.assertIn(expected_exit_desc, reloaded.escalation.reason)
                worker_log_str = str(store.logs_dir / "worker.log")
                self.assertTrue(
                    worker_log_str in reloaded.escalation.reason
                    or worker_log_str in reloaded.escalation.evidence_paths
                )
                self.assertTrue((store.run_dir / "escalation-report.md").is_file())
                mock_notify.assert_called_once()
                self.assertEqual(len(runner.sent_messages), 1)
                agent_id, msg, behavior = runner.sent_messages[0]
                self.assertEqual(agent_id, f"agt-{label}")
                self.assertIn("[factory-notify] ESCALATED", msg)
                self.assertEqual(behavior, "queue")
                self.assertFalse((store.run_dir / SUPERVISOR_PID_FILE).exists())
                self.assertFalse((store.run_dir / WORKER_PID_FILE).exists())

    def test_supervisor_sigterm_forwards_to_worker_without_false_escalation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "demo-repo"
            repo_dir.mkdir()
            store = _make_run(
                repo_dir,
                "run-sigterm",
                State.IMPLEMENTING,
                caller_agent_id="agt-sigterm",
            )
            sup_runner_script = (
                "import sys;"
                "from pathlib import Path;"
                "from factory.watchdog import run_supervised_worker;"
                "run_supervised_worker("
                "Path(sys.argv[1]),"
                "worker_cmd=[sys.executable, '-c', 'import time; time.sleep(30)'],"
                ")"
            )
            env = os.environ.copy()
            env["PYTHONPATH"] = str(WORKTREE_ROOT)
            env["FACTORY_TEST_STUB_MODE"] = "1"
            sup_proc = subprocess.Popen(
                [sys.executable, "-c", sup_runner_script, str(store.run_dir)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                worker_pid_file = store.run_dir / WORKER_PID_FILE
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not worker_pid_file.is_file():
                    time.sleep(0.05)
                self.assertTrue(worker_pid_file.is_file(), "worker.pid did not appear")
                worker_pid = int(worker_pid_file.read_text(encoding="utf-8").strip())

                sup_proc.send_signal(signal.SIGTERM)
                sup_proc.wait(timeout=5)

                # Confirm worker process has also exited.
                deadline = time.monotonic() + 3.0
                worker_alive = True
                while time.monotonic() < deadline:
                    try:
                        os.kill(worker_pid, 0)
                    except ProcessLookupError:
                        worker_alive = False
                        break
                    time.sleep(0.05)
                self.assertFalse(worker_alive, "worker child should exit on forwarded SIGTERM")
            finally:
                _stop_proc(sup_proc)

            reloaded = store.load_state()
            self.assertEqual(reloaded.state, State.IMPLEMENTING)
            self.assertIsNone(reloaded.escalation)
            self.assertFalse((store.run_dir / "escalation-report.md").exists())
            self.assertFalse((store.run_dir / SUPERVISOR_PID_FILE).exists())

    def test_watchdog_skips_fresh_design_frozen_paused_and_terminal_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "demo-repo"
            repo_dir.mkdir()
            for st in (
                State.INTAKE,
                State.DESIGNING,
                State.DESIGN_FROZEN,
                State.QUEUED,
                State.WAITING_HUMAN,
                State.ESCALATED,
                State.MERGED,
                State.ABORTED,
            ):
                _make_run(repo_dir, f"run-{st.value.lower()}", st)

            factory_called = False

            def _fail_factory(_cfg: models.RepoConfig) -> StubRunner:
                nonlocal factory_called
                factory_called = True
                return StubRunner()

            res = run_watchdog(repo=str(repo_dir), runner_factory=_fail_factory)
            self.assertTrue(res["ok"])
            self.assertEqual(res["escalated"], [])
            self.assertEqual(res["alive"], [])
            self.assertEqual(res["errors"], [])
            self.assertFalse(factory_called)

    def test_watchdog_detects_alive_lock_and_escalates_dead_runs_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "demo-repo"
            repo_dir.mkdir()
            store_alive = _make_run(repo_dir, "run-alive", State.IMPLEMENTING)
            store_dead = _make_run(
                repo_dir,
                "run-dead",
                State.IMPLEMENTING,
                caller_agent_id="agt-dead",
                write_worker_pid=True,
                write_supervisor_pid=True,
            )
            running = store_dead.load_state()
            running.active_agent = models.ActiveAgentRef("running-agent", State.IMPLEMENTING)
            store_dead.save_state(running)
            store_frozen_dead = _make_run(
                repo_dir,
                "run-frozen-dead",
                State.DESIGN_FROZEN,
                write_worker_pid=True,
            )

            locker = _spawn_lock_holder(store_alive.lock_path)
            runner = StubRunner()
            try:
                with mock.patch("factory.reporting.send_desktop_notification") as mock_notify:
                    first = run_watchdog(
                        repo=str(repo_dir),
                        runner_factory=lambda _cfg: runner,
                    )

                self.assertEqual(len(first["alive"]), 1)
                self.assertEqual(first["alive"][0]["run_id"], "run-alive")
                self.assertEqual(first["alive"][0]["pid"], locker.pid)
                self.assertEqual(store_alive.load_state().state, State.IMPLEMENTING)

                esc_ids = {item["run_id"] for item in first["escalated"]}
                self.assertEqual(esc_ids, {"run-dead", "run-frozen-dead"})

                dead_state = store_dead.load_state()
                self.assertEqual(dead_state.state, State.ESCALATED)
                assert dead_state.escalation is not None
                self.assertEqual(dead_state.escalation.code, "WORKER_DEAD")
                self.assertEqual(dead_state.active_agent, running.active_agent)
                self.assertTrue((store_dead.run_dir / "escalation-report.md").is_file())
                self.assertFalse((store_dead.run_dir / WORKER_PID_FILE).exists())
                self.assertFalse((store_dead.run_dir / SUPERVISOR_PID_FILE).exists())

                frozen_state = store_frozen_dead.load_state()
                self.assertEqual(frozen_state.state, State.ESCALATED)
                assert frozen_state.escalation is not None
                self.assertEqual(frozen_state.escalation.code, "WORKER_DEAD")

                self.assertEqual(mock_notify.call_count, 2)
                self.assertEqual(len(runner.sent_messages), 1)
                self.assertEqual(runner.sent_messages[0][0], "agt-dead")

                # Second watchdog pass must be strictly idempotent.
                with mock.patch("factory.reporting.send_desktop_notification") as mock_notify_2:
                    second = run_watchdog(
                        repo=str(repo_dir),
                        runner_factory=lambda _cfg: runner,
                    )
                self.assertEqual(second["escalated"], [])
                self.assertEqual(len(second["alive"]), 1)
                self.assertEqual(len(runner.sent_messages), 1)
                mock_notify_2.assert_not_called()
            finally:
                _stop_proc(locker)

    def test_watchdog_dry_run_reports_without_mutating_or_notifying(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "demo-repo"
            repo_dir.mkdir()
            store = _make_run(
                repo_dir,
                "run-dry",
                State.IMPLEMENTING,
                caller_agent_id="agt-dry",
                write_worker_pid=True,
            )
            factory_called = False

            def _fail_factory(_cfg: models.RepoConfig) -> StubRunner:
                nonlocal factory_called
                factory_called = True
                return StubRunner()

            with mock.patch("factory.reporting.send_desktop_notification") as mock_notify:
                res = run_watchdog(
                    repo=str(repo_dir),
                    dry_run=True,
                    runner_factory=_fail_factory,
                )

            self.assertTrue(res["dry_run"])
            self.assertEqual(len(res["escalated"]), 1)
            self.assertTrue(res["escalated"][0]["dry_run"])
            self.assertEqual(res["escalated"][0]["code"], "WORKER_DEAD")
            self.assertEqual(store.load_state().state, State.IMPLEMENTING)
            self.assertTrue((store.run_dir / WORKER_PID_FILE).is_file())
            self.assertFalse((store.run_dir / "escalation-report.md").exists())
            self.assertFalse(factory_called)
            mock_notify.assert_not_called()

    def test_watchdog_toctou_race_reloads_state_and_handles_concurrent_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "demo-repo"
            repo_dir.mkdir()

            # Case 1: state already transitioned to MERGED before escalate_dead_worker runs.
            store_merged = _make_run(
                repo_dir,
                "run-merged",
                State.MERGED,
                caller_agent_id="agt-merged",
            )
            runner = StubRunner()
            with mock.patch("factory.reporting.send_desktop_notification") as mock_notify:
                res_merged = escalate_dead_worker(
                    store_merged,
                    code="WORKER_DEAD",
                    reason="stale check",
                    runner_factory=lambda _cfg: runner,
                )
            self.assertIsNone(res_merged)
            self.assertEqual(store_merged.load_state().state, State.MERGED)
            self.assertEqual(runner.sent_messages, [])
            mock_notify.assert_not_called()

            # Case 2: concurrent lock acquired between probe and escalate_dead_worker.
            store_race = _make_run(repo_dir, "run-race", State.IMPLEMENTING)
            locker = _spawn_lock_holder(store_race.lock_path)
            try:
                res_locked = escalate_dead_worker(
                    store_race,
                    code="WORKER_DEAD",
                    reason="race check",
                    runner_factory=lambda _cfg: runner,
                )
                self.assertIsNone(res_locked)
                self.assertEqual(store_race.load_state().state, State.IMPLEMENTING)

                # Simulate probe_lock returning unlocked once, while acquire_lock raises RunLockError.
                with (
                    mock.patch.object(RunStore, "probe_lock", return_value=(False, None)),
                    mock.patch.object(
                        RunStore, "acquire_lock", side_effect=RunLockError("locked")
                    ),
                ):
                    wd = run_watchdog(
                        repo=str(repo_dir),
                        runner_factory=lambda _cfg: runner,
                    )
                self.assertEqual(wd["errors"], [])
                self.assertEqual(wd["escalated"], [])
                self.assertEqual(len(wd["alive"]), 1)
                self.assertEqual(wd["alive"][0]["run_id"], "run-race")
            finally:
                _stop_proc(locker)

    def test_watchdog_multi_repo_isolates_missing_repo_and_corrupt_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            good_repo = tmp_path / "good_repo"
            good_repo.mkdir()
            missing_repo = tmp_path / "missing_repo"

            # Corrupt run
            corrupt_dir = good_repo / ".factory" / "runs" / "run-corrupt"
            corrupt_dir.mkdir(parents=True)
            (corrupt_dir / "state.json").write_text("{not valid json", encoding="utf-8")

            # Valid dead run
            store_dead = _make_run(good_repo, "run-dead", State.IMPLEMENTING)

            # Locked alive run
            store_alive = _make_run(good_repo, "run-alive", State.IMPLEMENTING)

            cfg_path = tmp_path / "repos.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "repos": {
                            "missing_repo": {"root": str(missing_repo)},
                            "good_repo": {"root": str(good_repo)},
                        },
                    }
                ),
                encoding="utf-8",
            )

            locker = _spawn_lock_holder(store_alive.lock_path)
            runner = StubRunner()
            try:
                with mock.patch("factory.reporting.send_desktop_notification"):
                    res = run_watchdog(
                        config_path=cfg_path,
                        runner_factory=lambda _cfg: runner,
                    )
            finally:
                _stop_proc(locker)

            self.assertEqual(len(res["errors"]), 2)
            self.assertEqual(len(res["alive"]), 1)
            self.assertEqual(res["alive"][0]["run_id"], "run-alive")
            self.assertEqual(len(res["escalated"]), 1)
            self.assertEqual(res["escalated"][0]["run_id"], "run-dead")
            self.assertEqual(store_dead.load_state().state, State.ESCALATED)

    def test_pid_verification_binds_to_exact_run_dir_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "demo-repo"
            repo_dir.mkdir()
            store = _make_run(repo_dir, "run-1", State.IMPLEMENTING)
            colliding_dir = Path(f"{store.run_dir}-extra")

            # Real child process whose argv contains "factory.cli" and a prefix-colliding run_dir.
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import time; time.sleep(30)",
                    "factory.cli",
                    "--run",
                    str(colliding_dir),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            sup_pid_file = store.run_dir / SUPERVISOR_PID_FILE
            sup_pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
            try:
                self.assertEqual(
                    live_factory_pid_from_file(sup_pid_file, run_dir=colliding_dir),
                    proc.pid,
                )
                self.assertIsNone(
                    live_factory_pid_from_file(sup_pid_file, run_dir=store.run_dir)
                )
                self.assertIsNone(terminate_run_processes(store))
                self.assertIsNone(
                    proc.poll(),
                    "terminate_run_processes must not kill a factory.cli process for another run_dir",
                )

                wd = run_watchdog(repo=str(repo_dir), dry_run=True)
                self.assertEqual(wd["alive"], [])
                self.assertEqual(len(wd["escalated"]), 1)
                self.assertEqual(wd["escalated"][0]["run_id"], "run-1")
                self.assertEqual(wd["escalated"][0]["code"], "WORKER_DEAD")
                self.assertIsNone(proc.poll())
            finally:
                _stop_proc(proc)

    def test_escalate_dead_worker_cleans_pid_files_even_when_notify_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "demo-repo"
            repo_dir.mkdir()
            store = _make_run(repo_dir, "run-pid-clean", State.IMPLEMENTING)
            w_pid = store.run_dir / WORKER_PID_FILE
            s_pid = store.run_dir / SUPERVISOR_PID_FILE
            w_pid.write_text("999991\n", encoding="utf-8")
            s_pid.write_text("999992\n", encoding="utf-8")

            with (
                mock.patch(
                    "factory.watchdog.finalize_run_reports_and_notify",
                    side_effect=RuntimeError("notify boom"),
                ),
                self.assertRaisesRegex(RuntimeError, "notify boom"),
            ):
                escalate_dead_worker(
                    store,
                    code="WORKER_DEAD",
                    reason="worker gone",
                    runner_factory=lambda _cfg: StubRunner(),
                )
            self.assertEqual(store.load_state().state, State.ESCALATED)
            self.assertFalse(w_pid.exists())
            self.assertFalse(s_pid.exists())

    def test_watchdog_clears_phase_wait_on_dead_worker_and_treats_waiting_worker_as_alive(self) -> None:
        from factory.concurrency_models import PhaseWaitState

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "demo-repo"
            repo_dir.mkdir()
            store_alive = _make_run(repo_dir, "run-waiting-alive", State.VERIFYING)
            st_alive = store_alive.load_state()
            st_alive.phase_wait = PhaseWaitState(
                kind="WAITING_VERIFY_SLOT",
                started_at="2026-12-29T10:00:00Z",
                holders=["run-other"],
                resource_key="verify-slot",
            )
            store_alive.save_state(st_alive)

            store_dead = _make_run(repo_dir, "run-waiting-dead", State.VERIFYING)
            st_dead = store_dead.load_state()
            st_dead.phase_wait = PhaseWaitState(
                kind="WAITING_VERIFY_SLOT",
                started_at="2026-12-29T10:00:00Z",
                holders=["run-other"],
                resource_key="verify-slot",
            )
            store_dead.save_state(st_dead)

            locker = _spawn_lock_holder(store_alive.lock_path)
            runner = StubRunner()
            try:
                with mock.patch("factory.reporting.send_desktop_notification"):
                    res = run_watchdog(
                        repo=str(repo_dir),
                        runner_factory=lambda _cfg: runner,
                    )
            finally:
                _stop_proc(locker)

            self.assertEqual(res["errors"], [])
            self.assertEqual([a["run_id"] for a in res["alive"]], ["run-waiting-alive"])
            self.assertEqual([e["run_id"] for e in res["escalated"]], ["run-waiting-dead"])
            self.assertEqual(res["escalated"][0]["code"], "WORKER_DEAD")
            self.assertIsNotNone(store_alive.load_state().phase_wait)
            self.assertEqual(store_alive.load_state().phase_wait.kind, "WAITING_VERIFY_SLOT")
            dead_after = store_dead.load_state()
            self.assertEqual(dead_after.state, State.ESCALATED)
            self.assertIsNone(dead_after.phase_wait)

    def test_wait_status_and_watchdog(self) -> None:
        from factory.concurrency_models import PhaseWaitState

        with tempfile.TemporaryDirectory() as tmp, mock.patch("factory.reporting.send_desktop_notification"):
            repo = Path(tmp)
            alive, dead = [_make_run(repo, name, State.VERIFYING) for name in ("alive", "dead")]
            for store in (alive, dead):
                state = store.load_state()
                state.phase_wait = PhaseWaitState("WAITING_GROUP_LOCK", "2026-12-29T10:00:00Z", ["A"])
                store.save_state(state)
            locker = _spawn_lock_holder(alive.lock_path)
            try:
                with mock.patch("factory.watchdog._utc_now_iso", return_value="2026-12-29T10:00:07Z"):
                    run_watchdog(repo=str(repo), runner_factory=lambda _: StubRunner())
                once = dead.load_state()
                run_watchdog(repo=str(repo), runner_factory=lambda _: StubRunner())
                self.assertEqual(alive.load_state().state, State.VERIFYING)
                self.assertEqual(alive.load_state().phase_wait.holders, ["A"])
                self.assertEqual(once.state, State.ESCALATED)
                self.assertIsNone(once.phase_wait)
                self.assertEqual(once.concurrency_metrics.to_public_dict().get("group_lock_wait_sec"), 7)
                self.assertEqual(dead.load_state(), once)
            finally:
                _stop_proc(locker)

    def test_escalate_dead_worker_finalizes_interrupted_pre_verify_merge_wait(self) -> None:
        from factory.concurrency_models import PhaseWaitState

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "demo-repo"
            repo_dir.mkdir()
            store = _make_run(repo_dir, "run-killed-pre-wait", State.VERIFYING)
            st = store.load_state()
            st.concurrency_metrics.pre_verify_merge_wait_completed = True
            st.concurrency_metrics.pre_verify_merge_waited = True
            st.concurrency_metrics.pre_verify_merge_wait_reason = "waiting"
            st.concurrency_metrics.pre_verify_merge_wait_sec = 0.0
            st.phase_wait = PhaseWaitState(
                kind="PRE_VERIFY_MERGE_WAIT",
                started_at="2026-12-29T10:00:00Z",
                holders=["run-merging-peer"],
                resource_key="/tmp/demo-repo/.git",
                reason="waiting_for_active_merge",
            )
            store.save_state(st)

            runner = StubRunner()
            with (
                mock.patch("factory.reporting.send_desktop_notification"),
                mock.patch("factory.watchdog._utc_now_iso", return_value="2026-12-29T10:05:00Z"),
            ):
                res = run_watchdog(repo=str(repo_dir), runner_factory=lambda _cfg: runner)

            self.assertEqual([e["run_id"] for e in res["escalated"]], ["run-killed-pre-wait"])
            after = store.load_state()
            self.assertEqual(after.state, State.ESCALATED)
            self.assertIsNone(after.phase_wait)
            self.assertTrue(after.concurrency_metrics.pre_verify_merge_wait_completed)
            self.assertEqual(after.concurrency_metrics.pre_verify_merge_wait_reason, "interrupted")
            # Elapsed 300s must be clamped to default pre_verify_merge_wait_sec (60s)
            self.assertGreater(after.concurrency_metrics.pre_verify_merge_wait_sec, 0.0)
            self.assertLessEqual(after.concurrency_metrics.pre_verify_merge_wait_sec, 60.0)


if __name__ == "__main__":
    unittest.main()
