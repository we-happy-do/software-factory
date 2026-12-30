"""Opt-in Paseo acceptance in a disposable system with a dedicated provider."""

import contextlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from factory import git_ops, machine, queue_scheduler
from factory.engine import FactoryEngine
from factory.engine_cleanup import finish_cleanup
from factory.models import AgentLaunchSpec, RepoConfig, RunnerConfig
from factory.runner.paseo import PaseoRunner
from factory.runner.paseo_helpers import parse_provider_inventory
from factory.states import State
from factory.store import RunStore
from tests.test_origin_agent_binding_e2e import (
    _VALID_DESIGN_MD,
    _init_git_repo_with_remote,
    _run_git,
)


class IsolationTests(unittest.TestCase):
    def test_provider_loading_until_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._reject_status(Path(tmp), 2, ("loading", "available"))

    def test_provider_wait_is_bounded_and_only_for_loading(self):
        for statuses in (("loading",) * 10, ("unavailable",), ("loading", "disabled")):
            with self.subTest(statuses=statuses), tempfile.TemporaryDirectory() as tmp:
                self._reject_status(Path(tmp), 2, statuses)

    def test_refuse_default_daemon(self):
        with patch("subprocess.Popen") as process, patch("tempfile.mkdtemp") as allocate:
            for env in (
                {"PASEO_HOME": "/home/test/.paseo", "PASEO_HOST": "localhost"},
                {"FACTORY_PASEO_SANDBOX": "disposable"},
                {"FACTORY_PASEO_TEST_PROVIDER": "test"},
            ):
                with self.subTest(env=env), self.assertRaises(RuntimeError), _sandbox(env):
                    self.fail("missing sandbox guard")
            process.assert_not_called()
            allocate.assert_not_called()

    def test_never_stop_if_initial_or_final_identity_is_rejected(self):
        for rejected in (1, 2):
            with self.subTest(rejected=rejected), tempfile.TemporaryDirectory() as tmp:
                self._reject_status(Path(tmp), rejected)

    def _reject_status(self, root, rejected, statuses=("available",)):
        inventory = iter(statuses)
        entered = False
        started = dict(
            pid=77, home=str(root / "daemon"), listen="127.0.0.1:49123", action="started"
        )
        status_calls = 0
        stops = []

        def respond(args, **_):
            nonlocal status_calls
            payload = {}
            if args == ["--version"]:
                return subprocess.CompletedProcess(args, 0, "0.23.0", "")
            if args[:2] == ["daemon", "start"]:
                payload = started
            elif args[0] == "status":
                status_calls += 1
                payload = dict(
                    started,
                    daemonVersion="0.23.0",
                    connectedDaemon="reachable",
                    localDaemon="running",
                    desktopManaged=status_calls == rejected,
                )
            elif args[:2] == ["daemon", "stop"]:
                stops.append(args)
            elif args[0] == "provider":
                payload = [{"provider": "test", "status": next(inventory)}]
            elif args[0] in {"project", "workspace", "ls"}:
                payload = []
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

        with (
            patch.object(PaseoRunner, "_run_cli", side_effect=respond),
            patch("socket.socket") as sock,
            patch("time.sleep"),
            patch("builtins.print"),
        ):
            sock.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 49123)
            with self.assertRaises(RuntimeError), _daemon(root, "test"):
                entered = True
            self.assertEqual(entered, rejected == 2 and statuses[-1] == "available")
            if rejected == 2:
                self.assertEqual(list(inventory), [])
            self.assertEqual(stops, [])
            self.assertEqual(status_calls, rejected)

    def test_reject_replaced_or_unsupported_daemon(self):
        started = {"pid": 77, "home": "/sandbox/daemon", "listen": "127.0.0.1:49123"}
        status = dict(
            started,
            daemonVersion="0.23.0",
            connectedDaemon="reachable",
            localDaemon="running",
            desktopManaged=False,
        )
        for field, value in (
            ("pid", 78),
            ("home", "/other"),
            ("listen", "localhost"),
            ("daemonVersion", "0.22.0"),
            ("desktopManaged", True),
        ):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                _check_target(started, {**status, field: value})


@contextlib.contextmanager
def _sandbox(env):
    provider = env.get("FACTORY_PASEO_TEST_PROVIDER", "").strip()
    if env.get("FACTORY_PASEO_SANDBOX") != "disposable" or not provider:
        raise RuntimeError("Requires disposable sandbox and dedicated FACTORY_PASEO_TEST_PROVIDER")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp).resolve()
        with _daemon(root, provider) as runner:
            yield root, provider, runner


def _check_target(started, status):
    if (
        any(started[k] != status.get(k) for k in ("pid", "home", "listen"))
        or status.get("daemonVersion") != "0.23.0"
        or status.get("connectedDaemon") != "reachable"
        or status.get("localDaemon") != "running"
        or status.get("desktopManaged") is not False
    ):
        raise RuntimeError("Expected our isolated, reachable Paseo 0.23.0 instance")


def _control(runner, *args):
    proc = runner._run_cli([*args, "--json"], context=args[0], timeout=90)
    if proc.returncode:
        raise RuntimeError(f"Isolated {args[0]} failed, check sandbox permissions and CLI version")
    return json.loads(proc.stdout)


@contextlib.contextmanager
def _daemon(root, provider):
    home = str(root / "daemon")
    (root / "home").mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "PASEO_HOME": home,
        "FACTORY_QUEUE_DIR": str(root / "queue"),
        "FACTORY_PASEO_LOCK_DIR": str(root / "locks"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "TMPDIR": str(root),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    with patch.dict(os.environ, env, clear=True), socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        listen = f"127.0.0.1:{sock.getsockname()[1]}"
        runner = PaseoRunner(home=home)
        version = PaseoRunner()._run_cli(["--version"], context="version", timeout=15)
        if version.returncode or version.stdout.strip().split()[-1:] != ["0.23.0"]:
            raise RuntimeError("Paseo CLI 0.23.0 required")
        _control(runner, "daemon", "config", "set", "daemon.listen", listen)
        _control(runner, "daemon", "config", "set", "daemon.relay.enabled", "false")
        sock.close()
        started = _control(runner, "daemon", "start", "--timeout", "60")
        if (
            started.get("action") != "started"
            or started.get("home") != home
            or started.get("listen") != listen
            or not started.get("pid")
        ):
            raise RuntimeError("Unconfirmed daemon ownership, discard sandbox")
        status = _control(runner, "status")
        _check_target(started, status)
        try:
            if runner.list_projects() or runner.list_workspaces() or runner.list_agents():
                raise RuntimeError("Expected an empty dedicated instance")
            for attempt in range(10):
                providers = parse_provider_inventory(_control(runner, "provider", "ls"))
                info = providers.get(provider)
                if info and info[0] == "available":
                    break
                if not info or info[0] != "loading" or attempt == 9:
                    raise RuntimeError("Dedicated provider unavailable")
                time.sleep(1)
            print("Paseo", status["daemonVersion"], listen, provider, flush=True)
            yield runner
        finally:
            current = _control(runner, "status")
            _check_target(started, current)
            _control(runner, "daemon", "stop")


def _cli(config, cmd, *args):
    result = subprocess.run(
        [sys.executable, "-m", "factory.cli", cmd, "--config", str(config), *map(str, args)],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=config.parent,
    )
    payload = json.loads(result.stdout)
    if result.returncode or not payload.get("ok"):
        raise RuntimeError(f"factory {cmd} failed: {payload.get('error_code')}")
    return payload


def _init(main, config, origin):
    with patch.dict(os.environ, {"PASEO_AGENT_ID": origin} if origin else {}):
        result = _cli(
            config,
            "init",
            "--repo",
            "target",
            "--title",
            "Smoke",
            "--design-file",
            config.parent / "design.md",
        )
    store = RunStore(Path(result["run_dir"]))
    _cli(config, "freeze", "--run", store.run_dir)
    state = store.load_state()
    wt = main / ".worktrees" / f"factory-{state.run_id}"
    branch = f"factory/{state.run_id}"
    git_ops.prepare_worktree(main, state.run_id, branch, "main")
    ready = machine.on_workspace_ready(state, worktree_path=str(wt), branch=branch)
    store.save_state(machine.start_planning(ready))
    return store


def _brief(*, state, result_path, **_):
    marker = f"{state.run_id}-{state.state.value}-1"
    return (
        "Isolated test. Run this shell command exactly once in your initial cwd. "
        "Do not change directory or do any other work. Then finish.\n"
        f"(pwd -P && echo {marker}) > {result_path}.pwd && echo '{{}}' > {result_path}"
    )


def _dispatch(store, cfg, runner):
    with store.acquire_lock():
        state = store.load_state()
        engine = FactoryEngine(store, cfg, runner, None)
        result = engine._dispatch_stage_agent(store.load_intake(), state, state.state, None, 1)
        if not isinstance(result, tuple):
            raise RuntimeError(f"Stage failed: {result.escalation.code}")
        pwd, marker = Path(str(result[1]) + ".pwd").read_text().splitlines()
        return state.active_agent.agent_id, pwd, marker


def _supervised_abort(config, store):
    # Keep the real supervisor and abort callback, replace only its child workload.
    script = """
import sys
from functools import partial
from factory import cli, watchdog
watchdog.run_supervised_worker = partial(watchdog.run_supervised_worker,
    worker_cmd=[sys.executable, '-c', 'import time; time.sleep(180)'])
sys.exit(cli.main(sys.argv[2:]))
"""
    args = [
        sys.executable,
        "-c",
        script,
        "factory.cli",
        "run",
        "--supervised",
        "--run",
        str(store.run_dir),
        "--config",
        str(config),
    ]
    with subprocess.Popen(args, stdout=subprocess.PIPE, cwd=config.parent) as proc:
        try:
            deadline = time.monotonic() + 15
            while not (store.run_dir / "worker.pid").exists():
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("Supervisor failed to start")
                time.sleep(0.1)
            outcome = _cli(config, "abort", "--run", store.run_dir, "--reason", "sandbox")
            report = json.loads(proc.communicate(timeout=120)[0])
            if not report["abort_requested"] or outcome["state"] != "ABORTED":
                raise RuntimeError("Supervisor did not handle abort")
        finally:
            if proc.poll() is None:
                proc.terminate()


@unittest.skipUnless(os.environ.get("FACTORY_PASEO_INTEGRATION") == "1", "requires isolated Paseo")
class LiveTests(unittest.TestCase):
    def test_home_alias_registration_and_warm_restart(self):
        from factory.engine_workspace import ensure_workspace
        from tests.test_paseo_workspace_binding import BindingTest

        for custom in (False, True):
            with self.subTest(custom=custom), _sandbox(os.environ) as (root, _, runner):
                fixture = BindingTest()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                alias = root / "daemon-link"
                alias.symlink_to(runner.home)
                peer = PaseoRunner(home=str(alias))
                if custom:
                    runner.create_project(fixture.main)
                self.assertEqual(runner.list_projects(), peer.list_projects())
                runner.check_workspace_support()
                peer.check_workspace_support()
                pairs = [(runner, fixture.args), (peer, fixture.run_args("b", fixture.main))]

                def bind(pair):
                    client, (store, cfg, intake, _) = pair
                    with store.acquire_lock():
                        return ensure_workspace(store, cfg, intake, store.load_state(), client)

                with patch.object(runner, "create_project", wraps=runner.create_project) as a, (
                    patch.object(peer, "create_project", wraps=peer.create_project)
                ) as b:
                    with ThreadPoolExecutor(2) as pool:
                        first = list(pool.map(bind, pairs))
                    self.assertEqual(first, list(map(bind, pairs)))
                    print("alias registration requests", a.call_count + b.call_count, flush=True)
                    self.assertEqual(a.call_count + b.call_count, int(not custom))
                self.assertEqual([p.path for p in runner.list_projects()], [str(fixture.main)])
                rows = runner.list_workspaces()
                print("alias workspaces", rows, flush=True)
                self.assertEqual({w.id for w in rows}, {w.workspace_id for w in first})
                self.assertEqual(len({w.title for w in rows}), 2)

    def test_two_runs_real_daemon(self):
        for custom in (False, True):
            with self.subTest(custom=custom), _sandbox(os.environ) as (root, provider, runner):
                self._exercise(root, provider, runner, custom)

    def _exercise(self, root, provider, runner, custom):
        main, _ = _init_git_repo_with_remote(root, "target")
        other, _ = _init_git_repo_with_remote(root, "other")
        cfg = RepoConfig(
            "target",
            str(main),
            runner=RunnerConfig(default_provider=provider, stage_timeout_sec=180),
        )
        config = root / "repos.json"
        config.write_text(
            json.dumps(
                {
                    "version": 1,
                    "repos": {
                        "target": {
                            "root": str(main),
                            "runner": cfg.runner.to_dict(),
                            "queue": {"state_dir": str(root / "queue")},
                            "notifications": {"desktop_notify": False},
                        }
                    },
                }
            )
        )
        (root / "design.md").write_text(_VALID_DESIGN_MD)
        foreign = runner.create_workspace(runner.create_project(other), other, "Control")
        origin = runner.launch(
            AgentLaunchSpec(
                str(other), "Reply OK only. No tools.", "Control", provider, workspace_id=foreign
            )
        )
        self.assertEqual(runner.wait(origin, 180).status, "idle")

        def control_agent():
            (agent,) = [a for a in runner.list_agents() if a.id == origin]
            return agent.id, agent.workspace_id, agent.status, agent.archived_at

        control = control_agent()
        self.assertEqual(control, (origin, foreign, "idle", None))
        if custom:
            pid = runner.create_project(main)
            _control(runner, "project", "rename", pid, "Custom name")
            runner.create_workspace(pid, main, "User")
        baseline = {w.id: w for w in runner.list_workspaces()}
        projects = runner.list_projects()
        a, b = _init(main, config, None), _init(main, config, origin)
        runs = [a, b]
        os.environ.update(PASEO_AGENT_ID=origin, PASEO_WORKSPACE_ID=foreign)
        with patch("factory.engine_dispatch.render_stage_brief", _brief):
            with ThreadPoolExecutor(2) as pool:
                first = list(pool.map(lambda s: _dispatch(s, cfg, runner), runs))
            after = runner.list_projects()
            self.assertEqual(len(after) - len(projects), int(not custom))
            self.assertEqual({p.path for p in after}, {str(main), str(other)})
            (target,) = [p for p in after if p.path == str(main)]
            if custom:
                self.assertEqual((target.id, target.name), (pid, "Custom name"))
            ids = [s.load_state().paseo_workspace.workspace_id for s in runs]
            self.assertEqual(len(set(ids)), 2)

            def visible(expected):
                rows = {w.id: w for w in runner.list_workspaces()}
                self.assertEqual(set(rows), set(baseline) | set(expected))
                self.assertEqual([rows[k] for k in baseline], list(baseline.values()))
                self.assertTrue(all(not rows[k].background for k in expected))
                print("baseline", sorted(baseline), "visible delta", expected, flush=True)
                return rows

            rows = visible(ids)
            self.assertEqual(len({rows[k].title for k in ids}), 2)
            self.assertTrue(all(rows[k].project_name == target.name for k in ids))
            print("project", target, "delta", len(after) - len(projects), flush=True)
            for store, wid, evidence, source in zip(runs, ids, first, [None, origin], strict=True):
                state = store.load_state()
                paused = (
                    machine.on_planning_done(state, status="needs_human")
                    if store is a
                    else machine.escalate(state, "WORKER_CRASHED", "fixture", [])
                )
                store.save_state(paused)
                visible(ids)
                _cli(config, "resume", "--run", store.run_dir, "--note", "Continue")
                queued = queue_scheduler.park_resumed_in_queue(
                    paused, store.load_state(), queued_at=state.updated_at
                )
                store.save_state(queued)
                visible(ids)
                restored = queue_scheduler.activate_queued_resume(store.load_state())
                store.save_state(restored)
                if store is b:
                    self.assertEqual(_dispatch(store, cfg, runner), evidence)
                store.save_state(machine.on_planning_done(store.load_state()))
                second = _dispatch(store, cfg, runner)
                status = _cli(config, "status", "--run", store.run_dir)
                self.assertEqual(
                    (status["origin_agent_id"], status["caller_agent_id"]), (source, source)
                )
                binding = status["paseo_workspace"]
                self.assertEqual((binding["workspace_id"], binding["project_id"]), (wid, target.id))
                self.assertEqual(binding["title"], rows[wid].title)
                self.assertTrue(binding["title"].startswith("🏭 Smoke"))
                agents = [ag for ag in runner.list_agents() if ag.workspace_id == wid]
                self.assertCountEqual([ag.id for ag in agents], [evidence[0], second[0]])
                for stage, (aid, pwd, marker) in zip(
                    ("PLANNING", "IMPLEMENTING"), (evidence, second), strict=True
                ):
                    (agent,) = [ag for ag in agents if ag.id == aid]
                    inspected = runner.inspect(aid)
                    self.assertEqual(inspected.agent_id, aid)
                    self.assertEqual(inspected.raw.get("Cwd", inspected.raw.get("cwd")), pwd)
                    self.assertEqual(marker, f"{state.run_id}-{stage}-1")
                    self.assertEqual(
                        {pwd, agent.cwd, rows[wid].path, binding["path"]}, {state.worktree_path}
                    )
                    print(
                        state.run_id,
                        wid,
                        binding["title"],
                        stage,
                        aid,
                        pwd,
                        "caller",
                        source,
                        flush=True,
                    )
                visible(ids)

        with a.acquire_lock():
            state = a.load_state()
            state.head_sha = _run_git(main, "rev-parse", "HEAD")
            state.state = State.MERGING  # local SCM fixture
            merged = machine.on_merged(state)
            a.save_state(merged)
            finish_cleanup(a, cfg, merged, runner)
        visible([ids[1]])
        self.assertEqual(control_agent(), control)
        _supervised_abort(config, b)
        visible([])
        self.assertEqual(control_agent(), control)
        for store, expected in zip(runs, ("MERGED", "ABORTED"), strict=True):
            status = _cli(config, "status", "--run", store.run_dir)
            self.assertEqual(status["state"], expected)
            self.assertEqual(status["paseo_workspace"]["archive_status"], "done")
            self.assertFalse(Path(status["paseo_workspace"]["path"]).exists())
            self.assertEqual(
                _cli(config, "retry-cleanup", "--run", store.run_dir)["archive_status"], "done"
            )
            self.assertEqual(control_agent(), control)
            visible([])
