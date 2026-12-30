import multiprocessing
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from factory.engine_workspace import ensure_workspace, verify_binding
from factory.models import DesignRef, IntakeSource, IntakeSpec, RepoConfig, RunState, TargetRepoRef
from factory.runner.base import RunnerError
from factory.runner.paseo import PaseoRunner
from factory.runner.paseo_payloads import Project, Workspace
from factory.store import RunStore


class Inventory:
    def __init__(self):
        self.projects = []
        self.registrations = []
        self.workspaces = []
        self.target = "daemon"
        self.fail = None

    def target_key(self, *, registration=False):
        return self.target

    def check_workspace_support(self):
        pass

    def list_projects(self):
        return list(self.projects)

    def create_project(self, path):
        self.registrations.append(str(path))
        if self.fail == "registration":
            raise TimeoutError
        self.projects.append(Project("P", str(path), "自定义"))
        if self.fail == "registered":
            raise TimeoutError
        return "P"

    def list_workspaces(self):
        return list(self.workspaces)

    def create_workspace(self, project_id, path, title):
        project = next(p for p in self.projects if p.id == project_id)
        wid = "W" + str(len(self.workspaces))
        self.workspaces.append(
            Workspace(wid, None, str(path), title, False, project.name, status="done")
        )
        if self.fail == "created":
            raise TimeoutError
        return wid


def bind(args, runner, barrier, errors):
    barrier.wait(timeout=10)
    try:
        ensure_workspace(*args, runner)
    except RunnerError as exc:
        errors.append(exc.code)


class BindingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.main = self.base / "repo"
        self.alias = self.base / "alias"
        self.alias.symlink_to(self.main)
        self.twin = self.base / "twin"
        for root in (self.main, self.twin):
            subprocess.run(
                ["git", "init", "-q", "-b", "main", root], check=True, capture_output=True
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    root,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=t@example.com",
                    "commit",
                    "-q",
                    "--no-gpg-sign",
                    "--allow-empty",
                    "-m",
                    "fixture",
                ],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", root, "remote", "add", "origin", "/shared"],
                check=True,
                capture_output=True,
            )
        self.runner = Inventory()
        self.args = self.run_args("a", self.alias)
        self.store, self.cfg, self.intake, self.state = self.args

    def run_args(self, name, root):
        wt = self.base / name
        subprocess.run(
            ["git", "-C", root, "worktree", "add", "-q", "-b", name, wt],
            check=True,
            capture_output=True,
        )
        cfg = RepoConfig(name, str(root))
        cfg.runner.default_provider = name
        intake = IntakeSpec(
            name,
            "",
            IntakeSource(),
            TargetRepoRef(name, str(root.resolve())),
            "  同名  \n 任务 ",
            "",
            DesignRef("spec"),
        )
        state = RunState(name, name, branch=name, worktree_path=str(wt))
        store = RunStore(self.base / ("store-" + name))
        store.save_state(state)
        return store, cfg, intake, state

    def restart(self):
        return ensure_workspace(
            self.store, self.cfg, self.intake, self.store.load_state(), self.runner
        )

    def test_home_alias_shares_pending_registration_but_not_ownership(self):
        home = self.base / "daemon"
        home.mkdir()
        link = self.base / "link"
        link.symlink_to(home)

        def select(path):
            adapter = PaseoRunner(home=str(path))
            self.runner.target_key = adapter.target_key

        select(link)
        self.runner.fail = "registration"
        with self.assertRaises(RunnerError):
            self.restart()
        select(home)
        self.runner.fail = None
        other = self.run_args("b", self.main)
        with self.assertRaisesRegex(RunnerError, "PASEO_BINDING_UNCERTAIN"):
            ensure_workspace(*other, self.runner)
        self.assertEqual(self.runner.registrations, [str(self.main)])
        select(self.base / "separate")
        ensure_workspace(*self.run_args("c", self.main), self.runner)
        self.assertEqual(len(self.runner.registrations), 2)
        select(link)
        original = self.restart()
        self.assertEqual(self.restart().workspace_id, original.workspace_id)
        select(home)
        with self.assertRaisesRegex(RunnerError, "PASEO_BINDING_INVALID"):
            self.restart()
        self.assertEqual(len(self.runner.workspaces), 2)

    def test_existing_alias_custom_name_and_remote_twin(self):
        self.runner.projects = [
            Project("T", str(self.twin), "repo"),
            Project("L", str(self.alias), "自定义"),
        ]
        ws = self.restart()
        self.assertEqual((ws.project_id, ws.root, ws.title), ("L", str(self.main), "🏭 同名 任务"))
        self.assertEqual(self.runner.registrations, [])
        self.assertEqual(self.restart().workspace_id, "W0")
        self.assertEqual(len(self.runner.workspaces), 1)

    def test_independent_same_remote_registers(self):
        self.runner.projects.append(Project("T", str(self.twin), "twin"))
        self.assertEqual(self.restart().project_id, "P")
        self.assertEqual(self.runner.registrations, [str(self.main)])

    def concurrent_runs(self):
        ctx = multiprocessing.get_context("spawn")
        args2 = self.run_args("b", self.main)
        with ctx.Manager() as manager:
            for key in ("projects", "registrations", "workspaces"):
                setattr(self.runner, key, manager.list())
            barrier, errors = ctx.Barrier(2), manager.list()
            processes = [
                ctx.Process(target=bind, args=(args, self.runner, barrier, errors))
                for args in (self.args, args2)
            ]
            for proc in processes:
                proc.start()
            for proc in processes:
                proc.join(20)
                self.assertEqual(proc.exitcode, 0)
            self.assertEqual(list(self.runner.registrations), [str(self.main)])
            return (
                list(errors),
                self.store.load_state().paseo_workspace,
                args2[0].load_state().paseo_workspace,
            )

    def test_two_processes_same_title_first_registration(self):
        errors, a, b = self.concurrent_runs()
        self.assertEqual(errors, [])
        self.assertEqual(a.project_id, b.project_id)
        self.assertNotEqual(a.path, b.path)
        self.assertNotEqual(a.workspace_id, b.workspace_id)
        self.assertNotEqual(a.title, b.title)
        self.assertTrue(a.title == "🏭 同名 任务 · ca9781" or b.title == "🏭 同名 任务 · 3e23e8")

    def test_registration_timeout_blocks_another_process(self):
        self.runner.fail = "registration"
        errors, a, b = self.concurrent_runs()
        self.assertEqual(errors, ["PASEO_BINDING_UNCERTAIN"] * 2)
        for pending in (a, b):
            self.assertTrue(pending and pending.error and pending.recovery)

    def test_registration_timeout_reconciles(self):
        self.runner.fail = "registered"
        self.assertEqual(self.restart().workspace_id, "W0")
        self.assertEqual(self.runner.registrations, [str(self.main)])

    def test_timeout_restart_without_receipt(self):
        self.runner.fail = "created"
        for _ in range(2):
            with self.assertRaises(RunnerError) as err:
                self.restart()
            self.assertEqual(err.exception.code, "PASEO_BINDING_UNCERTAIN")
            ws = self.store.load_state().paseo_workspace
            self.assertTrue(ws.error and ws.recovery)
            self.assertIsNone(ws.receipt_id)
        self.assertEqual(len(self.runner.workspaces), 1)

    def interrupt_save(self, phase):
        save = self.store.save_state

        def crash(state):
            ws = state.paseo_workspace
            if ws.receipt_id and ws.phase == phase:
                raise SystemExit
            save(state)

        self.store.save_state = crash
        with self.assertRaises(SystemExit):
            self.restart()
        self.store.save_state = save

    def test_crash_after_receipt(self):
        self.interrupt_save("bound")
        self.assertEqual(self.store.load_state().paseo_workspace.phase, "creating")
        ws = self.restart()
        self.assertEqual((ws.workspace_id, ws.receipt_id), ("W0", "W0"))
        self.assertEqual(len(self.runner.workspaces), 1)

    def test_crash_before_receipt_persisted(self):
        self.interrupt_save("creating")
        with self.assertRaises(RunnerError):
            self.restart()
        self.assertEqual(len(self.runner.workspaces), 1)

    def test_local_creation_reported_as_git_worktree(self):
        binding = self.restart()
        ws = replace(self.runner.workspaces[0], isolation="worktree")
        self.runner.workspaces[0] = ws
        self.assertEqual(self.restart().workspace_id, binding.workspace_id)
        self.runner.workspaces[0] = replace(ws, path=str(self.main))
        with self.assertRaises(RunnerError):
            self.restart()

    def test_bound_drift_never_rebuilds(self):
        self.restart()
        original = self.runner.workspaces[0]
        for changes in (
            dict(path=str(self.main)),
            dict(background=True),
            dict(project_id="other"),
            dict(isolation="remote"),
            dict(id="W"),
            dict(project_name="other"),
        ):
            with self.subTest(changes=changes), self.assertRaises(RunnerError):
                self.runner.workspaces[0] = replace(original, **changes)
                self.restart()
        self.runner.workspaces[0] = original
        self.runner.projects.append(Project("twin", str(self.twin), "自定义"))
        with self.assertRaises(RunnerError):
            self.restart()
        self.runner.projects.pop()
        self.runner.target = "changed"
        with self.assertRaises(RunnerError):
            self.restart()
        self.runner.target = "daemon"
        self.assertIsNone(self.restart().error)
        state = self.store.load_state()
        state.paseo_workspace.workspace_id = None
        with self.assertRaises(RunnerError):
            verify_binding(state, self.cfg, self.runner)
        self.store.save_state(state)
        with self.assertRaises(RunnerError):
            self.restart()
        self.assertEqual(len(self.runner.workspaces), 1)
        self.assertEqual(len(self.runner.registrations), 1)

    def test_path_collision_including_background(self):
        self.runner.workspaces.append(
            Workspace("user", "X", self.state.worktree_path, "user", True)
        )
        with self.assertRaises(RunnerError):
            self.restart()
        self.assertEqual(len(self.runner.workspaces), 1)
        pending = self.store.load_state().paseo_workspace
        self.assertTrue(pending and pending.error and pending.recovery)
        self.runner.workspaces.clear()
        self.assertEqual(self.restart().phase, "bound")

    def test_retargeted_alias(self):
        self.restart()
        self.alias.unlink()
        self.alias.symlink_to(self.twin)
        with self.assertRaises(RunnerError):
            self.restart()
        self.assertEqual(len(self.runner.workspaces), 1)

    def test_wrong_git_identity_or_branch(self):
        subdir = self.base / "a" / "sub"
        subdir.mkdir()
        for path in (self.main, self.twin, subdir, self.base / "missing"):
            with self.subTest(path=path), self.assertRaises(RunnerError):
                self.state.worktree_path = str(path)
                self.state.branch = "main"
                ensure_workspace(*self.args, self.runner)
        self.state.worktree_path = str(self.base / "a")
        self.state.branch = "other"
        with self.assertRaises(RunnerError):
            ensure_workspace(*self.args, self.runner)
        self.assertEqual(self.runner.registrations, [])
        self.assertEqual(self.runner.workspaces, [])

    def test_receipt_must_not_identify_existing_workspace(self):
        self.runner.workspaces.append(Workspace("W1", "P", str(self.main), "user", False))
        create = self.runner.create_workspace

        def reuse(*args):
            self.runner.workspaces.clear()
            self.runner.workspaces.append(Workspace("other", "P", str(self.main), "other", False))
            return create(*args)

        self.runner.create_workspace = reuse
        with self.assertRaises(RunnerError):
            self.restart()
        with self.assertRaises(RunnerError):
            self.restart()

    def test_duplicate_project_path_rejected(self):
        self.runner.projects.extend(
            [Project("T", str(self.alias), "A"), Project("L", str(self.main), "B")]
        )
        with self.assertRaises(RunnerError):
            self.restart()
        self.assertEqual(self.runner.workspaces, [])

    def test_wrong_intake_or_factory_path(self):
        self.intake.target_repo.root = str(self.twin)
        with self.assertRaises(RunnerError):
            self.restart()
        self.intake.target_repo.root = str(self.main)
        self.state.created_worktree_by_factory = True
        with self.assertRaises(RunnerError):
            ensure_workspace(*self.args, self.runner)
        self.assertEqual(self.runner.registrations, [])

    def test_bound_project_disappears(self):
        self.restart()
        self.runner.projects.clear()
        with self.assertRaises(RunnerError):
            self.restart()
        self.assertEqual(len(self.runner.registrations), 1)

    def test_git_environment_cannot_redirect_checkout(self):
        from unittest.mock import patch

        with (
            patch.dict("os.environ", {"GIT_WORK_TREE": str(self.main)}),
            self.assertRaises(RunnerError),
        ):
            self.restart()
        self.assertEqual(len(self.runner.registrations), 0)

    def test_project_path_with_missing_component_is_not_proof(self):
        self.runner.projects = [Project("X", str(self.main / "missing" / ".."), "自定义")]
        with self.assertRaises(RunnerError):
            self.restart()
        self.assertEqual(self.runner.workspaces, [])

    def test_linked_configuration_root_cannot_be_run_checkout(self):
        self.cfg.root = self.state.worktree_path
        with self.assertRaises(RunnerError):
            self.restart()
        self.assertEqual(self.runner.registrations, [])

    def test_linked_intake_root_cannot_be_run_checkout(self):
        second_alias = self.base / "second_alias"
        second_alias.symlink_to(self.state.worktree_path)
        self.intake.target_repo.root = str(second_alias)
        with self.assertRaises(RunnerError):
            self.restart()
        self.assertEqual(self.runner.registrations, [])

    def test_first_validation_failure_persists_and_can_be_corrected(self):
        for key in ("branch", "worktree_path", "root"):
            with self.subTest(key=key):
                self.runner = Inventory()
                self.store, self.cfg, self.intake, self.state = self.run_args(key, self.main)
                obj = self.intake.target_repo if key == "root" else self.state
                original = getattr(obj, key)
                value = str(self.twin) if key == "root" else "bad"
                setattr(obj, key, value)
                self.store.save_state(self.state)
                with self.assertRaises(RunnerError):
                    self.restart()
                recovered = self.store.load_state()
                ws = recovered.paseo_workspace
                self.assertIsNotNone(ws)
                self.assertEqual(ws.error, "PASEO_BINDING_INVALID")
                self.assertIn("resume", ws.recovery)
                self.assertIsNone(ws.receipt_id)
                self.assertIsNone(ws.project_id)
                self.assertIsNone(ws.workspace_id)
                self.assertEqual(self.runner.registrations, [])
                if key == "root":
                    self.intake.target_repo.root = original
                else:
                    setattr(recovered, key, original)
                    self.store.save_state(recovered)
                self.assertEqual(self.restart().phase, "bound")
                self.assertIsNone(self.store.load_state().paseo_workspace.error)

    def test_invalid_phase_with_ownership_evidence_never_recreates(self):
        self.cfg.root = str(self.twin)
        with self.assertRaises(RunnerError):
            self.restart()
        state = self.store.load_state()
        self.assertIsNotNone(state.paseo_workspace)
        state.paseo_workspace.receipt_id = "W"
        self.store.save_state(state)
        self.cfg.root = str(self.main)
        with self.assertRaises(RunnerError):
            self.restart()
        self.assertEqual(self.runner.registrations, [])
