import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.cmd_runner import CancellableCommand
from factory.runner.paseo import PaseoRunner, progress_command
from factory.watchdog import spawn_detached_supervisor


class RuntimeCwdTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        caller = self.root / "worktree"
        caller.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(caller)
        caller.rmdir()

    def test_detach_can_load_factory_after_caller_directory_is_removed(self):
        run = self.root / "run"
        # Exercise the real bootstrap interpreter without starting a long-lived worker.
        probe = "import os; os.getcwd(); import factory.cli; print(123)"
        with patch("factory.watchdog._DETACH_BOOT", probe), patch.dict(os.environ, PYTHONPATH=""):
            pid, _ = spawn_detached_supervisor(run)
        self.assertEqual(pid, 123)

    def test_paseo_can_getcwd_after_caller_directory_is_removed(self):
        runner = PaseoRunner(binary=sys.executable)
        for command in (None, CancellableCommand()):
            with self.subTest(cancellable=command is not None):
                token = progress_command.set(command)
                try:
                    result = runner._run_cli(["-c", "import os; print(os.getcwd())"], context="send", timeout=5)
                finally:
                    progress_command.reset(token)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertTrue(Path((result.stdout or result.stderr).strip()).is_absolute())
