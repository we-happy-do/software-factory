"""End-to-end tests for cross-repo DAG queue, zero-daemon relay, concurrency, and auto-pull."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from factory import cli, queue_relay, queue_relay_helpers
from factory.models import EscalationInfo
from factory.queue_models import QueueValidationError
from factory.queue_store import QueueStore, is_pid_alive
from factory.repo_registry import ConfigError, load_repo_config
from factory.states import State
from factory.store import RunStore

_VALID_DESIGN_MD = (
    "# Queue Relay Design\n\n"
    "## Intent\nValidate cross-repo DAG queue and concurrency relay behavior.\n\n"
    "## Goals / Non-Goals\n- Goals: Verify queueing, locking, and relay scheduling.\n\n"
    "## Constraints\n- Zero external runtime dependencies and file-lock serialization.\n\n"
    "## Approaches\n- Selected zero-daemon relay over a persistent scheduler daemon.\n\n"
    "## What's Left to the Builder\n- Standard test fixtures and helper layouts.\n"
)


def _run_git(cwd: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Factory Queue Test",
            "GIT_AUTHOR_EMAIL": "queue@example.com",
            "GIT_COMMITTER_NAME": "Factory Queue Test",
            "GIT_COMMITTER_EMAIL": "queue@example.com",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return proc.stdout.strip()


def _init_git_repo(repo_dir: Path, *, with_bare_remote: bool = False) -> tuple[Path, Path | None]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_git(repo_dir, "init", "-b", "main")
    (repo_dir / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    _run_git(repo_dir, "add", "README.md")
    _run_git(repo_dir, "commit", "-m", "chore: init repo")
    remote_dir: Path | None = None
    if with_bare_remote:
        remote_dir = repo_dir.parent / f"{repo_dir.name}.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(remote_dir)],
            capture_output=True,
            text=True,
            check=True,
        )
        _run_git(repo_dir, "remote", "add", "origin", str(remote_dir))
        _run_git(repo_dir, "push", "-u", "origin", "main")
    return repo_dir, remote_dir


def _invoke_cli(argv: list[str], env_overrides: dict[str, str]) -> tuple[int, dict[str, object]]:
    buf = io.StringIO()
    with mock.patch.dict(os.environ, env_overrides), contextlib.redirect_stdout(buf):
        rc = cli.main(argv)
    raw = buf.getvalue().strip()
    lines = raw.splitlines()
    if len(lines) > 30:
        raise AssertionError(f"CLI JSON exceeded 30-line budget ({len(lines)} lines)")
    return rc, json.loads(raw)


def _write_multi_repo_config(
    tmp_path: Path,
    repos: dict[str, dict[str, object]],
    *,
    max_concurrent_runs: int = 2,
    auto_pull_on_merge: bool = True,
    group_policies: dict[str, str] | None = None,
) -> Path:
    cfg_path = tmp_path / "repos.json"
    payload = {
        "version": 1,
        "defaults": {
            "queue": {
                "max_concurrent_runs": max_concurrent_runs,
                **({"group_policies": group_policies} if group_policies is not None else {}),
                "weight": 1,
                "concurrency_group": None,
                "auto_pull_on_merge": auto_pull_on_merge,
                "state_dir": str(tmp_path / "queue-state"),
            }
        },
        "repos": repos,
    }
    cfg_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return cfg_path


def _init_and_freeze(
    repo_name: str,
    title: str,
    design_path: Path,
    cfg_path: Path,
    env: dict[str, str],
    *,
    after: list[str] | None = None,
    freeze: bool = True,
) -> tuple[str, Path]:
    cmd = [
        "init",
        "--repo",
        repo_name,
        "--title",
        title,
        "--design-file",
        str(design_path),
        "--config",
        str(cfg_path),
    ]
    for dep in after or []:
        cmd.extend(["--after", dep])
    rc, out = _invoke_cli(cmd, env)
    if rc != 0:
        raise AssertionError(f"init failed: {out}")
    run_id = str(out["run_id"])
    run_dir = Path(str(out["run_dir"]))
    if freeze:
        rc_f, out_f = _invoke_cli(["freeze", "--run", str(run_dir), "--config", str(cfg_path)], env)
        if rc_f != 0:
            raise AssertionError(f"freeze failed: {out_f}")
    return run_id, run_dir


class TestQueueRelayE2E(unittest.TestCase):
    def test_after_declarations_and_dag_rejection_across_init_freeze_run(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-dag-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                },
            )
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            # 1. init A, then init B --after A (by run_id)
            run_a, dir_a = _init_and_freeze("repo-a", "Task A", design, cfg_path, env)
            run_b, dir_b = _init_and_freeze("repo-b", "Task B", design, cfg_path, env, after=[run_a], freeze=False)

            # 2. freeze --after <run_dir> (idempotent + resolves dir)
            rc_f, out_f = _invoke_cli(
                ["freeze", "--run", str(dir_b), "--after", str(dir_a), "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc_f, 0, out_f)
            self.assertEqual(out_f["depends_on"], [run_a])

            # 3. Unknown dependency rejected
            rc_unk, out_unk = _invoke_cli(
                [
                    "init",
                    "--repo",
                    "repo-a",
                    "--title",
                    "Bad dep",
                    "--design-file",
                    str(design),
                    "--after",
                    "non-existent-run-id",
                    "--config",
                    str(cfg_path),
                ],
                env,
            )
            self.assertNotEqual(rc_unk, 0)
            self.assertEqual(out_unk["error_code"], "DEPENDENCY_NOT_FOUND")

            # 4. Self-dependency rejected on run --detach
            rc_self, out_self = _invoke_cli(
                ["run", "--run", str(dir_a), "--after", run_a, "--detach", "--config", str(cfg_path)],
                env,
            )
            self.assertNotEqual(rc_self, 0)
            self.assertEqual(out_self["error_code"], "CYCLIC_DEPENDENCY")

            # 5. Cross-run cycle (A -> B when B -> A) rejected on run --detach
            rc_cyc, out_cyc = _invoke_cli(
                ["run", "--run", str(dir_a), "--after", run_b, "--detach", "--config", str(cfg_path)],
                env,
            )
            self.assertNotEqual(rc_cyc, 0)
            self.assertEqual(out_cyc["error_code"], "CYCLIC_DEPENDENCY")

            # 6. Foreground run on B while A is not MERGED rejected fail-closed
            rc_fg, out_fg = _invoke_cli(["run", "--run", str(dir_b), "--config", str(cfg_path)], env)
            self.assertNotEqual(rc_fg, 0)
            self.assertEqual(out_fg["error_code"], "DEPENDENCY_NOT_SATISFIED")

            # 7. run B --detach queues B with WAITING_DEPENDENCY
            rc_q, out_q = _invoke_cli(
                ["run", "--run", str(dir_b), "--detach", "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc_q, 0, out_q)
            self.assertTrue(out_q["queued"])
            self.assertEqual(out_q["state"], State.QUEUED.value)
            self.assertEqual(out_q["blocking_reason"], "WAITING_DEPENDENCY")
            self.assertEqual(out_q["blocking_runs"], [run_a])

    def test_unregistered_path_rejects_local_group_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = _init_git_repo(Path(tmp) / "unregistered")
            policy = {"heavy-web": "operation"}
            cfg = _write_multi_repo_config(Path(tmp), {}, group_policies=policy)
            local = repo / ".factory" / "repo.json"
            local.parent.mkdir()
            local.write_text(json.dumps({"queue": {"group_policies": policy}}), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "group_policies.*global-only"):
                load_repo_config(repo, user_config_path=cfg)

    def test_admission_parity(self) -> None:
        for entry in ("foreground", "batch", "relay", "direct", "resume", "status", "supervised"):
            for by_path in (True, False):
                for group, policies, busy in (
                    ("heavy-web", None, False),
                    ("heavy-web", {"heavy-web": "run"}, True),
                    ("other", None, True),
                    ("other", {"other": "operation"}, False),
                    (None, None, False),
                ):
                    with (
                        self.subTest(entry=entry, by_path=by_path, group=group, policies=policies),
                        tempfile.TemporaryDirectory() as tmp,
                        mock.patch.dict(os.environ, {"HOME": tmp, "XDG_CONFIG_HOME": tmp}),
                    ):
                        self._check_admission(Path(tmp), entry, by_path, group, policies, busy)

    def _check_admission(self, tmp, entry, by_path, group, policies, busy):
        peer, _ = _init_git_repo(tmp / "peer")
        target, _ = _init_git_repo(tmp / "CodeLens")
        queue = {"concurrency_group": group}
        repos = {"peer": {"root": str(peer), "queue": queue}}
        if by_path:
            local = target / ".factory" / "repo.json"
            local.parent.mkdir()
            local.write_text(json.dumps({"queue": queue}), encoding="utf-8")
        else:
            repos["CodeLens"] = {"root": str(target), "queue": queue}
        cfg = _write_multi_repo_config(tmp, repos, group_policies=policies)
        env = {"FACTORY_QUEUE_DIR": str(tmp / "queue-state"), "FACTORY_TEST_STUB_MODE": "1"}
        design = tmp / "design.md"
        design.write_text(_VALID_DESIGN_MD, encoding="utf-8")
        peer_id, peer_dir = _init_and_freeze("peer", "Peer", design, cfg, env)
        rid, path = _init_and_freeze(str(target) if by_path else "CodeLens", "Candidate", design, cfg, env)
        store, qstore = RunStore(path), QueueStore(tmp / "queue-state")
        st = store.load_state()
        st.state = {"direct": State.IMPLEMENTING, "resume": State.ESCALATED,
                    "status": State.QUEUED, "relay": State.QUEUED}.get(entry, State.DESIGN_FROZEN)
        store.save_state(st)
        with mock.patch.dict(os.environ, env):
            queue_relay.register_and_validate_dependencies(rid, st.repo_name, path, [], [], config_path=cfg)
            queue_relay.register_and_validate_dependencies(peer_id, "peer", peer_dir, [], [], config_path=cfg)
        qstore.mark_dispatched(peer_id, os.getpid(), "2026-12-29T00:00:00Z")
        expected = "CONCURRENCY_GROUP_BUSY" if busy else None
        launches = []

        def spawn(run_dir, _cfg):
            launches.append(RunStore(run_dir).load_state().run_id)
            return os.getpid(), run_dir / "worker.log"

        supervisor_pid = os.getpid() + 1000
        with (
            mock.patch.dict(os.environ, env),
            contextlib.ExitStack() as supervisor,
            mock.patch.object(queue_relay, "spawn_detached_worker", spawn),
        ):
            if entry == "status":
                for name in (None, st.repo_name):
                    status = queue_relay.get_queue_status(repo_filter=name, config_path=cfg)
                    (item,) = status["queued"]
                    self.assertEqual(status["used_weight"], 1)
                    self.assertEqual((item["run_id"], item["concurrency_group"]), (rid, group))
                    self.assertEqual((item["eligible"], item["blocking_reason"]), (not busy, expected))
                    self.assertEqual(item["blocking_runs"], [peer_id] if busy else [])
                return
            if entry in {"foreground", "supervised", "direct"}:
                if entry == "supervised":
                    live = {os.getpid(), supervisor_pid}
                    supervisor.enter_context(mock.patch("os.getppid", return_value=supervisor_pid))
                    supervisor.enter_context(mock.patch("factory.queue_store.is_pid_alive", side_effect=live.__contains__))
                    qstore.mark_dispatched(rid, supervisor_pid, "2026-12-29T00:00:00Z")
                try:
                    if entry == "direct":
                        queue_relay.enqueue_and_dispatch([path], after_refs=[], config_path=cfg)
                    else:
                        queue_relay_helpers.assert_foreground_admission_allowed(path, st, config_path=cfg)
                except QueueValidationError as exc:
                    self.assertEqual(exc.code, expected)
                    return
                self.assertFalse(busy)
                lease = qstore.load_registry()[rid]
                self.assertEqual(lease.dispatched_pid, supervisor_pid if entry == "supervised" else os.getpid())
            elif entry == "resume":
                resumed = store.load_state()
                resumed.state = State.IMPLEMENTING
                res = queue_relay.handle_resume_dispatch(st, resumed, path, config_path=cfg)
                self.assertEqual((res["queued"], res.get("blocking_reason")), (busy, expected))
                if busy:
                    self.assertEqual(store.load_state().resume_target_state, State.IMPLEMENTING)
            elif entry == "batch":
                res = queue_relay.enqueue_and_dispatch([path], after_refs=[], config_path=cfg)
                self.assertEqual([i["blocking_reason"] for i in res["queued"]], [expected] if busy else [])
            elif entry == "relay":
                queue_relay.trigger_dispatch(config_path=cfg)
            queue_relay.trigger_dispatch(config_path=cfg)
            status = queue_relay.get_queue_status(config_path=cfg)
            self.assertEqual(status["used_weight"], 1 if busy else 2)
            self.assertEqual(launches, [] if busy or entry in {"foreground", "supervised"} else [rid])
            if busy:
                self.assertEqual(status["queued"][0]["blocking_reason"], expected)

    def test_batch_enqueue_concurrency_quota_heavy_web_mutex_and_relay(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-batch-") as tmp:
            tmp_path = Path(tmp)
            tb_repo, _ = _init_git_repo(tmp_path / "traceboard")
            ww_repo, _ = _init_git_repo(tmp_path / "winwin")
            csr_repo, _ = _init_git_repo(tmp_path / "code-swarm-review")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "traceboard": {
                        "root": str(tb_repo),
                        "base_branch": "main",
                        "queue": {"concurrency_group": "heavy-web", "weight": 1},
                    },
                    "winwin": {
                        "root": str(ww_repo),
                        "base_branch": "main",
                        "queue": {"concurrency_group": "heavy-web", "weight": 1},
                    },
                    "code-swarm-review": {
                        "root": str(csr_repo),
                        "base_branch": "main",
                        "queue": {"concurrency_group": None, "weight": 1},
                    },
                },
                max_concurrent_runs=2,
                group_policies={"heavy-web": "run"},
            )
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            tb_id, tb_dir = _init_and_freeze("traceboard", "TB task", design, cfg_path, env)
            ww_id, ww_dir = _init_and_freeze("winwin", "WW task", design, cfg_path, env)
            csr1_id, csr1_dir = _init_and_freeze("code-swarm-review", "CSR 1", design, cfg_path, env)
            csr2_id, csr2_dir = _init_and_freeze(
                "code-swarm-review", "CSR 2", design, cfg_path, env, after=[csr1_id]
            )

            # Spawn real lightweight sleeper processes so dispatched_pid stays live while we inspect
            spawned_procs: list[subprocess.Popen[str]] = []
            spawned_order: list[str] = []

            def _fake_spawn(run_dir: Path, _cfg: Path | None) -> tuple[int, Path]:
                proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    start_new_session=True,
                )
                spawned_procs.append(proc)
                rid = RunStore(run_dir).load_state().run_id
                spawned_order.append(rid)
                log_path = run_dir / "logs" / "worker.log"
                log_path.parent.mkdir(parents=True, exist_ok=True)
                return proc.pid, log_path

            try:
                with mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn):
                    rc, out = _invoke_cli(
                        [
                            "run",
                            "--run",
                            str(tb_dir),
                            "--run",
                            str(ww_dir),
                            "--run",
                            str(csr1_dir),
                            "--run",
                            str(csr2_dir),
                            "--detach",
                            "--config",
                            str(cfg_path),
                        ],
                        env,
                    )
                self.assertEqual(rc, 0, out)
                self.assertEqual(len(out["dispatched"]), 2)
                dispatched_ids = {d["run_id"] for d in out["dispatched"]}
                # heavy-web mutex: traceboard & winwin cannot run together
                self.assertFalse({tb_id, ww_id}.issubset(dispatched_ids))
                self.assertIn(csr1_id, dispatched_ids)
                self.assertNotIn(csr2_id, dispatched_ids)

                # Verify queue status reports CONCURRENCY_GROUP_BUSY and WAITING_DEPENDENCY
                rc_st, qst = _invoke_cli(["queue", "status", "--config", str(cfg_path)], env)
                self.assertEqual(rc_st, 0, qst)
                self.assertEqual(qst["running_count"], 2)
                self.assertEqual(qst["queued_count"], 2)
                queued_by_id = {q["run_id"]: q for q in qst["queued"]}
                other_web = ww_id if tb_id in dispatched_ids else tb_id
                self.assertEqual(queued_by_id[other_web]["blocking_reason"], "CONCURRENCY_GROUP_BUSY")
                self.assertEqual(queued_by_id[csr2_id]["blocking_reason"], "WAITING_DEPENDENCY")

                # Finish first heavy-web run -> on_worker_exit relays the second heavy-web run
                first_web_dir = tb_dir if tb_id in dispatched_ids else ww_dir
                first_web_store = RunStore(first_web_dir)
                st_web = first_web_store.load_state()
                st_web.state = State.MERGED
                first_web_store.save_state(st_web)
                web_cfg = load_repo_config(st_web.repo_name, user_config_path=cfg_path)
                with (
                    mock.patch.dict(os.environ, env),
                    mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn),
                ):
                    relay1 = queue_relay.on_worker_exit(first_web_dir, st_web, web_cfg, config_path=cfg_path)
                self.assertEqual([d["run_id"] for d in relay1["dispatched"]], [other_web])

                # Finish csr1 -> on_worker_exit unlocks & relays csr2
                csr1_store = RunStore(csr1_dir)
                st_csr1 = csr1_store.load_state()
                st_csr1.state = State.MERGED
                csr1_store.save_state(st_csr1)
                csr_cfg = load_repo_config("code-swarm-review", user_config_path=cfg_path)
                with (
                    mock.patch.dict(os.environ, env),
                    mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn),
                ):
                    relay2 = queue_relay.on_worker_exit(csr1_dir, st_csr1, csr_cfg, config_path=cfg_path)
                self.assertEqual([d["run_id"] for d in relay2["dispatched"]], [csr2_id])
            finally:
                for p in spawned_procs:
                    if p.poll() is None:
                        p.kill()
                    p.wait(timeout=5)

    def test_concurrent_dispatch_lease_prevents_double_launch_and_oversubscription(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-race-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                },
                max_concurrent_runs=1,
            )
            qdir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(qdir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            id_a, dir_a = _init_and_freeze("repo-a", "Race A", design, cfg_path, env)
            id_b, dir_b = _init_and_freeze("repo-b", "Race B", design, cfg_path, env)

            # Put both directly into QUEUED + registered (without spawning yet)
            qstore = QueueStore(qdir)
            for rid, rname, rdir in ((id_a, "repo-a", dir_a), (id_b, "repo-b", dir_b)):
                st = RunStore(rdir).load_state()
                st.state = State.QUEUED
                st.queued_at = "2026-12-29T01:00:00Z"
                RunStore(rdir).save_state(st)
                from factory.queue_models import QueueRegistryEntry

                qstore.upsert_entry(
                    QueueRegistryEntry(
                        run_id=rid,
                        repo_name=rname,
                        run_dir=str(rdir.resolve()),
                        registered_at="2026-12-29T01:00:00Z",
                    )
                )

            # Launch 4 real concurrent `factory.cli queue dispatch` subprocesses simultaneously
            sub_env = os.environ.copy()
            sub_env.update(env)
            sub_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
            procs = [
                subprocess.Popen(
                    [sys.executable, "-m", "factory.cli", "queue", "dispatch", "--config", str(cfg_path)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=sub_env,
                )
                for _ in range(4)
            ]
            dispatched_all: list[dict[str, object]] = []
            try:
                for p in procs:
                    stdout, stderr = p.communicate(timeout=20)
                    self.assertEqual(p.returncode, 0, f"dispatch failed: stdout={stdout} stderr={stderr}")
                    payload = json.loads(stdout.strip())
                    self.assertTrue(payload["ok"])
                    dispatched_all.extend(payload["dispatched"])
            finally:
                for p in procs:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                for item in dispatched_all:
                    pid = int(item["pid"])
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline and is_pid_alive(pid):
                        time.sleep(0.05)
                from factory import watchdog as _watchdog

                for rdir in (dir_a, dir_b):
                    _watchdog.terminate_run_processes(RunStore(rdir))
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and (
                        _watchdog.live_factory_pid_from_file(rdir / _watchdog.SUPERVISOR_PID_FILE, run_dir=rdir)
                        is not None
                        or _watchdog.live_factory_pid_from_file(rdir / _watchdog.WORKER_PID_FILE, run_dir=rdir)
                        is not None
                    ):
                        time.sleep(0.05)

            # Under scheduler.lock + dispatched_pid lease with max_concurrent_runs=1,
            # at least 1 and never more than 1 initial run per slot can be double-launched.
            dispatched_ids = [str(item["run_id"]) for item in dispatched_all]
            self.assertEqual(len(dispatched_ids), len(set(dispatched_ids)), f"Duplicate launch detected: {dispatched_all}")
            self.assertGreaterEqual(len(dispatched_ids), 1)

            # Verify live dispatched_pid lease rejects re-enqueue with RUN_ALREADY_LOCKED
            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
            try:
                st_a = RunStore(dir_a).load_state()
                st_a.state = State.QUEUED
                RunStore(dir_a).save_state(st_a)
                qstore.mark_dispatched(id_a, sleeper.pid, "2026-12-29T01:05:00Z")
                rc_dup, out_dup = _invoke_cli(
                    ["run", "--run", str(dir_a), "--detach", "--config", str(cfg_path)],
                    env,
                )
                self.assertNotEqual(rc_dup, 0)
                self.assertEqual(out_dup["error_code"], "RUN_ALREADY_LOCKED")
            finally:
                if sleeper.poll() is None:
                    sleeper.kill()
                sleeper.wait(timeout=5)

    def test_upstream_pause_and_abort_isolation_then_resume_unlocks_downstream(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-prop-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            repo_c, _ = _init_git_repo(tmp_path / "repo-c")
            repo_d, _ = _init_git_repo(tmp_path / "repo-d")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                    "repo-c": {"root": str(repo_c), "base_branch": "main"},
                    "repo-d": {"root": str(repo_d), "base_branch": "main"},
                },
                max_concurrent_runs=2,
            )
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            id_a, dir_a = _init_and_freeze("repo-a", "Upstream A", design, cfg_path, env)
            id_b, dir_b = _init_and_freeze("repo-b", "Mid B", design, cfg_path, env, after=[id_a])
            id_c, dir_c = _init_and_freeze("repo-c", "Leaf C", design, cfg_path, env, after=[id_b])
            id_d, dir_d = _init_and_freeze("repo-d", "Independent D", design, cfg_path, env)

            # Put A into WAITING_HUMAN
            store_a = RunStore(dir_a)
            st_a = store_a.load_state()
            st_a.state = State.WAITING_HUMAN
            st_a.escalation = EscalationInfo(
                code="NEEDS_HUMAN",
                reason="Clarify API schema",
                paused_from_state=State.IMPLEMENTING,
            )
            store_a.save_state(st_a)

            spawned_procs: list[subprocess.Popen[str]] = []
            spawned_ids: list[str] = []

            def _fake_spawn(run_dir: Path, _cfg: Path | None) -> tuple[int, Path]:
                proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    start_new_session=True,
                )
                spawned_procs.append(proc)
                rid = RunStore(run_dir).load_state().run_id
                spawned_ids.append(rid)
                return proc.pid, run_dir / "logs" / "worker.log"

            try:
                # Batch enqueue B, C, D -> D must immediately dispatch despite A being WAITING_HUMAN
                with mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn):
                    rc_enq, out_enq = _invoke_cli(
                        [
                            "queue",
                            "enqueue",
                            "--run",
                            str(dir_b),
                            "--run",
                            str(dir_c),
                            "--run",
                            str(dir_d),
                            "--config",
                            str(cfg_path),
                        ],
                        env,
                    )
                self.assertEqual(rc_enq, 0, out_enq)
                self.assertEqual([d["run_id"] for d in out_enq["dispatched"]], [id_d])

                # Queue status shows B directly blocked by A, C transitively blocked by A via B
                rc_qs, qst = _invoke_cli(["queue", "status", "--config", str(cfg_path)], env)
                self.assertEqual(rc_qs, 0, qst)
                q_by_id = {q["run_id"]: q for q in qst["queued"]}
                self.assertEqual(q_by_id[id_b]["blocking_reason"], "BLOCKED_UPSTREAM_PAUSED")
                self.assertEqual(q_by_id[id_b]["blocking_runs"], [id_a])
                self.assertEqual(q_by_id[id_c]["blocking_reason"], "BLOCKED_UPSTREAM_PAUSED")
                self.assertEqual(q_by_id[id_c]["blocking_runs"], [id_b])
                self.assertEqual([rb["run_id"] for rb in q_by_id[id_c]["root_blockers"]], [id_a])
                self.assertEqual(q_by_id[id_c]["root_blockers"][0]["via_run_id"], id_b)
                pfb = {item["run_id"]: item for item in qst["paused_or_failed_blockers"]}
                self.assertIn(id_a, pfb)
                self.assertEqual(pfb[id_a]["affected_runs"], sorted([id_b, id_c]))

                # Resume A with --detach -> launches A (1 slot still free alongside D)
                with mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn):
                    rc_res, out_res = _invoke_cli(
                        ["resume", "--run", str(dir_a), "--note", "Use v2 schema", "--detach", "--config", str(cfg_path)],
                        env,
                    )
                self.assertEqual(rc_res, 0, out_res)
                self.assertFalse(out_res["queued"])
                self.assertEqual(out_res["state"], State.IMPLEMENTING.value)

                # Verify stale paused_state concurrent resume fails closed (TOCTOU guard)
                with (
                    mock.patch.dict(os.environ, env),
                    self.assertRaises(QueueValidationError) as ctx_err,
                ):
                    queue_relay.handle_resume_dispatch(st_a, st_a, dir_a, config_path=cfg_path)
                self.assertEqual(ctx_err.exception.code, "CONCURRENT_STATE_CHANGE")

                # Mark A MERGED and trigger on_worker_exit -> B automatically unlocks & dispatches
                st_a_done = store_a.load_state()
                st_a_done.state = State.MERGED
                store_a.save_state(st_a_done)
                cfg_a = load_repo_config("repo-a", user_config_path=cfg_path)
                with (
                    mock.patch.dict(os.environ, env),
                    mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn),
                ):
                    relay_a = queue_relay.on_worker_exit(dir_a, st_a_done, cfg_a, config_path=cfg_path)
                self.assertEqual([d["run_id"] for d in relay_a["dispatched"]], [id_b])

                # Mark B MERGED and trigger on_worker_exit -> C automatically unlocks & dispatches
                st_b_done = RunStore(dir_b).load_state()
                st_b_done.state = State.MERGED
                RunStore(dir_b).save_state(st_b_done)
                cfg_b = load_repo_config("repo-b", user_config_path=cfg_path)
                with (
                    mock.patch.dict(os.environ, env),
                    mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn),
                ):
                    relay_b = queue_relay.on_worker_exit(dir_b, st_b_done, cfg_b, config_path=cfg_path)
                self.assertEqual([d["run_id"] for d in relay_b["dispatched"]], [id_c])
            finally:
                for p in spawned_procs:
                    if p.poll() is None:
                        p.kill()
                    p.wait(timeout=5)

    def test_auto_pull_on_merge_runs_on_clean_main_and_skips_dirty(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-autopull-") as tmp:
            tmp_path = Path(tmp)
            clean_repo, clean_remote = _init_git_repo(tmp_path / "clean-repo", with_bare_remote=True)
            dirty_repo, dirty_remote = _init_git_repo(tmp_path / "dirty-repo", with_bare_remote=True)
            assert clean_remote is not None and dirty_remote is not None

            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "clean-repo": {"root": str(clean_repo), "base_branch": "main"},
                    "dirty-repo": {"root": str(dirty_repo), "base_branch": "main"},
                },
                max_concurrent_runs=2,
                auto_pull_on_merge=True,
            )
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            _, clean_run_dir = _init_and_freeze("clean-repo", "Clean merge", design, cfg_path, env)
            _, dirty_run_dir = _init_and_freeze("dirty-repo", "Dirty merge", design, cfg_path, env)

            # Advance both bare remotes from separate clones (simulating GitHub merge on main)
            def _push_remote_commit(remote: Path, clone_dir: Path, filename: str) -> str:
                subprocess.run(
                    ["git", "clone", str(remote), str(clone_dir)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                (clone_dir / filename).write_text("merged upstream\n", encoding="utf-8")
                _run_git(clone_dir, "add", filename)
                _run_git(clone_dir, "commit", "-m", f"feat: add {filename}")
                _run_git(clone_dir, "push", "origin", "main")
                return _run_git(clone_dir, "rev-parse", "HEAD")

            clean_new_sha = _push_remote_commit(clean_remote, tmp_path / "clone-clean", "upstream.txt")
            dirty_old_sha = _run_git(dirty_repo, "rev-parse", "HEAD")
            _push_remote_commit(dirty_remote, tmp_path / "clone-dirty", "upstream2.txt")

            # Make dirty_repo dirty so auto-pull must safely skip it
            (dirty_repo / "README.md").write_text("# Uncommitted human edit\n", encoding="utf-8")

            # 1. Clean repo MERGED -> on_worker_exit pulls fast-forward and writes post-merge-pull.log
            st_clean = RunStore(clean_run_dir).load_state()
            st_clean.state = State.MERGED
            RunStore(clean_run_dir).save_state(st_clean)
            cfg_clean = load_repo_config("clean-repo", user_config_path=cfg_path)
            with mock.patch.dict(os.environ, env):
                res_clean = queue_relay.on_worker_exit(clean_run_dir, st_clean, cfg_clean, config_path=cfg_path)
            self.assertTrue(res_clean["auto_pull"]["ok"], res_clean)
            self.assertEqual(_run_git(clean_repo, "rev-parse", "HEAD"), clean_new_sha)
            self.assertTrue((clean_run_dir / "logs" / "post-merge-pull.log").is_file())

            # 2. Dirty repo MERGED -> safely skipped, does not overwrite human edits or raise
            st_dirty = RunStore(dirty_run_dir).load_state()
            st_dirty.state = State.MERGED
            RunStore(dirty_run_dir).save_state(st_dirty)
            cfg_dirty = load_repo_config("dirty-repo", user_config_path=cfg_path)
            with mock.patch.dict(os.environ, env):
                res_dirty = queue_relay.on_worker_exit(dirty_run_dir, st_dirty, cfg_dirty, config_path=cfg_path)
            self.assertFalse(res_dirty["auto_pull"]["ok"])
            self.assertIn("dirty", res_dirty["auto_pull"]["detail"])
            self.assertEqual(_run_git(dirty_repo, "rev-parse", "HEAD"), dirty_old_sha)
            self.assertEqual(
                (dirty_repo / "README.md").read_text(encoding="utf-8"),
                "# Uncommitted human edit\n",
            )

    def test_resume_parked_when_busy_and_abort_relays_independent_run(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-park-abort-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            repo_c, _ = _init_git_repo(tmp_path / "repo-c")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                    "repo-c": {"root": str(repo_c), "base_branch": "main"},
                },
                max_concurrent_runs=1,
            )
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            id_a, dir_a = _init_and_freeze("repo-a", "Active A", design, cfg_path, env)
            id_b, dir_b = _init_and_freeze("repo-b", "Paused B", design, cfg_path, env)
            id_c, dir_c = _init_and_freeze("repo-c", "Downstream C", design, cfg_path, env, after=[id_a])

            # Put B into WAITING_HUMAN so resume --detach can park it when A holds the sole slot
            st_b = RunStore(dir_b).load_state()
            st_b.state = State.WAITING_HUMAN
            st_b.escalation = EscalationInfo(
                code="NEEDS_HUMAN",
                reason="Confirm retry",
                paused_from_state=State.REVIEWING,
            )
            RunStore(dir_b).save_state(st_b)

            spawned_procs: list[subprocess.Popen[str]] = []

            def _fake_spawn(run_dir: Path, _cfg: Path | None) -> tuple[int, Path]:
                proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    start_new_session=True,
                )
                spawned_procs.append(proc)
                return proc.pid, run_dir / "logs" / "worker.log"

            try:
                # 1. Enqueue A and C -> A takes the single slot, C waits on A
                with mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn):
                    rc_enq, out_enq = _invoke_cli(
                        ["queue", "enqueue", "--run", str(dir_a), "--run", str(dir_c), "--config", str(cfg_path)],
                        env,
                    )
                self.assertEqual(rc_enq, 0, out_enq)
                self.assertEqual([d["run_id"] for d in out_enq["dispatched"]], [id_a])

                # 2. Resume B --detach while slot is full -> parks B in QUEUED with resume_target_state=REVIEWING
                rc_res, out_res = _invoke_cli(
                    ["resume", "--run", str(dir_b), "--note", "Approved", "--detach", "--config", str(cfg_path)],
                    env,
                )
                self.assertEqual(rc_res, 0, out_res)
                self.assertTrue(out_res["queued"])
                self.assertEqual(out_res["state"], State.QUEUED.value)
                self.assertEqual(out_res["resume_target_state"], State.REVIEWING.value)
                self.assertEqual(out_res["blocking_reason"], "CONCURRENCY_LIMIT")

                # 3. Abort A -> frees slot, blocks C with BLOCKED_UPSTREAM_ABORTED, and relays parked B
                with mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn):
                    rc_ab, out_ab = _invoke_cli(
                        ["abort", "--run", str(dir_a), "--reason", "cancelled", "--config", str(cfg_path)],
                        env,
                    )
                self.assertEqual(rc_ab, 0, out_ab)
                self.assertEqual(out_ab["state"], State.ABORTED.value)
                self.assertEqual([d["run_id"] for d in out_ab["dispatched"]], [id_b])

                rc_qs, qst = _invoke_cli(["queue", "status", "--config", str(cfg_path)], env)
                self.assertEqual(rc_qs, 0, qst)
                q_by_id = {q["run_id"]: q for q in qst["queued"]}
                self.assertEqual(q_by_id[id_c]["blocking_reason"], "BLOCKED_UPSTREAM_ABORTED")
                self.assertEqual(q_by_id[id_c]["blocking_runs"], [id_a])

                # 4. Verify `queue status --repo` filtering preserves global used_weight while scoping items
                rc_qf, qst_c = _invoke_cli(["queue", "status", "--repo", "repo-c", "--config", str(cfg_path)], env)
                self.assertEqual(rc_qf, 0, qst_c)
                self.assertEqual([q["run_id"] for q in qst_c["queued"]], [id_c])
                self.assertEqual(qst_c["running"], [])
            finally:
                for p in spawned_procs:
                    if p.poll() is None:
                        p.kill()
                    p.wait(timeout=5)

    def test_real_engine_activates_parked_queued_resume_and_foreground_after_check(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-engine-step-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                },
                max_concurrent_runs=2,
            )
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            id_a, _ = _init_and_freeze("repo-a", "Upstream A", design, cfg_path, env)
            _, dir_b = _init_and_freeze("repo-b", "Downstream B", design, cfg_path, env)

            # 1. Foreground `run --after` rejects while upstream A is not MERGED
            rc_fg_block, out_fg_block = _invoke_cli(
                ["run", "--run", str(dir_b), "--after", id_a, "--config", str(cfg_path)],
                env,
            )
            self.assertNotEqual(rc_fg_block, 0)
            self.assertEqual(out_fg_block["error_code"], "DEPENDENCY_NOT_SATISFIED")

            # 2. Park B in QUEUED with resume_target_state=IMPLEMENTING and verify real FactoryEngine._step activates it
            from factory.cli_stubs import StubRunner, StubSCM
            from factory.engine import FactoryEngine
            from factory.engine_stages import StageContext

            store_b = RunStore(dir_b)
            st_b = store_b.load_state()
            st_b.state = State.QUEUED
            st_b.queued_at = "2026-12-29T01:00:00Z"
            st_b.queue_block_reason = "CONCURRENCY_LIMIT"
            st_b.resume_target_state = State.IMPLEMENTING
            store_b.save_state(st_b)

            cfg_b = load_repo_config("repo-b", user_config_path=cfg_path)
            engine = FactoryEngine(store_b, cfg_b, StubRunner(), StubSCM())
            ctx = StageContext(
                store=store_b,
                intake=store_b.load_intake(),
                repo_cfg=cfg_b,
                runner=StubRunner(),
                scm=StubSCM(),
                sleep_fn=lambda _: None,
                clock_fn=lambda: 0.0,
                sync_skills_script=None,
                dispatch_agent=engine._dispatch_stage_agent,
                save_state=engine._save_state,
            )
            activated = engine._step(ctx, st_b)
            self.assertEqual(activated.state, State.IMPLEMENTING)
            self.assertIsNone(activated.resume_target_state)
            self.assertIsNone(activated.queued_at)
            self.assertIsNone(activated.queue_block_reason)

    def test_resolve_queue_dir_unifies_implicit_and_explicit_default_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-dir-") as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            default_cfg = fake_home / ".config" / "software-factory" / "repos.json"
            custom_cfg = Path(tmp) / "custom" / "repos.json"
            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}, clear=False):
                os.environ.pop("FACTORY_QUEUE_DIR", None)
                implicit_dir = queue_relay.resolve_queue_dir(None, None)
                explicit_default_dir = queue_relay.resolve_queue_dir(None, default_cfg)
                custom_dir = queue_relay.resolve_queue_dir(None, custom_cfg)
            self.assertEqual(implicit_dir, (fake_home / ".config" / "software-factory" / "queue").resolve())
            self.assertEqual(explicit_default_dir, implicit_dir)
            self.assertEqual(custom_dir, (custom_cfg.parent / ".factory-queue").resolve())

    def test_discover_runs_loads_queue_config_for_path_initialized_unregistered_repo(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-unreg-") as tmp:
            tmp_path = Path(tmp)
            unreg_repo, _ = _init_git_repo(tmp_path / "unreg-repo")
            (unreg_repo / ".factory").mkdir(parents=True, exist_ok=True)
            (unreg_repo / ".factory" / "repo.json").write_text(
                json.dumps({"queue": {"weight": 5, "concurrency_group": "heavy"}}),
                encoding="utf-8",
            )
            cfg_path = _write_multi_repo_config(tmp_path, {}, max_concurrent_runs=4)
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            run_id, run_dir = _init_and_freeze(str(unreg_repo), "Unreg Task", design, cfg_path, env)
            qstore = QueueStore(tmp_path / "queue-state")
            qstore.upsert_entry(
                queue_relay.QueueRegistryEntry(
                    run_id=run_id,
                    repo_name="unreg-repo",
                    run_dir=str(run_dir),
                    registered_at="2026-12-29T01:00:00Z",
                )
            )
            snapshots, _ = qstore.discover_runs({}, config_path=cfg_path)
            by_id = {s.run_id: s for s in snapshots}
            self.assertIn(run_id, by_id)
            self.assertEqual(by_id[run_id].weight, 5)
            self.assertEqual(by_id[run_id].concurrency_group, "heavy")

    def test_reject_duplicate_cross_repo_run_id_and_prevent_double_dispatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-dup-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                },
                max_concurrent_runs=2,
            )
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            for repo_name, repo_dir in (("repo-a", repo_a), ("repo-b", repo_b)):
                intake_file = tmp_path / f"intake-{repo_name}.json"
                intake_file.write_text(
                    json.dumps(
                        {
                            "run_id": "shared-dup-id",
                            "title": f"Task {repo_name}",
                            "target_repo": {"name": repo_name, "root": str(repo_dir), "base_branch": "main"},
                            "design": {"spec_path": str(design), "frozen": True},
                        }
                    ),
                    encoding="utf-8",
                )
                rc, out = _invoke_cli(["init", "--intake", str(intake_file), "--config", str(cfg_path)], env)
                self.assertEqual(rc, 0, out)

            dir_a = repo_a / ".factory" / "runs" / "shared-dup-id"
            dir_b = repo_b / ".factory" / "runs" / "shared-dup-id"
            # Enqueueing an ambiguous run_id must fail closed
            rc_enq, out_enq = _invoke_cli(
                ["run", "--run", str(dir_a), "--detach", "--config", str(cfg_path)], env
            )
            self.assertNotEqual(rc_enq, 0)
            self.assertEqual(out_enq["error_code"], "AMBIGUOUS_RUN_ID")

            # Even if both are already QUEUED on disk, trigger_dispatch must not spawn duplicate workers
            for d in (dir_a, dir_b):
                st = RunStore(d).load_state()
                st.state = State.QUEUED
                st.queued_at = "2026-12-29T01:00:00Z"
                RunStore(d).save_state(st)
            spawn_calls: list[Path] = []
            with (
                mock.patch.dict(os.environ, env),
                mock.patch(
                    "factory.queue_relay.spawn_detached_worker",
                    side_effect=lambda rd, _c: (spawn_calls.append(rd) or (99999, rd / "logs" / "worker.log")),
                ),
            ):
                disp = queue_relay.trigger_dispatch(config_path=cfg_path)
            self.assertEqual(disp["dispatched"], [])
            self.assertEqual(spawn_calls, [])

    def test_transitive_resume_block_reason_and_workspace_failed_requeue(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-trans-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            repo_c, _ = _init_git_repo(tmp_path / "repo-c")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                    "repo-c": {"root": str(repo_c), "base_branch": "main"},
                },
                max_concurrent_runs=2,
            )
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            id_a, dir_a = _init_and_freeze("repo-a", "A", design, cfg_path, env)
            id_b, dir_b = _init_and_freeze("repo-b", "B", design, cfg_path, env, after=[id_a])
            _, dir_c = _init_and_freeze("repo-c", "C", design, cfg_path, env, after=[id_b])

            st_a = RunStore(dir_a).load_state()
            st_a.state = State.ESCALATED
            st_a.escalation = EscalationInfo(code="BOOM", reason="failed", paused_from_state=State.IMPLEMENTING)
            RunStore(dir_a).save_state(st_a)

            st_b = RunStore(dir_b).load_state()
            st_b.state = State.QUEUED
            st_b.queued_at = "2026-12-29T01:00:00Z"
            RunStore(dir_b).save_state(st_b)

            # C failed in DESIGN_FROZEN (e.g. worktree creation) and now resumes while A is ESCALATED
            st_c = RunStore(dir_c).load_state()
            st_c.state = State.ESCALATED
            st_c.escalation = EscalationInfo(code="WT_ERR", reason="wt fail", paused_from_state=State.DESIGN_FROZEN)
            RunStore(dir_c).save_state(st_c)

            rc_res, out_res = _invoke_cli(
                ["resume", "--run", str(dir_c), "--detach", "--config", str(cfg_path)], env
            )
            self.assertEqual(rc_res, 0, out_res)
            self.assertTrue(out_res["queued"])
            self.assertEqual(out_res["blocking_reason"], "BLOCKED_UPSTREAM_ESCALATED")
            self.assertIsNone(out_res["resume_target_state"])
            st_c_after = RunStore(dir_c).load_state()
            self.assertEqual(st_c_after.queue_block_reason, "BLOCKED_UPSTREAM_ESCALATED")
            self.assertIsNone(st_c_after.resume_target_state)

    def test_worker_crash_triggers_fallback_relay_but_run_lock_error_does_not(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-crash-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                max_concurrent_runs=1,
            )
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")
            id_a, dir_a = _init_and_freeze("repo-a", "Crash A", design, cfg_path, env)

            # 1. Unexpected crash in run_until_pause must clear dispatched lease and trigger dispatch
            with (
                mock.patch("factory.cli.FactoryEngine.run_until_pause", side_effect=RuntimeError("boom")),
                mock.patch("factory.queue_relay.trigger_dispatch") as mock_fallback,
                self.assertRaises(RuntimeError),
            ):
                _invoke_cli(["run", "--run", str(dir_a), "--config", str(cfg_path)], env)
            mock_fallback.assert_called_once_with(config_path=cfg_path.resolve(), clear_run_id=id_a)

            # 2. SIGTERM (SystemExit 143) must also clear dispatched lease and trigger dispatch
            with (
                mock.patch.dict(os.environ, env),
                mock.patch("factory.cli.FactoryEngine.run_until_pause", side_effect=SystemExit(143)),
                mock.patch("factory.queue_relay.trigger_dispatch") as mock_sigterm,
            ):
                rc_term = cli.main(["run", "--run", str(dir_a), "--config", str(cfg_path)])
            self.assertEqual(rc_term, 143)
            mock_sigterm.assert_called_once_with(config_path=cfg_path.resolve(), clear_run_id=id_a)

            # 3. RunLockError (failed to acquire worker.lock) must NOT clear lease or trigger dispatch
            from factory.store import RunLockError

            with (
                mock.patch("factory.cli.FactoryEngine.run_until_pause", side_effect=RunLockError("locked")),
                mock.patch("factory.queue_relay.trigger_dispatch") as mock_fallback2,
            ):
                rc2, _ = _invoke_cli(["run", "--run", str(dir_a), "--config", str(cfg_path)], env)
            self.assertNotEqual(rc2, 0)
            mock_fallback2.assert_not_called()

    def test_fallback_trigger_dispatch_excludes_clear_run_id_and_dispatches_other(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-no-self-respawn-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                },
                max_concurrent_runs=1,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")
            id_a, dir_a = _init_and_freeze("repo-a", "Queued Crash A", design, cfg_path, env)
            id_b, dir_b = _init_and_freeze("repo-b", "Queued Other B", design, cfg_path, env)

            # Put both into QUEUED (A earlier than B) and mark A as dispatched with live PID
            st_a = RunStore(dir_a).load_state()
            st_a.state = State.QUEUED
            st_a.queued_at = "2026-12-29T00:01:00Z"
            RunStore(dir_a).save_state(st_a)
            st_b = RunStore(dir_b).load_state()
            st_b.state = State.QUEUED
            st_b.queued_at = "2026-12-29T00:02:00Z"
            RunStore(dir_b).save_state(st_b)

            qstore = QueueStore(queue_dir)
            from factory.queue_models import QueueRegistryEntry

            qstore.upsert_entry(
                QueueRegistryEntry(
                    run_id=id_a,
                    repo_name="repo-a",
                    run_dir=str(dir_a),
                    registered_at="2026-12-29T00:01:00Z",
                    dispatched_pid=os.getpid(),
                    dispatched_at="2026-12-29T00:01:01Z",
                )
            )
            spawned: list[str] = []

            def _fake_spawn(rdir: Path, _cfg: Path | None) -> tuple[int, Path]:
                spawned.append(rdir.name)
                return os.getpid(), rdir / "logs" / "worker.log"

            with (
                mock.patch.dict(os.environ, env),
                mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn),
            ):
                res = queue_relay.trigger_dispatch(config_path=cfg_path, clear_run_id=id_a)
            self.assertEqual([d["run_id"] for d in res["dispatched"]], [id_b])
            self.assertEqual(spawned, [id_b])
            self.assertIsNone(qstore.load_registry()[id_a].dispatched_pid)

    def test_ambiguous_upstream_blocks_dispatch_and_foreground_and_no_slot_starvation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-ambiguous-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                },
                max_concurrent_runs=1,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            # Create duplicate upstream run_id "dup-up": repo-a ESCALATED, repo-b MERGED (ordered last)
            for repo_name, repo_root, st_val in (
                ("repo-a", repo_a, State.ESCALATED),
                ("repo-b", repo_b, State.MERGED),
            ):
                intake_path = tmp_path / f"intake-{repo_name}.json"
                intake_path.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "run_id": "dup-up",
                            "title": f"Dup Up {repo_name}",
                            "target_repo": {"name": repo_name, "root": str(repo_root), "base_branch": "main"},
                            "design": {"spec_path": str(design), "frozen": True},
                        }
                    ),
                    encoding="utf-8",
                )
                rc, out = _invoke_cli(["init", "--intake", str(intake_path), "--config", str(cfg_path)], env)
                self.assertEqual(rc, 0, out)
                rdir = Path(out["run_dir"])
                st = RunStore(rdir).load_state()
                st.state = st_val
                RunStore(rdir).save_state(st)

            # Create downstream in repo-a depending on "dup-up"
            id_down, dir_down = _init_and_freeze("repo-a", "Downstream", design, cfg_path, env)
            st_down = RunStore(dir_down).load_state()
            st_down.state = State.QUEUED
            st_down.depends_on = ["dup-up"]
            st_down.queued_at = "2026-12-29T00:05:00Z"
            RunStore(dir_down).save_state(st_down)

            # Create duplicate QUEUED run_id "dup-q" in both repos (earlier queued_at) + legit QUEUED run in repo-b
            for repo_name, repo_root in (("repo-a", repo_a), ("repo-b", repo_b)):
                intake_q = tmp_path / f"intake-q-{repo_name}.json"
                intake_q.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "run_id": "dup-q",
                            "title": f"Dup Q {repo_name}",
                            "target_repo": {"name": repo_name, "root": str(repo_root), "base_branch": "main"},
                            "design": {"spec_path": str(design), "frozen": True},
                        }
                    ),
                    encoding="utf-8",
                )
                rc, out = _invoke_cli(["init", "--intake", str(intake_q), "--config", str(cfg_path)], env)
                self.assertEqual(rc, 0, out)
                rdir = Path(out["run_dir"])
                st = RunStore(rdir).load_state()
                st.state = State.QUEUED
                st.queued_at = "2026-12-29T00:01:00Z"
                RunStore(rdir).save_state(st)

            id_legit, dir_legit = _init_and_freeze("repo-b", "Legit B", design, cfg_path, env)
            st_legit = RunStore(dir_legit).load_state()
            st_legit.state = State.QUEUED
            st_legit.queued_at = "2026-12-29T00:03:00Z"
            RunStore(dir_legit).save_state(st_legit)

            from factory.queue_models import QueueValidationError

            spawned: list[str] = []

            def _fake_spawn(rdir: Path, _cfg: Path | None) -> tuple[int, Path]:
                spawned.append(rdir.name)
                return os.getpid(), rdir / "logs" / "worker.log"

            with (
                mock.patch.dict(os.environ, env),
                mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn),
            ):
                # 1. Foreground dependency check must reject ambiguous upstream even though repo-b copy is MERGED
                with self.assertRaises(QueueValidationError) as ctx:
                    queue_relay.assert_foreground_dependencies_satisfied(dir_down, st_down, config_path=cfg_path)
                self.assertEqual(ctx.exception.code, "AMBIGUOUS_DEPENDENCY")

                # 2. Queue status must mark downstream blocked by AMBIGUOUS_DEPENDENCY
                qstat = queue_relay.get_queue_status(config_path=cfg_path)
                down_item = next(q for q in qstat["queued"] if q["run_id"] == id_down)
                self.assertFalse(down_item["eligible"])
                self.assertEqual(down_item["blocking_reason"], "BLOCKED_UPSTREAM_ESCALATED")
                self.assertEqual(down_item["root_blockers"][0]["code"], "AMBIGUOUS_DEPENDENCY")

                # 3. Dispatch must NOT dispatch down or dup-q, and MUST dispatch legit (no slot starvation)
                disp = queue_relay.trigger_dispatch(config_path=cfg_path)
            self.assertEqual([d["run_id"] for d in disp["dispatched"]], [id_legit])
            self.assertEqual(spawned, [id_legit])

    def test_after_dir_preserves_registry_and_detects_ambiguity_without_dirty_writes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-after-dir-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            unreg_a, _ = _init_git_repo(tmp_path / "unreg-a")
            unreg_b, _ = _init_git_repo(tmp_path / "unreg-b")
            unreg_c, _ = _init_git_repo(tmp_path / "unreg-c")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                max_concurrent_runs=2,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            def _make_unreg_run(repo_root: Path, run_id: str, st_val: State) -> Path:
                intake_p = tmp_path / f"intake-{repo_root.name}-{run_id}.json"
                intake_p.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "run_id": run_id,
                            "title": f"Unreg {repo_root.name}",
                            "target_repo": {"name": repo_root.name, "root": str(repo_root), "base_branch": "main"},
                            "design": {"spec_path": str(design), "frozen": True},
                        }
                    ),
                    encoding="utf-8",
                )
                rc, out = _invoke_cli(["init", "--intake", str(intake_p), "--config", str(cfg_path)], env)
                self.assertEqual(rc, 0, out)
                rdir = Path(out["run_dir"])
                st = RunStore(rdir).load_state()
                st.state = st_val
                RunStore(rdir).save_state(st)
                return rdir

            dir_a = _make_unreg_run(unreg_a, "dup-path-up", State.ESCALATED)
            dir_b = _make_unreg_run(unreg_b, "dup-path-up", State.MERGED)
            dir_c = _make_unreg_run(unreg_c, "clean-unreg-up", State.MERGED)

            qstore = QueueStore(queue_dir)
            from factory.queue_models import QueueRegistryEntry, QueueValidationError

            qstore.upsert_entry(
                QueueRegistryEntry(
                    run_id="dup-path-up",
                    repo_name="unreg-a",
                    run_dir=str(dir_a.resolve()),
                    registered_at="2026-12-29T00:01:00Z",
                    dispatched_pid=os.getpid(),
                    dispatched_at="2026-12-29T00:01:01Z",
                )
            )
            # Ensure dir_c is not yet in registry
            reg_before = qstore.load_registry()
            reg_before.pop("clean-unreg-up", None)
            qstore.save_registry(reg_before)

            id_target, dir_target = _init_and_freeze("repo-a", "Target", design, cfg_path, env)

            with mock.patch.dict(os.environ, env):
                # 1. Passing dir_b with same run_id as registered dir_a must raise AMBIGUOUS_DEPENDENCY
                #    and MUST NOT overwrite dir_a or its dispatched_pid in registry.json
                with self.assertRaises(QueueValidationError) as ctx:
                    queue_relay.register_and_validate_dependencies(
                        id_target, "repo-a", dir_target, [], [str(dir_b)], config_path=cfg_path
                    )
                self.assertEqual(ctx.exception.code, "AMBIGUOUS_DEPENDENCY")
                reg_after_amb = qstore.load_registry()
                self.assertEqual(reg_after_amb["dup-path-up"].run_dir, str(dir_a.resolve()))
                self.assertEqual(reg_after_amb["dup-path-up"].dispatched_pid, os.getpid())

                # 2. Validation failure (self-dep alongside valid dir_c) must NOT leave dirty write of dir_c
                with self.assertRaises(QueueValidationError) as ctx_self:
                    queue_relay.register_and_validate_dependencies(
                        id_target, "repo-a", dir_target, [], [str(dir_c), id_target], config_path=cfg_path
                    )
                self.assertEqual(ctx_self.exception.code, "CYCLIC_DEPENDENCY")
                self.assertNotIn("clean-unreg-up", qstore.load_registry())

                # 3. Valid unregistered dir_c passes validation and gets registered
                deps = queue_relay.register_and_validate_dependencies(
                    id_target, "repo-a", dir_target, [], [str(dir_c)], config_path=cfg_path
                )
                self.assertEqual(deps, ["clean-unreg-up"])
                self.assertIn("clean-unreg-up", qstore.load_registry())

    def test_resume_and_direct_recovery_respect_unregistered_repo_weight_and_group(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-unreg-res-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            unreg_heavy, _ = _init_git_repo(tmp_path / "unreg-heavy")
            (unreg_heavy / ".factory").mkdir(parents=True, exist_ok=True)
            (unreg_heavy / ".factory" / "repo.json").write_text(
                json.dumps({"queue": {"weight": 5, "concurrency_group": "heavy"}}),
                encoding="utf-8",
            )
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main", "queue": {"weight": 1, "concurrency_group": "heavy"}}},
                max_concurrent_runs=4,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            id_a, dir_a = _init_and_freeze("repo-a", "Active A", design, cfg_path, env)
            st_a = RunStore(dir_a).load_state()
            st_a.state = State.IMPLEMENTING
            RunStore(dir_a).save_state(st_a)
            qstore = QueueStore(queue_dir)
            from factory.queue_models import QueueRegistryEntry, QueueValidationError

            qstore.upsert_entry(
                QueueRegistryEntry(
                    run_id=id_a,
                    repo_name="repo-a",
                    run_dir=str(dir_a.resolve()),
                    registered_at="2026-12-29T00:01:00Z",
                    dispatched_pid=os.getpid(),
                    dispatched_at="2026-12-29T00:01:01Z",
                )
            )

            # Create escalated run in unregistered heavy repo
            rc_u, out_u = _invoke_cli(
                ["init", "--repo", str(unreg_heavy), "--title", "Heavy Unreg", "--design-file", str(design), "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc_u, 0, out_u)
            dir_u = Path(out_u["run_dir"])
            self.assertEqual(_invoke_cli(["freeze", "--run", str(dir_u), "--config", str(cfg_path)], env)[0], 0)
            paused_st = RunStore(dir_u).load_state()
            paused_st.state = State.ESCALATED
            RunStore(dir_u).save_state(paused_st)
            resumed_st = RunStore(dir_u).load_state()
            resumed_st.state = State.IMPLEMENTING

            with (
                mock.patch.dict(os.environ, env),
                mock.patch("factory.queue_relay.spawn_detached_worker") as mock_spawn,
            ):
                res = queue_relay.handle_resume_dispatch(paused_st, resumed_st, dir_u, config_path=cfg_path)
            self.assertTrue(res["queued"])
            self.assertEqual(res["blocking_reason"], "CONCURRENCY_GROUP_BUSY")
            mock_spawn.assert_not_called()

            # Direct recovery via enqueue_and_dispatch on IMPLEMENTING run in unregistered heavy repo
            st_u_impl = RunStore(dir_u).load_state()
            st_u_impl.state = State.IMPLEMENTING
            RunStore(dir_u).save_state(st_u_impl)
            with (
                mock.patch.dict(os.environ, env),
                mock.patch("factory.queue_relay.spawn_detached_worker") as mock_spawn2,
                self.assertRaises(QueueValidationError) as ctx_rec,
            ):
                queue_relay.enqueue_and_dispatch([dir_u], after_refs=[], config_path=cfg_path, single_mode=True)
            self.assertEqual(ctx_rec.exception.code, "CONCURRENCY_GROUP_BUSY")
            mock_spawn2.assert_not_called()

    def test_resume_design_frozen_retains_slot_occupancy_against_same_repo_enqueue(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-df-slot-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main", "queue": {"max_concurrent_runs_per_repo": 1}}},
                max_concurrent_runs=2,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            id_a, dir_a = _init_and_freeze("repo-a", "Run A", design, cfg_path, env)
            _id_b, dir_b = _init_and_freeze("repo-a", "Run B", design, cfg_path, env)

            paused_a = RunStore(dir_a).load_state()
            paused_a.state = State.ESCALATED
            RunStore(dir_a).save_state(paused_a)
            resumed_a = RunStore(dir_a).load_state()
            resumed_a.state = State.DESIGN_FROZEN

            spawned: list[str] = []

            def _fake_spawn(rdir: Path, _cfg: Path | None) -> tuple[int, Path]:
                spawned.append(rdir.name)
                return os.getpid(), rdir / "logs" / "worker.log"

            with (
                mock.patch.dict(os.environ, env),
                mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn),
            ):
                res_a = queue_relay.handle_resume_dispatch(paused_a, resumed_a, dir_a, config_path=cfg_path)
                self.assertFalse(res_a["queued"])
                self.assertEqual(res_a["state"], State.DESIGN_FROZEN.value)
                res_b = queue_relay.enqueue_and_dispatch([dir_b], after_refs=[], config_path=cfg_path, single_mode=True)
            self.assertTrue(res_b["queued"])
            self.assertEqual(res_b["blocking_reason"], "REPO_BUSY")
            self.assertEqual(spawned, [id_a])

    def test_init_with_unregistered_repo_path_after_persists_dependency(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-init-path-after-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            unreg_up, _ = _init_git_repo(tmp_path / "unreg-up")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                max_concurrent_runs=2,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}

            rc_up, out_up = _invoke_cli(
                ["init", "--repo", str(unreg_up), "--title", "Upstream Unreg", "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc_up, 0, out_up)
            up_id = str(out_up["run_id"])
            up_dir = Path(str(out_up["run_dir"]))

            qstore = QueueStore(queue_dir)
            self.assertNotIn(up_id, qstore.load_registry())

            rc_down, out_down = _invoke_cli(
                [
                    "init",
                    "--repo",
                    "repo-a",
                    "--title",
                    "Downstream After Path",
                    "--after",
                    str(up_dir),
                    "--config",
                    str(cfg_path),
                ],
                env,
            )
            self.assertEqual(rc_down, 0, out_down)
            self.assertTrue(out_down["ok"])
            self.assertEqual(out_down["depends_on"], [up_id])

            down_id = str(out_down["run_id"])
            down_dir = Path(str(out_down["run_dir"]))
            self.assertEqual(RunStore(down_dir).load_state().depends_on, [up_id])
            reg = qstore.load_registry()
            self.assertIn(up_id, reg)
            self.assertEqual(reg[up_id].run_dir, str(up_dir.resolve()))
            self.assertIn(down_id, reg)
            self.assertEqual(reg[down_id].run_dir, str(down_dir.resolve()))

    def test_foreground_run_after_rejects_unfrozen_and_paused_without_mutating_deps(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-fg-after-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                max_concurrent_runs=2,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            up_id, up_dir = _init_and_freeze("repo-a", "Merged Up", design, cfg_path, env)
            st_up = RunStore(up_dir).load_state()
            st_up.state = State.MERGED
            RunStore(up_dir).save_state(st_up)

            # 1. Unfrozen DESIGNING run must fail with DESIGN_NOT_FROZEN and not persist depends_on/registry
            rc_i, out_i = _invoke_cli(
                ["init", "--repo", "repo-a", "--title", "Unfrozen", "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc_i, 0, out_i)
            unfrozen_id, unfrozen_dir = str(out_i["run_id"]), Path(str(out_i["run_dir"]))
            rc_fg1, out_fg1 = _invoke_cli(
                ["run", "--run", str(unfrozen_dir), "--after", up_id, "--config", str(cfg_path)],
                env,
            )
            self.assertNotEqual(rc_fg1, 0)
            self.assertEqual(out_fg1["error_code"], "DESIGN_NOT_FROZEN")
            self.assertEqual(RunStore(unfrozen_dir).load_state().depends_on, [])
            self.assertEqual(RunStore(unfrozen_dir).load_intake().depends_on, [])
            self.assertNotIn(unfrozen_id, QueueStore(queue_dir).load_registry())

            # 2. Paused ESCALATED run must fail with INVALID_STATE and not persist depends_on
            _paused_id, paused_dir = _init_and_freeze("repo-a", "Paused", design, cfg_path, env)
            st_p = RunStore(paused_dir).load_state()
            st_p.state = State.ESCALATED
            RunStore(paused_dir).save_state(st_p)
            rc_fg2, out_fg2 = _invoke_cli(
                ["run", "--run", str(paused_dir), "--after", up_id, "--config", str(cfg_path)],
                env,
            )
            self.assertNotEqual(rc_fg2, 0)
            self.assertEqual(out_fg2["error_code"], "INVALID_STATE")
            self.assertEqual(RunStore(paused_dir).load_state().depends_on, [])
            self.assertEqual(RunStore(paused_dir).load_intake().depends_on, [])

    def test_dispatch_locked_respects_live_supervisor_without_double_launch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-live-sup-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                },
                max_concurrent_runs=1,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            _id_a, dir_a = _init_and_freeze("repo-a", "Live Sup A", design, cfg_path, env)
            _id_b, dir_b = _init_and_freeze("repo-b", "Queued B", design, cfg_path, env)
            for rdir in (dir_a, dir_b):
                st = RunStore(rdir).load_state()
                st.state = State.QUEUED
                st.queued_at = "2026-12-29T01:00:00Z"
                RunStore(rdir).save_state(st)

            spawned: list[str] = []

            def _fake_live_sup(pid_file: Path, *, run_dir: Path | None = None) -> int | None:
                del run_dir
                return 99999 if pid_file.parent.resolve() == dir_a.resolve() else None

            with (
                mock.patch.dict(os.environ, env),
                mock.patch("factory.watchdog.live_factory_pid_from_file", side_effect=_fake_live_sup),
                mock.patch(
                    "factory.queue_relay.spawn_detached_worker",
                    side_effect=lambda rdir, _cfg: (spawned.append(rdir.name) or (os.getpid(), rdir / "logs" / "w.log")),
                ),
            ):
                res = queue_relay.trigger_dispatch(config_path=cfg_path)
            self.assertEqual(res["dispatched"], [])
            self.assertEqual(spawned, [])
            self.assertEqual(res["running_count"], 1)

    def test_enqueue_and_resume_acquire_worker_lock_preventing_concurrent_abort_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-wlock-abort-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                max_concurrent_runs=2,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            # 1. enqueue_and_dispatch must re-check state inside worker.lock so concurrent abort is not overwritten
            _id_a, dir_a = _init_and_freeze("repo-a", "Abort Race Enqueue", design, cfg_path, env)
            store_a = RunStore(dir_a)
            orig_persist = queue_relay._persist_pending_after

            def _persist_then_abort(qs: QueueStore, pending: object) -> None:
                orig_persist(qs, pending)
                st = store_a.load_state()
                if st.state == State.DESIGN_FROZEN:
                    st.state = State.ABORTED
                    st.updated_at = "2026-12-29T02:00:00Z"
                    store_a.save_state(st)

            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(queue_relay, "_persist_pending_after", _persist_then_abort),
                self.assertRaises(QueueValidationError) as ctx_enq,
            ):
                queue_relay.enqueue_and_dispatch([dir_a], after_refs=[], config_path=cfg_path, single_mode=True)
            self.assertEqual(ctx_enq.exception.code, "CONCURRENT_STATE_CHANGE")
            self.assertEqual(store_a.load_state().state, State.ABORTED)

            # 2. handle_resume_dispatch must re-check state inside worker.lock so concurrent abort is not overwritten
            _id_b, dir_b = _init_and_freeze("repo-a", "Abort Race Resume", design, cfg_path, env)
            store_b = RunStore(dir_b)
            paused_b = store_b.load_state()
            paused_b.state = State.ESCALATED
            store_b.save_state(paused_b)
            resumed_b = store_b.load_state()
            resumed_b.state = State.IMPLEMENTING
            orig_discover = QueueStore.discover_runs

            def _discover_then_abort_b(self_qs: QueueStore, *args: object, **kwargs: object):
                res = orig_discover(self_qs, *args, **kwargs)
                st = store_b.load_state()
                if st.state == State.ESCALATED:
                    st.state = State.ABORTED
                    st.updated_at = "2026-12-29T02:05:00Z"
                    store_b.save_state(st)
                return res

            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(QueueStore, "discover_runs", _discover_then_abort_b),
                self.assertRaises(QueueValidationError) as ctx_res,
            ):
                queue_relay.handle_resume_dispatch(paused_b, resumed_b, dir_b, config_path=cfg_path)
            self.assertEqual(ctx_res.exception.code, "CONCURRENT_STATE_CHANGE")
            self.assertEqual(store_b.load_state().state, State.ABORTED)

    def test_handle_resume_dispatch_rolls_back_paused_state_on_spawn_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-spawn-rb-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                max_concurrent_runs=2,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            _id_a, dir_a = _init_and_freeze("repo-a", "Spawn Fail", design, cfg_path, env)
            store_a = RunStore(dir_a)
            paused_a = store_a.load_state()
            paused_a.state = State.ESCALATED
            store_a.save_state(paused_a)
            resumed_a = store_a.load_state()
            resumed_a.state = State.IMPLEMENTING

            with (
                mock.patch.dict(os.environ, env),
                mock.patch(
                    "factory.queue_relay.spawn_detached_worker",
                    side_effect=QueueValidationError("spawn failed", code="DETACH_FAILED"),
                ),
                self.assertRaises(QueueValidationError) as ctx,
            ):
                queue_relay.handle_resume_dispatch(paused_a, resumed_a, dir_a, config_path=cfg_path)
            self.assertEqual(ctx.exception.code, "DETACH_FAILED")
            self.assertEqual(store_a.load_state().state, State.ESCALATED)

    def test_freeze_with_after_validates_design_sections_before_persisting_deps(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-freeze-h2-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                max_concurrent_runs=2,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            valid_design = tmp_path / "valid.md"
            valid_design.write_text(_VALID_DESIGN_MD, encoding="utf-8")
            bad_design = tmp_path / "bad.md"
            bad_design.write_text("# Design\nNo required H2 sections here.\n", encoding="utf-8")

            up_id, _up_dir = _init_and_freeze("repo-a", "Upstream", valid_design, cfg_path, env)
            rc_i, out_i = _invoke_cli(
                ["init", "--repo", "repo-a", "--title", "Downstream", "--config", str(cfg_path)],
                env,
            )
            self.assertEqual(rc_i, 0, out_i)
            down_id, down_dir = str(out_i["run_id"]), Path(str(out_i["run_dir"]))

            rc_f, out_f = _invoke_cli(
                [
                    "freeze",
                    "--run",
                    str(down_dir),
                    "--design-file",
                    str(bad_design),
                    "--after",
                    up_id,
                    "--config",
                    str(cfg_path),
                ],
                env,
            )
            self.assertNotEqual(rc_f, 0, out_f)
            self.assertEqual(RunStore(down_dir).load_state().depends_on, [])
            self.assertEqual(RunStore(down_dir).load_intake().depends_on, [])
            self.assertNotIn(down_id, QueueStore(queue_dir).load_registry())

    def test_watchdog_cli_triggers_queue_dispatch_after_escalating_dead_run(self) -> None:
        from factory import cli as factory_cli
        from factory.queue_models import QueueRegistryEntry

        with tempfile.TemporaryDirectory(prefix="sf-q-wd-relay-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                max_concurrent_runs=1,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            dead_id, dead_dir = _init_and_freeze("repo-a", "Dead Run", design, cfg_path, env)
            queued_id, queued_dir = _init_and_freeze("repo-a", "Queued Run", design, cfg_path, env)

            st_dead = RunStore(dead_dir).load_state()
            st_dead.state = State.IMPLEMENTING
            RunStore(dead_dir).save_state(st_dead)
            st_q = RunStore(queued_dir).load_state()
            st_q.state = State.QUEUED
            st_q.queued_at = "2026-12-29T01:00:00Z"
            RunStore(queued_dir).save_state(st_q)

            qstore = QueueStore(queue_dir)
            qstore.upsert_entry(
                QueueRegistryEntry(
                    run_id=dead_id,
                    repo_name="repo-a",
                    run_dir=str(dead_dir),
                    registered_at="2026-12-29T00:50:00Z",
                    dispatched_pid=999993,
                )
            )
            spawned: list[str] = []

            with (
                mock.patch.dict(os.environ, env),
                mock.patch("factory.reporting.send_desktop_notification"),
                mock.patch(
                    "factory.queue_relay.spawn_detached_worker",
                    side_effect=lambda rdir, _cfg: (spawned.append(rdir.name) or (os.getpid(), rdir / "logs" / "w.log")),
                ),
            ):
                rc = factory_cli.main(["watchdog", "--repo", "repo-a", "--config", str(cfg_path)])
            self.assertEqual(rc, 0)
            self.assertEqual(RunStore(dead_dir).load_state().state, State.ESCALATED)
            self.assertIsNone(qstore.load_registry()[dead_id].dispatched_pid)
            self.assertEqual(spawned, [queued_id])

    def test_trigger_dispatch_clear_run_id_skips_live_supervisor_for_exiting_run(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-exit-sup-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                max_concurrent_runs=1,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            id_a, dir_a = _init_and_freeze("repo-a", "Exiting A", design, cfg_path, env)
            id_b, dir_b = _init_and_freeze("repo-a", "Queued B", design, cfg_path, env)
            st_a = RunStore(dir_a).load_state()
            st_a.state = State.IMPLEMENTING
            RunStore(dir_a).save_state(st_a)
            st_b = RunStore(dir_b).load_state()
            st_b.state = State.QUEUED
            st_b.queued_at = "2026-12-29T01:00:00Z"
            RunStore(dir_b).save_state(st_b)

            spawned: list[str] = []

            def _fake_live_sup(pid_file: Path, *, run_dir: Path | None = None) -> int | None:
                del run_dir
                return 88888 if pid_file.parent.resolve() == dir_a.resolve() else None

            with (
                mock.patch.dict(os.environ, env),
                mock.patch("factory.watchdog.live_factory_pid_from_file", side_effect=_fake_live_sup),
                mock.patch(
                    "factory.queue_relay.spawn_detached_worker",
                    side_effect=lambda rdir, _cfg: (spawned.append(rdir.name) or (os.getpid(), rdir / "logs" / "w.log")),
                ),
            ):
                res = queue_relay.trigger_dispatch(config_path=cfg_path, clear_run_id=id_a)
            self.assertEqual(spawned, [id_b])
            self.assertEqual([d["run_id"] for d in res["dispatched"]], [id_b])

    def test_dispatch_locked_isolates_single_spawn_failure_and_continues(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-spawn-iso-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                },
                max_concurrent_runs=2,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            id_a, dir_a = _init_and_freeze("repo-a", "Fail A", design, cfg_path, env)
            id_b, dir_b = _init_and_freeze("repo-b", "Ok B", design, cfg_path, env)
            for idx, rdir in enumerate((dir_a, dir_b)):
                st = RunStore(rdir).load_state()
                st.state = State.QUEUED
                st.queued_at = f"2026-12-29T01:0{idx}:00Z"
                RunStore(rdir).save_state(st)

            def _flaky_spawn(rdir: Path, _cfg: Path | None) -> tuple[int, Path]:
                if rdir.resolve() == dir_a.resolve():
                    raise QueueValidationError("detach failed", code="DETACH_FAILED")
                return os.getpid(), rdir / "logs" / "w.log"

            with (
                mock.patch.dict(os.environ, env),
                mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_flaky_spawn),
            ):
                res = queue_relay.trigger_dispatch(config_path=cfg_path)
            self.assertEqual([d["run_id"] for d in res["dispatched"]], [id_b])
            self.assertTrue((dir_a / "logs" / "relay-error.log").is_file())
            self.assertNotIn(id_a, [d["run_id"] for d in res["dispatched"]])

    def test_resume_direct_recovery_and_status_respect_live_supervisor(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-sup-cap-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                },
                max_concurrent_runs=1,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            id_a, dir_a = _init_and_freeze("repo-a", "Live Sup A", design, cfg_path, env)
            st_a = RunStore(dir_a).load_state()
            st_a.state = State.IMPLEMENTING
            RunStore(dir_a).save_state(st_a)

            _id_b, dir_b = _init_and_freeze("repo-b", "Paused B", design, cfg_path, env)
            store_b = RunStore(dir_b)
            paused_b = store_b.load_state()
            paused_b.state = State.ESCALATED
            store_b.save_state(paused_b)
            resumed_b = store_b.load_state()
            resumed_b.state = State.IMPLEMENTING

            _id_c, dir_c = _init_and_freeze("repo-b", "Direct C", design, cfg_path, env)
            st_c = RunStore(dir_c).load_state()
            st_c.state = State.IMPLEMENTING
            RunStore(dir_c).save_state(st_c)

            def _fake_live_sup(pid_file: Path, *, run_dir: Path | None = None) -> int | None:
                del run_dir
                return 77777 if pid_file.parent.resolve() == dir_a.resolve() else None

            with (
                mock.patch.dict(os.environ, env),
                mock.patch("factory.watchdog.live_factory_pid_from_file", side_effect=_fake_live_sup),
            ):
                qstatus = queue_relay.get_queue_status(config_path=cfg_path)
                self.assertEqual(qstatus["running_count"], 1)
                self.assertEqual([r["run_id"] for r in qstatus["running"]], [id_a])

                res_b = queue_relay.handle_resume_dispatch(paused_b, resumed_b, dir_b, config_path=cfg_path)
                self.assertTrue(res_b["queued"])
                self.assertEqual(res_b["blocking_reason"], "CONCURRENCY_LIMIT")

                with self.assertRaises(QueueValidationError) as ctx_c:
                    queue_relay.enqueue_and_dispatch([dir_c], after_refs=[], config_path=cfg_path, single_mode=True)
                self.assertEqual(ctx_c.exception.code, "CONCURRENCY_LIMIT")

    def test_enqueue_and_resume_park_clean_stale_pid_files_preventing_watchdog_false_escalation(self) -> None:
        from factory import watchdog

        with tempfile.TemporaryDirectory(prefix="sf-q-stale-pid-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                max_concurrent_runs=1,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            up_id, _up_dir = _init_and_freeze("repo-a", "Blocker Up", design, cfg_path, env)
            _id_e, dir_e = _init_and_freeze("repo-a", "Enqueue Stale", design, cfg_path, env)
            _id_r, dir_r = _init_and_freeze("repo-a", "Resume Stale", design, cfg_path, env)

            for rdir in (dir_e, dir_r):
                (rdir / watchdog.WORKER_PID_FILE).write_text("999994\n", encoding="utf-8")
                (rdir / watchdog.SUPERVISOR_PID_FILE).write_text("999995\n", encoding="utf-8")

            store_r = RunStore(dir_r)
            paused_r = store_r.load_state()
            paused_r.state = State.ESCALATED
            paused_r.depends_on = [up_id]
            store_r.save_state(paused_r)
            resumed_r = store_r.load_state()
            resumed_r.state = State.IMPLEMENTING

            with mock.patch.dict(os.environ, env):
                res_e = queue_relay.enqueue_and_dispatch([dir_e], after_refs=[up_id], config_path=cfg_path, single_mode=True)
                self.assertTrue(res_e["queued"])
                res_r = queue_relay.handle_resume_dispatch(paused_r, resumed_r, dir_r, config_path=cfg_path)
                self.assertTrue(res_r["queued"])

                for rdir in (dir_e, dir_r):
                    self.assertFalse((rdir / watchdog.WORKER_PID_FILE).exists())
                    self.assertFalse((rdir / watchdog.SUPERVISOR_PID_FILE).exists())

                wd = watchdog.run_watchdog(repo="repo-a", config_path=cfg_path, dry_run=True)
                self.assertEqual(wd["escalated"], [])

    def test_single_mode_enqueue_reraises_spawn_failure_instead_of_silently_queuing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-single-spawn-err-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {"root": str(repo_a), "base_branch": "main"},
                    "repo-b": {"root": str(repo_b), "base_branch": "main"},
                },
                max_concurrent_runs=2,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            _id_a, dir_a = _init_and_freeze("repo-a", "Spawn Fail Validation", design, cfg_path, env)
            _id_b, dir_b = _init_and_freeze("repo-b", "Spawn Fail OS", design, cfg_path, env)

            with (
                mock.patch.dict(os.environ, env),
                mock.patch(
                    "factory.queue_relay.spawn_detached_worker",
                    side_effect=QueueValidationError("detach failed", code="DETACH_FAILED"),
                ),
                self.assertRaises(QueueValidationError) as ctx_a,
            ):
                queue_relay.enqueue_and_dispatch([dir_a], after_refs=[], config_path=cfg_path, single_mode=True)
            self.assertEqual(ctx_a.exception.code, "DETACH_FAILED")
            self.assertTrue((dir_a / "logs" / "relay-error.log").is_file())

            with (
                mock.patch.dict(os.environ, env),
                mock.patch(
                    "factory.queue_relay.spawn_detached_worker",
                    side_effect=OSError("exec failed"),
                ),
                self.assertRaises(OSError) as ctx_b,
            ):
                queue_relay.enqueue_and_dispatch([dir_b], after_refs=[], config_path=cfg_path, single_mode=True)
            self.assertIn("exec failed", str(ctx_b.exception))
            self.assertTrue((dir_b / "logs" / "relay-error.log").is_file())

    def test_unregistered_repo_colliding_with_registered_name_uses_actual_root_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-name-collide-") as tmp:
            tmp_path = Path(tmp)
            reg_demo, _ = _init_git_repo(tmp_path / "registered" / "demo")
            heavy_peer, _ = _init_git_repo(tmp_path / "heavy-peer")
            unreg_demo, _ = _init_git_repo(tmp_path / "unregistered" / "demo")

            (unreg_demo / ".factory").mkdir(parents=True, exist_ok=True)
            (unreg_demo / ".factory" / "repo.json").write_text(
                json.dumps({"queue": {"weight": 5, "concurrency_group": "heavy"}}),
                encoding="utf-8",
            )

            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "demo": {"root": str(reg_demo), "base_branch": "main"},
                    "heavy-peer": {
                        "root": str(heavy_peer),
                        "base_branch": "main",
                        "queue": {"weight": 1, "concurrency_group": "heavy"},
                    },
                },
                max_concurrent_runs=4,
            )
            queue_dir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(queue_dir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            # Running peer occupying concurrency_group="heavy"
            peer_id, peer_dir = _init_and_freeze("heavy-peer", "Running Heavy Peer", design, cfg_path, env)
            st_peer = RunStore(peer_dir).load_state()
            st_peer.state = State.IMPLEMENTING
            RunStore(peer_dir).save_state(st_peer)
            from factory.queue_models import QueueRegistryEntry

            QueueStore(queue_dir).upsert_entry(
                QueueRegistryEntry(
                    run_id=peer_id,
                    repo_name="heavy-peer",
                    run_dir=str(peer_dir.resolve()),
                    registered_at="2026-12-29T00:01:00Z",
                    dispatched_pid=os.getpid(),
                    dispatched_at="2026-12-29T00:01:01Z",
                )
            )

            # Initialize unregistered repo with same basename "demo"
            rc_u, out_u = _invoke_cli(
                [
                    "init",
                    "--repo",
                    str(unreg_demo),
                    "--title",
                    "Unreg Colliding Demo",
                    "--summary",
                    "Unregistered demo repo with heavy weight",
                    "--ac",
                    "Must use actual root config",
                    "--design",
                    str(design),
                    "--config",
                    str(cfg_path),
                ],
                env,
            )
            self.assertEqual(rc_u, 0, out_u)
            dir_u = Path(out_u["run_dir"])
            self.assertEqual(_invoke_cli(["freeze", "--run", str(dir_u), "--config", str(cfg_path)], env)[0], 0)

            with (
                mock.patch.dict(os.environ, env),
                mock.patch("factory.queue_relay.spawn_detached_worker") as mock_spawn,
            ):
                # 1. Enqueue must NOT dispatch; must block on CONCURRENCY_GROUP_BUSY
                res_enq = queue_relay.enqueue_and_dispatch(
                    [dir_u], after_refs=[], config_path=cfg_path, single_mode=True
                )
                self.assertTrue(res_enq["queued"])
                self.assertEqual(res_enq["blocking_reason"], "CONCURRENCY_GROUP_BUSY")
                mock_spawn.assert_not_called()

                # 2. Queue status must reflect unregistered repo's actual weight=5 & group="heavy"
                qstatus = queue_relay.get_queue_status(config_path=cfg_path)
                queued_entry = next(q for q in qstatus["queued"] if q["run_id"] == out_u["run_id"])
                self.assertEqual(queued_entry["weight"], 5)
                self.assertEqual(queued_entry["concurrency_group"], "heavy")
                self.assertEqual(queued_entry["blocking_reason"], "CONCURRENCY_GROUP_BUSY")
                self.assertEqual(queued_entry["blocking_runs"], [peer_id])

                # 3. handle_resume_dispatch must also resolve unregistered repo's actual resources
                paused_st = RunStore(dir_u).load_state()
                paused_st.state = State.ESCALATED
                RunStore(dir_u).save_state(paused_st)
                resumed_st = RunStore(dir_u).load_state()
                resumed_st.state = State.IMPLEMENTING
                res_resume = queue_relay.handle_resume_dispatch(
                    paused_st, resumed_st, dir_u, config_path=cfg_path
                )
                self.assertTrue(res_resume["queued"])
                self.assertEqual(res_resume["blocking_reason"], "CONCURRENCY_GROUP_BUSY")
                mock_spawn.assert_not_called()

                # 4. Direct recovery via enqueue_and_dispatch on IMPLEMENTING must reject with CONCURRENCY_GROUP_BUSY
                st_u_impl = RunStore(dir_u).load_state()
                st_u_impl.state = State.IMPLEMENTING
                RunStore(dir_u).save_state(st_u_impl)
                with self.assertRaises(QueueValidationError) as ctx_rec:
                    queue_relay.enqueue_and_dispatch(
                        [dir_u], after_refs=[], config_path=cfg_path, single_mode=True
                    )
                self.assertEqual(ctx_rec.exception.code, "CONCURRENCY_GROUP_BUSY")
                mock_spawn.assert_not_called()

    def test_same_repo_two_concurrent_third_queued_and_cross_repo_fills_slots(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-bplus-2per-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            cfg_path = tmp_path / "repos.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {"queue": {"state_dir": str(tmp_path / "queue-state")}},
                        "repos": {
                            "repo-a": {"root": str(repo_a), "base_branch": "main"},
                            "repo-b": {"root": str(repo_b), "base_branch": "main"},
                        },
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            a1_id, a1_dir = _init_and_freeze("repo-a", "A1", design, cfg_path, env)
            a2_id, a2_dir = _init_and_freeze("repo-a", "A2", design, cfg_path, env)
            a3_id, a3_dir = _init_and_freeze("repo-a", "A3", design, cfg_path, env)
            b1_id, b1_dir = _init_and_freeze("repo-b", "B1", design, cfg_path, env)
            b2_id, b2_dir = _init_and_freeze("repo-b", "B2", design, cfg_path, env)

            spawned_procs: list[subprocess.Popen[str]] = []

            def _fake_spawn(run_dir: Path, _cfg: Path | None) -> tuple[int, Path]:
                proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    start_new_session=True,
                )
                spawned_procs.append(proc)
                log_path = run_dir / "logs" / "worker.log"
                log_path.parent.mkdir(parents=True, exist_ok=True)
                return proc.pid, log_path

            try:
                with mock.patch("factory.queue_relay.spawn_detached_worker", side_effect=_fake_spawn):
                    rc, out = _invoke_cli(
                        [
                            "queue",
                            "enqueue",
                            "--run",
                            str(a1_dir),
                            "--run",
                            str(a2_dir),
                            "--run",
                            str(a3_dir),
                            "--run",
                            str(b1_dir),
                            "--run",
                            str(b2_dir),
                            "--config",
                            str(cfg_path),
                        ],
                        env,
                    )
                self.assertEqual(rc, 0, out)
                dispatched_ids = [d["run_id"] for d in out["dispatched"]]
                self.assertEqual(len(dispatched_ids), 4)
                dispatched_a = [rid for rid in dispatched_ids if rid in {a1_id, a2_id, a3_id}]
                dispatched_b = [rid for rid in dispatched_ids if rid in {b1_id, b2_id}]
                self.assertEqual(len(dispatched_a), 2)
                self.assertEqual(set(dispatched_b), {b1_id, b2_id})
                queued_a = next(rid for rid in (a1_id, a2_id, a3_id) if rid not in dispatched_a)

                rc_st, qst = _invoke_cli(["queue", "status", "--config", str(cfg_path)], env)
                self.assertEqual(rc_st, 0, qst)
                self.assertEqual(qst["max_concurrent_runs"], 6)
                self.assertEqual(qst["max_concurrent_runs_per_repo"], 2)
                self.assertEqual(qst["max_concurrent_verifications"], 2)
                self.assertEqual(qst["pre_verify_merge_wait_sec"], 60)
                self.assertEqual(qst["running_count"], 4)
                self.assertEqual(qst["queued_count"], 1)
                q_item = qst["queued"][0]
                self.assertEqual(q_item["run_id"], queued_a)
                self.assertEqual(q_item["blocking_reason"], "REPO_BUSY")
                self.assertEqual(set(q_item["blocking_runs"]), set(dispatched_a))
                self.assertIn("repo_usage", qst)
                self.assertEqual(len(qst["repo_usage"]), 2)
                self.assertIn("phase_resources", qst)
                self.assertEqual(qst["phase_resources"]["verify_limit"], 2)
            finally:
                for p in spawned_procs:
                    if p.poll() is None:
                        p.kill()
                    p.wait(timeout=5)

    def test_manual_foreground_run_enforces_capacity_and_supervised_worker_not_double_counted(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-fg-rf2-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                max_concurrent_runs=4,
            )
            qdir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(qdir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            a1_id, a1_dir = _init_and_freeze("repo-a", "Active A1", design, cfg_path, env)
            a2_id, a2_dir = _init_and_freeze("repo-a", "Active A2", design, cfg_path, env)
            _a3_id, a3_dir = _init_and_freeze("repo-a", "Manual A3", design, cfg_path, env)

            sleepers: list[subprocess.Popen[str]] = []
            try:
                qstore = QueueStore(qdir)
                from factory.queue_models import QueueRegistryEntry

                for rid, rdir in ((a1_id, a1_dir), (a2_id, a2_dir)):
                    st = RunStore(rdir).load_state()
                    st.state = State.IMPLEMENTING
                    RunStore(rdir).save_state(st)
                    proc = subprocess.Popen(
                        [sys.executable, "-c", "import time; time.sleep(30)"],
                        start_new_session=True,
                    )
                    sleepers.append(proc)
                    qstore.upsert_entry(
                        QueueRegistryEntry(
                            run_id=rid,
                            repo_name="repo-a",
                            run_dir=str(rdir.resolve()),
                            registered_at="2026-12-29T01:00:00Z",
                            dispatched_pid=proc.pid,
                            dispatched_at="2026-12-29T01:00:01Z",
                        )
                    )

                # Manual foreground run must fail closed with REPO_BUSY when 2 runs are active
                rc_fg, out_fg = _invoke_cli(["run", "--run", str(a3_dir), "--config", str(cfg_path)], env)
                self.assertNotEqual(rc_fg, 0, out_fg)
                self.assertEqual(out_fg["error_code"], "REPO_BUSY")
            finally:
                for p in sleepers:
                    if p.poll() is None:
                        p.kill()
                    p.wait(timeout=5)

            # Now test real supervised worker spawned via `run --detach` with max_concurrent_runs=1:
            # child worker must NOT double-count its supervisor's dispatch lease.
            (tmp_path / "single").mkdir(exist_ok=True)
            cfg_single = tmp_path / "single" / "repos.json"
            cfg_single.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {
                            "queue": {
                                "max_concurrent_runs": 1,
                                "max_concurrent_runs_per_repo": 1,
                                "state_dir": str(tmp_path / "single-queue"),
                            }
                        },
                        "repos": {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            env_single = {
                "FACTORY_TEST_STUB_MODE": "1",
                "FACTORY_QUEUE_DIR": str(tmp_path / "single-queue"),
            }
            sup_id, sup_dir = _init_and_freeze("repo-a", "Supervised A", design, cfg_single, env_single)
            rc_det, out_det = _invoke_cli(
                ["run", "--run", str(sup_dir), "--detach", "--config", str(cfg_single)],
                env_single,
            )
            self.assertEqual(rc_det, 0, out_det)
            self.assertFalse(out_det["queued"])
            sup_pid = int(out_det["pid"])
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and is_pid_alive(sup_pid):
                time.sleep(0.05)
            self.assertFalse(is_pid_alive(sup_pid), "Supervised worker did not finish in time")
            final_st = RunStore(sup_dir).load_state()
            self.assertEqual(final_st.run_id, sup_id)
            self.assertNotIn(final_st.state, {State.DESIGN_FROZEN, State.QUEUED})
            worker_log_text = (sup_dir / "logs" / "worker.log").read_text(encoding="utf-8", errors="replace")
            for forbidden_err in ("CONCURRENCY_LIMIT", "REPO_BUSY", "RUN_ALREADY_LOCKED"):
                self.assertNotIn(forbidden_err, worker_log_text)

    def test_duplicate_external_worktree_claim_rejected_across_active_and_paused(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-ext-wt-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            ext_wt = tmp_path / "ext-wt"
            _run_git(repo_a, "worktree", "add", "-b", "feat/ext-claim", str(ext_wt), "main")
            wt_symlink = tmp_path / "ext-wt-link"
            wt_symlink.symlink_to(ext_wt)

            cfg_path = _write_multi_repo_config(
                tmp_path,
                {"repo-a": {"root": str(repo_a), "base_branch": "main"}},
                max_concurrent_runs=4,
            )
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            rc1, out1 = _invoke_cli(
                [
                    "init",
                    "--repo",
                    "repo-a",
                    "--title",
                    "Owner Run",
                    "--design-file",
                    str(design),
                    "--use-existing-worktree",
                    str(ext_wt),
                    "--config",
                    str(cfg_path),
                ],
                env,
            )
            self.assertEqual(rc1, 0, out1)
            dir1 = Path(str(out1["run_dir"]))
            self.assertEqual(RunStore(dir1).load_state().worktree_path, str(ext_wt.resolve()))
            self.assertIsNone(RunStore(dir1).load_state().branch)

            # Duplicate claim (both direct path and symlink) rejected across queued, active & paused states
            for owner_state in (State.DESIGNING, State.QUEUED, State.IMPLEMENTING, State.WAITING_HUMAN, State.ESCALATED):
                st = RunStore(dir1).load_state()
                st.state = owner_state
                RunStore(dir1).save_state(st)
                for wt_arg in (ext_wt, wt_symlink):
                    rc_dup, out_dup = _invoke_cli(
                        [
                            "init",
                            "--repo",
                            "repo-a",
                            "--title",
                            f"Dup {owner_state.value}",
                            "--design-file",
                            str(design),
                            "--use-existing-worktree",
                            str(wt_arg),
                            "--config",
                            str(cfg_path),
                        ],
                        env,
                    )
                    self.assertNotEqual(rc_dup, 0, f"Expected WORKTREE_CONFLICT in {owner_state.value}")
                    self.assertEqual(out_dup["error_code"], "WORKTREE_CONFLICT")

            # Once owner reaches ABORTED, claim succeeds again
            st = RunStore(dir1).load_state()
            st.state = State.ABORTED
            RunStore(dir1).save_state(st)
            rc2, out2 = _invoke_cli(
                [
                    "init",
                    "--repo",
                    "repo-a",
                    "--title",
                    "After Abort",
                    "--design-file",
                    str(design),
                    "--use-existing-worktree",
                    str(wt_symlink),
                    "--config",
                    str(cfg_path),
                ],
                env,
            )
            self.assertEqual(rc2, 0, out2)

            # Once second owner reaches MERGED, claim succeeds again
            dir2 = Path(str(out2["run_dir"]))
            st2 = RunStore(dir2).load_state()
            st2.state = State.MERGED
            RunStore(dir2).save_state(st2)
            rc3, out3 = _invoke_cli(
                [
                    "init",
                    "--repo",
                    "repo-a",
                    "--title",
                    "After Merged",
                    "--design-file",
                    str(design),
                    "--use-existing-worktree",
                    str(ext_wt),
                    "--config",
                    str(cfg_path),
                ],
                env,
            )
            self.assertEqual(rc3, 0, out3)

    def test_alias_repo_config_conflict_rejects_dispatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-alias-conflict-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_alias = tmp_path / "repo-a-alias"
            repo_alias.symlink_to(repo_a)
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {
                        "root": str(repo_a),
                        "base_branch": "main",
                        "queue": {"max_concurrent_runs_per_repo": 2, "weight": 1},
                    },
                    "repo-a-alias": {
                        "root": str(repo_alias),
                        "base_branch": "main",
                        "queue": {"max_concurrent_runs_per_repo": 1, "weight": 2},
                    },
                },
                max_concurrent_runs=4,
            )
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(tmp_path / "queue-state")}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            run_id, run_dir = _init_and_freeze("repo-a", "Alias Conflict Run", design, cfg_path, env)

            # Queued dispatch must refuse to dispatch and report REPO_CONFIG_CONFLICT
            with mock.patch("factory.queue_relay.spawn_detached_worker") as mock_spawn:
                rc_enq, out_enq = _invoke_cli(
                    ["run", "--run", str(run_dir), "--detach", "--config", str(cfg_path)],
                    env,
                )
            self.assertEqual(rc_enq, 0, out_enq)
            self.assertTrue(out_enq["queued"])
            self.assertEqual(out_enq["blocking_reason"], "REPO_CONFIG_CONFLICT")
            mock_spawn.assert_not_called()

            # queue status exposes config_conflicts
            rc_st, qst = _invoke_cli(["queue", "status", "--config", str(cfg_path)], env)
            self.assertEqual(rc_st, 0, qst)
            self.assertEqual(len(qst["config_conflicts"]), 1)
            conflict = qst["config_conflicts"][0]
            self.assertEqual(conflict["repos"], ["repo-a", "repo-a-alias"])
            self.assertIn("max_concurrent_runs_per_repo", conflict["conflicting_fields"])
            self.assertIn("weight", conflict["conflicting_fields"])

            # Manual foreground run also fails closed with REPO_CONFIG_CONFLICT
            rc_fg, out_fg = _invoke_cli(["run", "--run", str(run_dir), "--config", str(cfg_path)], env)
            self.assertNotEqual(rc_fg, 0, out_fg)
            self.assertEqual(out_fg["error_code"], "REPO_CONFIG_CONFLICT")
            self.assertEqual(RunStore(run_dir).load_state().run_id, run_id)

    def test_concurrent_enqueue_and_resume_respect_shared_quota_multiprocess(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf-q-mp-quota-") as tmp:
            tmp_path = Path(tmp)
            repo_a, _ = _init_git_repo(tmp_path / "repo-a")
            repo_b, _ = _init_git_repo(tmp_path / "repo-b")
            cfg_path = _write_multi_repo_config(
                tmp_path,
                {
                    "repo-a": {
                        "root": str(repo_a),
                        "base_branch": "main",
                        "queue": {"max_concurrent_runs_per_repo": 1},
                    },
                    "repo-b": {
                        "root": str(repo_b),
                        "base_branch": "main",
                        "queue": {"max_concurrent_runs_per_repo": 1},
                    },
                },
                max_concurrent_runs=2,
            )
            qdir = tmp_path / "queue-state"
            env = {"FACTORY_TEST_STUB_MODE": "1", "FACTORY_QUEUE_DIR": str(qdir)}
            design = tmp_path / "design.md"
            design.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            a1_id, a1_dir = _init_and_freeze("repo-a", "MP A1", design, cfg_path, env)
            a2_id, a2_dir = _init_and_freeze("repo-a", "MP A2", design, cfg_path, env)
            b1_id, b1_dir = _init_and_freeze("repo-b", "MP B1", design, cfg_path, env)
            b2_id, b2_dir = _init_and_freeze("repo-b", "MP B2", design, cfg_path, env)

            # Put a2 and b2 into ESCALATED so child processes invoke `resume --detach` concurrently
            # while other child processes invoke `queue enqueue` on a1 and b1.
            for rdir in (a2_dir, b2_dir):
                st = RunStore(rdir).load_state()
                st.state = State.ESCALATED
                st.escalation = EscalationInfo(
                    code="PAUSED",
                    reason="resume race test",
                    paused_from_state=State.IMPLEMENTING,
                )
                RunStore(rdir).save_state(st)

            # Driver script patches spawn_detached_worker to spawn a long-lived sleeper so
            # we can inspect the exact set of dispatched runs without racey early exits.
            driver = (
                "import json, subprocess, sys\n"
                "from pathlib import Path\n"
                "from unittest import mock\n"
                "from factory import cli\n"
                "def _fake_spawn(rdir, _cfg):\n"
                "    p = subprocess.Popen(\n"
                "        [sys.executable, '-c', 'import time; time.sleep(30)'],\n"
                "        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                "        start_new_session=True, close_fds=True,\n"
                "    )\n"
                "    lp = Path(rdir) / 'logs' / 'worker.log'\n"
                "    lp.parent.mkdir(parents=True, exist_ok=True)\n"
                "    return p.pid, lp\n"
                "with mock.patch('factory.queue_relay.spawn_detached_worker', side_effect=_fake_spawn):\n"
                "    raise SystemExit(cli.main(sys.argv[1:]))\n"
            )
            sub_env = {**os.environ, **env, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
            cmds = [
                ["queue", "enqueue", "--run", str(a1_dir), "--config", str(cfg_path)],
                ["resume", "--run", str(a2_dir), "--note", "go", "--detach", "--config", str(cfg_path)],
                ["queue", "enqueue", "--run", str(b1_dir), "--config", str(cfg_path)],
                ["resume", "--run", str(b2_dir), "--note", "go", "--detach", "--config", str(cfg_path)],
            ]
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", driver, *cmd],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=sub_env,
                )
                for cmd in cmds
            ]
            spawned_pids: list[int] = []
            dispatched_by_repo: dict[str, list[str]] = {"repo-a": [], "repo-b": []}
            id_to_repo = {a1_id: "repo-a", a2_id: "repo-a", b1_id: "repo-b", b2_id: "repo-b"}
            try:
                for p in procs:
                    out_s, err_s = p.communicate(timeout=20)
                    self.assertEqual(p.returncode, 0, f"child failed: stdout={out_s!r} stderr={err_s!r}")
                    payload = json.loads(out_s.strip())
                    self.assertTrue(payload["ok"])
                    if "dispatched" in payload:
                        for d in payload["dispatched"]:
                            spawned_pids.append(int(d["pid"]))
                            dispatched_by_repo[id_to_repo[d["run_id"]]].append(d["run_id"])
                    elif not payload.get("queued") and payload.get("pid"):
                        spawned_pids.append(int(payload["pid"]))
                        dispatched_by_repo[id_to_repo[payload["run_id"]]].append(payload["run_id"])

                total_dispatched = sum(len(v) for v in dispatched_by_repo.values())
                self.assertEqual(total_dispatched, 2, f"Expected exactly 2 dispatched: {dispatched_by_repo}")
                self.assertEqual(len(dispatched_by_repo["repo-a"]), 1, dispatched_by_repo)
                self.assertEqual(len(dispatched_by_repo["repo-b"]), 1, dispatched_by_repo)
            finally:
                for p in procs:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                for pid in spawned_pids:
                    with contextlib.suppress(OSError):
                        os.kill(pid, 9)

    def test_collect_phase_resources_maps_pre_verify_merge_wait_and_lock_waits(self) -> None:
        from factory.concurrency_models import PhaseWaitState
        from factory.models import QueueConfig
        from factory.queue_models import QueueRunSnapshot
        from factory.queue_relay_helpers import collect_phase_resources

        with tempfile.TemporaryDirectory(prefix="sf-phase-res-") as tmp:
            qstore = QueueStore(Path(tmp) / "queue")
            snaps = [
                QueueRunSnapshot(
                    run_id="r-pre",
                    repo_name="repo-a",
                    run_dir=str(Path(tmp) / "r-pre"),
                    state=State.VERIFYING,
                    repo_identity="/repo-a/.git",
                    phase_wait=PhaseWaitState(
                        kind="PRE_VERIFY_MERGE_WAIT",
                        started_at="2026-12-29T00:00:00Z",
                        holders=["r-merging"],
                        resource_key="/repo-a/.git",
                        reason="waiting_for_active_merge",
                    ),
                ),
                QueueRunSnapshot(
                    run_id="r-ver",
                    repo_name="repo-a",
                    run_dir=str(Path(tmp) / "r-ver"),
                    state=State.VERIFYING,
                    repo_identity="/repo-a/.git",
                    phase_wait=PhaseWaitState(
                        kind="WAITING_VERIFY_SLOT",
                        started_at="2026-12-29T00:00:01Z",
                        holders=["r-v1", "r-v2"],
                        resource_key="verify_slot",
                        reason="waiting_for_verify_slot",
                    ),
                ),
                QueueRunSnapshot(
                    run_id="r-mrg",
                    repo_name="repo-a",
                    run_dir=str(Path(tmp) / "r-mrg"),
                    state=State.MERGING,
                    repo_identity="/repo-a/.git",
                    phase_wait=PhaseWaitState(
                        kind="WAITING_MERGE_LOCK",
                        started_at="2026-12-29T00:00:02Z",
                        holders=["r-merging"],
                        resource_key="/repo-a/.git",
                        reason="waiting_for_merge_lock",
                    ),
                ),
            ]
            from factory.operation_locks import acquire_operation
            from factory.phase_locks import PhaseLockManager

            snaps.append(QueueRunSnapshot(
                run_id="r-group", repo_name="repo-b", run_dir=str(Path(tmp) / "r-group"),
                state=State.VERIFYING, repo_identity="/repo-b/.git",
                phase_wait=PhaseWaitState("WAITING_GROUP_LOCK", "2026-12-29T00:00:03Z", ["A"],
                                          "heavy-web", group="heavy-web", operation="verify"),
            ))
            with acquire_operation(
                PhaseLockManager(qstore.queue_dir), group="heavy-web", operation="workspace_setup",
                run_id="A", repo_name="other", repo_identity="other", max_slots=2,
                on_wait=lambda *_: self.fail("unexpected contention"), sleep_fn=lambda _: None,
            ):
                res = collect_phase_resources(qstore, QueueConfig(), snaps)
            self.assertEqual(res["group_active"][0]["operation"], "workspace_setup")
            waiting = res["group_waiting"][0]
            self.assertEqual((waiting["holders"], waiting["group"], waiting["operation"]), (["A"], "heavy-web", "verify"))
            self.assertEqual([x["run_id"] for x in res["pre_verify_merge_waiting"]], ["r-pre"])
            self.assertEqual(res["pre_verify_merge_waiting"][0]["holders"], ["r-merging"])
            self.assertEqual([x["run_id"] for x in res["verify_waiting"]], ["r-ver"])
            self.assertEqual([x["run_id"] for x in res["merge_waiting"]], ["r-mrg"])

    def test_init_existing_worktree_defers_branch_and_rejects_same_run_id_in_other_dir(self) -> None:
        from factory.queue_relay_helpers import assert_external_worktree_available

        with tempfile.TemporaryDirectory(prefix="factory-wt-init-branch-") as tmp_str:
            tmp = Path(tmp_str)
            repo_a, _ = _init_git_repo(tmp / "repo-a")
            repo_b, _ = _init_git_repo(tmp / "repo-b")
            wt_ext = tmp / "ext-wt"
            _run_git(repo_a, "worktree", "add", "-b", "feat/ext-shared", str(wt_ext), "main")
            cfg_path = _write_multi_repo_config(
                tmp,
                {"repo-a": {"root": str(repo_a)}, "repo-b": {"root": str(repo_b)}},
                max_concurrent_runs=4,
            )
            design_p = tmp / "design.md"
            design_p.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            rc1, out1 = _invoke_cli(
                [
                    "init", "--repo", "repo-a", "--title", "First ext claim",
                    "--design", str(design_p), "--use-existing-worktree", str(wt_ext),
                    "--config", str(cfg_path),
                ],
                env_overrides={},
            )
            self.assertEqual(rc1, 0, out1)
            run_dir_a = Path(str(out1["run_dir"]))
            run_id = str(out1["run_id"])
            st_a = RunStore(run_dir_a).load_state()
            self.assertEqual(st_a.worktree_path, str(wt_ext.resolve()))
            self.assertIsNone(st_a.branch)

            # Another run directory with the SAME run_id must NOT be treated as self and must fail WORKTREE_CONFLICT
            with self.assertRaises(QueueValidationError) as ctx_dup:
                assert_external_worktree_available(wt_ext, repo_a, config_path=cfg_path, self_run_id=run_id)
            self.assertEqual(ctx_dup.exception.code, "WORKTREE_CONFLICT")

    def test_concurrent_init_existing_worktree_allows_only_one_claimer(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-wt-race-") as tmp_str:
            tmp = Path(tmp_str)
            repo_a, _ = _init_git_repo(tmp / "repo-a")
            wt_ext = tmp / "ext-wt-race"
            _run_git(repo_a, "worktree", "add", "-b", "feat/race-wt", str(wt_ext), "main")
            cfg_path = _write_multi_repo_config(
                tmp, {"repo-a": {"root": str(repo_a)}}, max_concurrent_runs=4
            )
            design_p = tmp / "design.md"
            design_p.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            sf_root = Path(__file__).resolve().parents[1]
            cmd1 = [
                sys.executable, "-m", "factory.cli", "init", "--repo", "repo-a",
                "--title", "Race claim one", "--design", str(design_p),
                "--use-existing-worktree", str(wt_ext), "--config", str(cfg_path),
            ]
            cmd2 = [
                sys.executable, "-m", "factory.cli", "init", "--repo", "repo-a",
                "--title", "Race claim two", "--design", str(design_p),
                "--use-existing-worktree", str(wt_ext), "--config", str(cfg_path),
            ]
            env = os.environ.copy()
            env["PYTHONPATH"] = str(sf_root)
            p1 = subprocess.Popen(cmd1, cwd=str(tmp), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            p2 = subprocess.Popen(cmd2, cwd=str(tmp), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            out1, _ = p1.communicate(timeout=30)
            out2, _ = p2.communicate(timeout=30)
            rcs = sorted([p1.returncode, p2.returncode])
            self.assertEqual(rcs, [0, 1], f"Expected exactly one winner and one conflict: out1={out1!r}, out2={out2!r}")
            failed_out = out1 if p1.returncode != 0 else out2
            self.assertIn("WORKTREE_CONFLICT", failed_out)

    def test_foreground_admission_rejects_unregistered_repo_duplicate_run_id_without_overwriting_registry(self) -> None:
        from factory.queue_models import QueueRegistryEntry
        from factory.queue_relay_helpers import assert_foreground_admission_allowed

        with tempfile.TemporaryDirectory(prefix="factory-fg-ambig-") as tmp_str:
            tmp = Path(tmp_str)
            repo_a, _ = _init_git_repo(tmp / "repo-a")
            repo_unreg, _ = _init_git_repo(tmp / "repo-unregistered")
            cfg_path = _write_multi_repo_config(
                tmp, {"repo-a": {"root": str(repo_a)}}, max_concurrent_runs=4
            )
            qdir = tmp / ".factory-queue"
            qstore = QueueStore(qdir)
            design_p = tmp / "design.md"
            design_p.write_text(_VALID_DESIGN_MD, encoding="utf-8")

            run_id = "20261229-090000-dup-fg"
            intake_a = tmp / "intake-a.json"
            intake_a.write_text(json.dumps({
                "schema_version": 1, "run_id": run_id, "title": "A",
                "target_repo": {"name": "repo-a", "root": str(repo_a), "base_branch": "main"},
                "design": {"spec_path": str(design_p), "frozen": True},
            }), encoding="utf-8")
            intake_b = tmp / "intake-b.json"
            intake_b.write_text(json.dumps({
                "schema_version": 1, "run_id": run_id, "title": "B",
                "target_repo": {"name": "repo-unregistered", "root": str(repo_unreg), "base_branch": "main"},
                "design": {"spec_path": str(design_p), "frozen": True},
            }), encoding="utf-8")
            rc_a, out_a = _invoke_cli(["init", "--intake", str(intake_a), "--config", str(cfg_path)], env_overrides={})
            self.assertEqual(rc_a, 0, out_a)
            rc_b, out_b = _invoke_cli(["init", "--intake", str(intake_b), "--config", str(cfg_path)], env_overrides={})
            self.assertEqual(rc_b, 0, out_b)
            dir_a = Path(str(out_a["run_dir"]))
            dir_b = Path(str(out_b["run_dir"]))

            qstore.upsert_entry(
                QueueRegistryEntry(
                    run_id=run_id, repo_name="repo-a", run_dir=str(dir_a.resolve()), registered_at="2026-12-29T00:00:00Z"
                )
            )
            st_b = RunStore(dir_b).load_state()
            with self.assertRaises(QueueValidationError) as ctx_amb:
                assert_foreground_admission_allowed(dir_b, st_b, config_path=cfg_path)
            self.assertEqual(ctx_amb.exception.code, "AMBIGUOUS_RUN_ID")
            self.assertEqual(qstore.load_registry()[run_id].run_dir, str(dir_a.resolve()))


if __name__ == "__main__":
    unittest.main()
