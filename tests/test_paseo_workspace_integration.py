"""Opt-in Paseo acceptance in a disposable system with a dedicated provider."""

import contextlib
import json
import os
import shlex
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


def _assert_callbacks(test, messages, mode, state):
    """The alert has an independent delivery path. Only ordinary progress is FIFO."""
    test.assertCountEqual([m.split()[1] for m in messages], ["PROGRESS", "PROGRESS", "WAITING_HUMAN"])
    progress = [m for m in messages if m.split()[1] == "PROGRESS"]
    alert = next(m for m in messages if m.split()[1] == "WAITING_HUMAN")
    binding = state.paseo_workspace
    plan, impl = binding.agent_ids
    for message, stage, agent in (
        (progress[0], "PLANNING", plan), (progress[1], "IMPLEMENTING", impl), (alert, "WAITING_HUMAN", None),
    ):
        lines = message.splitlines()
        test.assertEqual([s for s in lines if s.startswith("repo=")],
                         [f"repo={state.repo_name} run_id=`{state.run_id}` State: {stage}"])
        locations = [s for s in lines if s.startswith("定位：")]
        actors = [s for s in lines if s.startswith("主体：")]
        test.assertEqual((len(locations), len(actors)), (1, 1))
        where, who = locations[0], actors[0]
        test.assertEqual(lines.index(who) < lines.index(where), mode == "conversation")
        if stage == "PLANNING" and "`" not in where:
            # Before the first binding, the saved transition only has the worktree.
            test.assertEqual(where, f"定位：{binding.path} · PLANNING")
        else:
            test.assertEqual(where, f"定位：{binding.title} · {stage} · `{binding.workspace_id}`")
        if agent is None:
            test.assertTrue(who.startswith("主体：人工 · 动作：等待人工确认"))
            test.assertNotIn("`", who)
        elif who.startswith("主体：阶段代理"):
            test.assertTrue(who.endswith(f" · `{agent}`"))
        else:
            # An expired or pending snapshot must not identify any stage agent.
            test.assertTrue(who.startswith(("主体：未确认 · 动作：上次观测：", "主体：未确认 · 动作：等待回执")))
            test.assertNotIn("`", who)


class IsolationTests(unittest.TestCase):
    def test_progress_order_mode_and_phase_identity_are_independent_of_alert_order(self):
        from factory.models import PaseoWorkspace, RunState

        binding = PaseoWorkspace("r", "daemon", "/repo", "/tree", "Smoke", workspace_id="ws",
                                 agent_ids=["plan-agent", "impl-agent"])
        st = RunState("r", "east", State.WAITING_HUMAN, paseo_workspace=binding)
        plan = ("[factory-notify] PROGRESS · 规划\n主体：阶段代理 · 动作：正在规划 · `plan-agent`\n"
                "定位：/tree · PLANNING\nrepo=east run_id=`r` State: PLANNING")
        impl = ("[factory-notify] PROGRESS · 开发\n主体：阶段代理 · 动作：正在开发 · `impl-agent`\n"
                "定位：Smoke · IMPLEMENTING · `ws`\nrepo=east run_id=`r` State: IMPLEMENTING")
        alert = ("[factory-notify] WAITING_HUMAN · 开发\n主体：人工 · 动作：等待人工确认\n"
                 "定位：Smoke · WAITING_HUMAN · `ws`\nrepo=east run_id=`r` State: WAITING_HUMAN")
        _assert_callbacks(self, [alert, plan, impl], "conversation", st)
        _assert_callbacks(self, [plan, alert, impl], "conversation", st)
        project = []
        for message in (plan, impl, alert):
            header, actor, location, identity = message.splitlines()
            project.append("\n".join((header, location, actor, identity)))
        project[0] = project[0].replace("阶段代理 · 动作：正在规划 · `plan-agent`", "未确认 · 动作：上次观测：等待回执")
        _assert_callbacks(self, project, "project", st)
        for case, mode, messages in (
            ("mode", "project", [plan, impl, alert]),
            ("duplicate", "conversation", [plan, plan, alert]),
            ("order", "conversation", [impl, plan, alert]),
            ("agent", "conversation", [plan, impl.replace("impl-agent", "plan-agent"), alert]),
            ("workspace", "conversation", [plan, impl, alert.replace("`ws`", "`other`")]),
            ("run", "conversation", [plan, impl, alert.replace("`r`", "`other`")]),
        ):
            with self.subTest(case=case), self.assertRaises(AssertionError):
                _assert_callbacks(self, messages, mode, st)


    def test_reject_false_parent_and_partial_capabilities(self):
        from factory.navigation import TargetProof, links
        from factory.runner.paseo_payloads import native_parent

        parent = native_parent({"ParentAgentId": "caller-id"}, "home-agent")
        self.assertEqual(parent, "conflict")
        proof = TargetProof("verified", "server-id", "workspace-id", "agent-id", parent)
        self.assertEqual(links(proof, frozenset({"agent"})), {})
        self.assertEqual(set(links(proof, frozenset({"workspace"}))), {"workspace"})
        self.assertFalse(links(proof, frozenset()))

    def test_callback_evidence_rejects_wrong_target_and_assistant_echo(self):
        message = "[factory-notify] PROGRESS · 🏭 demo"
        for target, kind in (("other", "user_message"), ("caller", "assistant_message")):
            with self.subTest(target=target, kind=kind):
                payload = {"agentId": target, "items": [{"type": kind, "text": message}]}
                response = subprocess.CompletedProcess([], 0, json.dumps(payload), "")
                with patch.object(PaseoRunner, "_run_cli", return_value=response), self.assertRaises(RuntimeError):
                    _control(PaseoRunner(), "logs", "caller", "--filter", "user_message")

    def test_provider_loading_until_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._reject_status(Path(tmp), 2, ("loading", "available"))

    def test_daemon_registers_acp_fixture_only_when_explicitly_enabled(self):
        for env_extra, expect_register in (
            ({"FACTORY_PASEO_ACP_FIXTURE_CMD": "/sandbox/bin/acp-fixture"}, True),
            ({}, False),
        ):
            with self.subTest(expect_register=expect_register), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                started = dict(pid=77, home=str(root / "daemon"), listen="127.0.0.1:49123", action="started")
                config_sets = []

                def respond(args, _started=started, _config_sets=config_sets, **_):
                    if args == ["--version"]:
                        return subprocess.CompletedProcess(args, 0, "0.23.0", "")
                    if args[:3] == ["daemon", "config", "set"]:
                        _config_sets.append(args)
                        return subprocess.CompletedProcess(args, 0, "{}", "")
                    if args[:2] == ["daemon", "start"]:
                        payload = _started
                    elif args[0] == "status":
                        payload = dict(
                            _started,
                            daemonVersion="0.23.0",
                            connectedDaemon="reachable",
                            localDaemon="running",
                            desktopManaged=False,
                        )
                    elif args[0] == "provider":
                        payload = [{"provider": "acp-fixture", "status": "available"}]
                    else:
                        payload = []
                    return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

                with (
                    patch.dict(os.environ, env_extra, clear=False),
                    patch.object(PaseoRunner, "_run_cli", side_effect=respond),
                    patch("socket.socket") as sock,
                    patch("builtins.print"),
                ):
                    sock.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 49123)
                    with _daemon(root, "acp-fixture"):
                        pass
                provider_sets = [c for c in config_sets if len(c) >= 4 and c[3] == "agents.providers"]
                self.assertEqual(len(provider_sets), int(expect_register))
                if expect_register:
                    self.assertEqual(
                        json.loads(provider_sets[0][4]),
                        {"acp-fixture": {"type": "acp", "command": ["/sandbox/bin/acp-fixture"]}},
                    )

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
    payload = json.loads(proc.stdout)
    if args[0] == "logs" and (
        payload.get("agentId") != args[1] or not isinstance(payload.get("items"), list)
        or any(i.get("type") != "user_message" or not isinstance(i.get("text"), str)
               for i in payload["items"])
    ):
        raise RuntimeError("Expected native user messages from the full receiver ID")
    return payload


@contextlib.contextmanager
def _daemon(root, provider):
    fixture_cmd = os.environ.get("FACTORY_PASEO_ACP_FIXTURE_CMD", "").strip()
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
        if fixture_cmd:
            _control(
                runner,
                "daemon",
                "config",
                "set",
                "agents.providers",
                json.dumps({provider: {"type": "acp", "command": [fixture_cmd]}}),
            )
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


def _engine_brief(*, state, **kwargs):
    status = {State.PLANNING: "passed", State.IMPLEMENTING: "needs_human"}[state.state]
    return _brief(state=state, result={"status": status, "summary": "sandbox"}, **kwargs)


def _brief(*, state, result_path, result=None, **_):
    marker = f"{state.run_id}-{state.state.value}-1"
    return (
        "Isolated test. Run this shell command exactly once in your initial cwd. "
        "Do not change directory or do any other work. Then finish.\n"
        f"(pwd -P && echo {marker}) > {result_path}.pwd && echo '{json.dumps(result or {})}' > {result_path}"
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
    def test_home_cross_repo_and_callbacks(self):
        with _sandbox(os.environ) as (root, provider, runner):
            home, _ = _init_git_repo_with_remote(root, "home_repo")
            roots = {name: _init_git_repo_with_remote(root, name)[0] for name in ("east", "west")}
            home_ws = runner.create_workspace(runner.create_project(home), home, "Home")
            custom = runner.create_project(roots["west"])
            _control(runner, "project", "rename", custom, "Custom west")
            cfg = RunnerConfig(default_provider=provider, stage_timeout_sec=180, archive_agent_on_done=True)
            config = root / "repos.json"
            config.write_text(json.dumps({
                "version": 1,
                "defaults": {"runner": cfg.to_dict(), "notifications": {"desktop_notify": False},
                             "queue": {"state_dir": str(root / "queue")}},
                "repos": {name: {"root": str(path)} for name, path in roots.items()},
            }))
            design = root / "design.md"
            design.write_text(_VALID_DESIGN_MD)

            def start(prompt, title):
                aid = runner.launch(AgentLaunchSpec(str(home), prompt, title, provider, workspace_id=home_ws))
                self.assertEqual(runner.wait(aid, 180).status, "idle")
                self.assertEqual(runner.inspect(aid).raw["Cwd"], str(home))
                return aid

            receiver = start("Reply OK only. No tools.", "Receiver")
            # Let the provider supply its own native PASEO_AGENT_ID to init.
            cases = (("east", ["--notify-agent", receiver]), ("west", ["--no-notify-agent"]),
                     ("east", ["--management-mode", "project"]))
            script = root / "create.sh"
            commands = ["set -eu", 'test -n "$PASEO_AGENT_ID"', f"pwd -P > {root}/home.pwd"]
            for i, (name, flags) in enumerate(cases):
                args = ["env", "PYTHONPATH=" + os.environ["PYTHONPATH"], sys.executable, "-m",
                        "factory.cli", "init", "--config", str(config), "--repo", name,
                        "--title", "Smoke", "--design-file", str(design), *flags]
                commands.append(f"{shlex.join(args)} > {root}/init-{i}.json")
            script.write_text("\n".join(commands))
            home_id = start(f"Run exactly once in the initial directory: sh {script}\nThen finish.", "Home")
            self.assertNotEqual(receiver, home_id)
            self.assertEqual((root / "home.pwd").read_text().strip(), str(home))
            modes = ("conversation", "conversation", "project")
            stores = []
            for i, ((name, _), caller) in enumerate(zip(cases, [receiver, None, home_id], strict=True)):
                data = json.loads((root / f"init-{i}.json").read_text())
                self.assertEqual((data["origin_agent_id"], data["caller_agent_id"]), (home_id, caller))
                self.assertEqual(data["management_mode"], modes[i])
                path = roots[name] / ".factory" / "runs" / data["run_id"]
                self.assertEqual(data["run_dir"], str(path))
                _cli(config, "freeze", "--run", path)
                stores.append(RunStore(path))
                self.assertEqual(stores[-1].load_state().management_mode, modes[i])

            def run(store):
                name = store.load_state().repo_name
                repo = RepoConfig(name, str(roots[name]), runner=cfg, desktop_notify=False)
                return FactoryEngine(store, repo, runner, None).run_until_pause()

            archive_stage = runner.archive_stage
            before = set()
            launch_attempts = []
            invoke = subprocess.run

            def observe_attempts(args, *pos, **kw):
                if args[:2] == [runner.binary, "run"]:
                    launch_attempts.append(args[args.index("--workspace") + 1])
                return invoke(args, *pos, **kw)

            def observe_archive(aid):
                member, = [a for a in runner.list_agents() if a.id == aid]
                self.assertIsNone(member.archived_at)
                disk, = [s for s in (store.load_state() for store in stores)
                         if s.run_id == member.labels["factory_run"] and s.worktree_path == member.cwd]
                self.assertEqual(disk.state, State.IMPLEMENTING)
                row, = disk.stage_archives
                self.assertEqual((row.agent_id, row.decision, row.paseo), (aid, "eligible", "archiving"))
                self.assertEqual(json.loads(Path(row.result_path).read_text())["status"], "passed")
                before.add(aid)
                return archive_stage(aid)

            with (
                patch("factory.engine_dispatch.render_stage_brief", _engine_brief),
                patch.object(runner, "create_project", wraps=runner.create_project) as register,
                patch.object(runner, "archive_stage", side_effect=observe_archive) as archive,
                patch.object(subprocess, "run", observe_attempts),
                patch.object(runner, "send_message", wraps=runner.send_message) as send,
                ThreadPoolExecutor(3) as pool,
            ):
                states = list(pool.map(run, stores))
            self.assertEqual([s.state for s in states], [State.WAITING_HUMAN] * 3)
            self.assertEqual(archive.call_count, 3)
            self.assertEqual(register.call_count, 1)
            self.assertEqual(Path(register.call_args.args[0]), roots["east"])
            projects = {p.path: p for p in runner.list_projects()}
            self.assertEqual(projects[str(roots["west"])].id, custom)
            self.assertEqual(projects[str(roots["west"])].name, "Custom west")
            workspaces = {w.id: w for w in runner.list_workspaces()}
            run_ids = [s.run_id for s in states]
            workspace_ids = [s.paseo_workspace.workspace_id for s in states]
            self.assertEqual(len(set(workspace_ids)), len(run_ids))
            self.assertCountEqual(launch_attempts, workspace_ids * 2)
            print("launch attempts", launch_attempts, "registration requests", register.call_count)
            self.assertEqual(set(workspaces), {home_ws, *workspace_ids})
            self.assertNotEqual(workspaces[workspace_ids[0]].title, workspaces[workspace_ids[2]].title)
            self.assertEqual(len({s.worktree_path for s in states}), 3)
            members = {a.id: a for a in runner.list_agents()}
            self.assertEqual(set(members), {home_id, receiver, *(a for s in states for a in s.paseo_workspace.agent_ids)})
            self.assertEqual(len(members), 8)
            observed_parent_ids = set()
            for store, state, mode in zip(stores, states, modes, strict=True):
                self.assertEqual(store.load_state().management_mode, mode)
                binding = state.paseo_workspace
                ws = workspaces[binding.workspace_id]
                self.assertEqual(binding.project_id, projects[str(roots[state.repo_name])].id)
                self.assertEqual((ws.path, ws.title, ws.background), (state.worktree_path, binding.title, False))
                plan, impl = store.load_state().stage_archives
                self.assertEqual([plan.agent_id, impl.agent_id], binding.agent_ids)
                self.assertEqual((plan.paseo, impl.decision), ("confirmed", "held"))
                self.assertIn(plan.agent_id, before)
                self.assertTrue(plan.receipt)
                self.assertEqual(members[plan.agent_id].archived_at, plan.receipt)
                self.assertIsNone(members[impl.agent_id].archived_at)
                for row, stage in ((plan, "planning"), (impl, "implementing")):
                    member = members[row.agent_id]
                    raw = runner.inspect(row.agent_id).raw
                    observed_parent_ids.add(raw["ParentAgentId"])
                    self.assertEqual((raw["Id"], member.workspace_id), (row.agent_id, ws.id))
                    self.assertEqual(member.labels["factory_dispatch"], row.token)
                    self.assertEqual(member.labels["factory_stage"], stage)
                    pwd, marker = (store.results_dir / f"{stage}-r1.json.pwd").read_text().splitlines()
                    self.assertEqual({pwd, raw["Cwd"], member.cwd}, {ws.path})
                    self.assertEqual(marker, f"{state.run_id}-{stage.upper()}-1")
                    print("stage", state.run_id, ws.id, row.agent_id, raw["ParentAgentId"], pwd, row.paseo)
            self.assertEqual(observed_parent_ids, {home_id})
            with patch.dict(os.environ, {"PASEO_AGENT_ID": home_id}):
                overview = _cli(config, "overview", "--budgets")
                self.assertCountEqual(
                    [(r["run_dir"], r["management_mode"]) for r in overview["runs"]],
                    [(str(s.run_dir), mode) for s, mode in zip(stores, modes, strict=True)],
                )
                self.assertEqual(_cli(config, "overview", "--repo", "west")["count"], 1)
            with patch.dict(os.environ, {"PASEO_AGENT_ID": receiver}):
                self.assertEqual(_cli(config, "overview")["count"], 0)
            self.assertEqual(send.call_count, 6)
            for target, index in ((receiver, 0), (home_id, 2)):
                notified_id = run_ids[index]
                expected = [c.args[1] for c in send.call_args_list if c.args[0] == target]
                _assert_callbacks(self, expected, modes[index], states[index])
                self.assertEqual(runner.wait(target, 180).status, "idle")
                data = _control(runner, "logs", target, "--filter", "user_message")
                received = [i["text"] for i in data["items"] if i["text"].startswith("[factory-notify]")]
                self.assertTrue(sorted(received) == sorted(expected), "Receipt differs from actual callback payloads")
                _assert_callbacks(self, received, modes[index], states[index])
                self.assertTrue(all(len(m) <= 1500 for m in received))
                print("recipient", target, notified_id, len(received), flush=True)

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
                    self.assertEqual(inspected.raw["ParentAgentId"], source)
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
