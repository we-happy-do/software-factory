"""v1 repository evidence registration and file isolation."""

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from factory import git_ops, ui_store
from factory.models import RepoConfig, RunState, UIEvidenceConfig
from factory.store import RunStore
from tests import ui_fixtures as fixture
from tests.test_git_ops import _git, _init_repo_with_origin


class TestUIStore(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        _, self.wt = _init_repo_with_origin(self.root)
        self.store = RunStore(self.root / "run")
        self.store.ensure_layout()
        self.cfg = RepoConfig("demo", str(self.wt), ui_evidence=UIEvidenceConfig(protocol_version=1))
        self.ctx = SimpleNamespace(store=self.store, repo_cfg=self.cfg)
        self.state = RunState("run", "demo", worktree_path=str(self.wt))
        self.head = git_ops.current_head_sha(self.wt)
        self.stamp = self.wt / _git(self.wt, "rev-parse", "--git-path", "verify-pass-tree")
        self.stamp.write_text(git_ops.current_head_tree(self.wt))
        self.setup_capture("ok")

    def setup_capture(self, mode, cycle=1):
        self.cfg.commands["ui_evidence"] = [sys.executable, fixture.__file__, mode]
        self.directory = self.store.run_dir / "ui" / self.head / str(cycle) / "a0"
        self.request = dict(schema_version=1, run_id="run", base_sha=self.head, head_sha=self.head,
                            cycle=cycle, attempt=0, scope=fixture.scope(), criteria=["panel"],
                            design_context=[], changed_files=[], gaps=[], prior_plan_sha256=None)

    def capture(self, **kwargs):
        from factory.engine_ui import capture
        return capture(self.ctx, self.state, self.request, self.directory, **kwargs)

    def test_write_pins_directory_without_proc(self):
        root = self.store.run_dir
        active, saved, outside = root / "active", root / "saved", self.root / "outside"
        active.mkdir()
        outside.mkdir()
        real_open, real_is_dir = os.open, Path.is_dir

        def swap_after_open(path, *args, **kwargs):
            fd = real_open(path, *args, **kwargs)
            if path == "active":
                active.rename(saved)
                active.symlink_to(outside)
            return fd

        def no_proc(path):
            return not path.is_relative_to("/proc") and real_is_dir(path)

        with patch.object(Path, "is_dir", no_proc), patch.object(os, "open", swap_after_open):
            ui_store.write_json(root, "active/request.json", {"id": 42})
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(ui_store.read_json(root, "saved/request.json"), {"id": 42})

    def test_failed_replace_removes_only_private_temp(self):
        root = self.store.run_dir
        target = root / "batch.json"
        target.mkdir()
        with self.assertRaises(OSError):
            ui_store.write_json(root, "batch.json", {"id": 42})
        self.assertTrue(target.is_dir())
        self.assertEqual(list(root.glob("*.tmp")), [])

    def test_optional_stamp_still_requires_clean_tree(self):
        self.stamp.unlink()
        self.assertTrue(git_ops.check_verify_stamp(self.wt, required=False)[0])
        (self.wt / "dirty").touch()
        self.assertFalse(git_ops.check_verify_stamp(self.wt, required=False)[0])

    def test_scope_rename(self):
        _git(self.wt, "mv", "README.md", "new")
        self.assertEqual(git_ops.change_scope(self.wt, "main"), (self.head, ["README.md", "new"]))

    def test_unexpected_context_never_reaches_command(self):
        self.request["repo_cfg"] = {"unexpected": "private"}
        with self.assertRaises(ValueError):
            self.capture()
        self.assertFalse(self.directory.exists())

    def test_symlinked_manifest_parent_rejected_on_resume(self):
        from factory.engine_ui import register
        self.capture()
        original = self.directory / "out"
        other = self.root / "moved"
        original.rename(other)
        original.symlink_to(other)
        with self.assertRaises((ValueError, OSError)):
            register(self.ctx, self.state, self.request, self.directory)

    def test_stamp_removal_is_detected(self):
        self.setup_capture("stamp")
        with self.assertRaisesRegex(ValueError, "印章"):
            self.capture()
        self.assertFalse(self.stamp.exists())

    def test_registered_only(self):
        batch = self.capture()
        self.assertEqual(len(batch["files"]), 6)
        self.assertEqual(batch["gaps"], [])
        self.assertEqual(_git(self.wt, "status", "--porcelain"), "")
        f = batch["files"][0]
        self.assertEqual(f["sha256"], hashlib.sha256(fixture.png(0)).hexdigest())
        (self.directory / "out/open-a.png").write_bytes(b"changed")
        self.assertEqual((self.store.run_dir / f["path"]).read_bytes(), fixture.png(0))
        with self.assertRaises((ValueError, OSError)):
            self.capture()

    def test_resume_only_registers(self):
        from factory.engine_ui import register
        def stop():
            raise InterruptedError
        with self.assertRaises(InterruptedError):
            self.capture(on_success=stop)
        self.assertFalse((self.directory / "batch.json").exists())
        batch = register(self.ctx, self.state, self.request, self.directory)
        self.assertEqual(len(batch["files"]), 6)

    def test_gap_and_exclusion(self):
        self.setup_capture("gap")
        batch = self.capture()
        self.assertEqual(len(batch["files"]), 5)
        self.assertEqual(batch["excluded"][0]["scene_id"], "other")
        self.assertEqual([(g["scene_id"], g["viewport_id"]) for g in batch["gaps"]], [("closed", "c")])

    def test_invalid_command_results(self):
        modes = ["version", "keys", "same", "dup", "conflict", "fail", "legacy", "missing", "dirty"]
        for i, mode in enumerate(modes):
            self.setup_capture(mode, i + 1)
            with self.subTest(mode=mode), self.assertRaises((ValueError, OSError)) as error:
                self.capture()
            self.assertNotIn("sensitive error", str(error.exception))

    def test_boundaries(self):
        from factory.ui_store import read_png
        root = self.root
        (root / "good.png").write_bytes(fixture.png(interlace=1))
        read_png(root, "good.png")
        (root / "link").symlink_to(root)
        (root / "file.png").symlink_to(root / "good.png")
        os.mkfifo(root / "pipe.png")
        (root / "fake.png").write_bytes(fixture.png())
        (root / "alias.png").hardlink_to(root / "fake.png")
        for name in ["../good.png", "/tmp/other.png", "./good.png", "link//good.png", "link\\good.png"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                read_png(root, name)
        for name in ["link/good.png", "file.png", "pipe.png", "fake.png", "alias.png"]:
            with self.subTest(name=name), self.assertRaises((ValueError, OSError)):
                read_png(root, name)
        (root / "run/good.png").write_bytes(fixture.png())
        with self.assertRaises((ValueError, OSError)):
            read_png(root / "link" / "run", "good.png")

    def test_invalid_png(self):
        from factory.ui_store import read_png
        data = fixture.png()
        for bad in [data[:8], data[:-1], data + b"x", data[:29] + bytes(4) + data[33:],
                    fixture.png(pixels=b""), fixture.png(pixels=b"\x05x"),
                    fixture.png(pixels=b"x" * 1000000), fixture.png(interlace=2),
                    data[:33] + fixture.chunk(b"IDAT", b"invalid") + data[-12:]]:
            (self.root / "fake.png").write_bytes(bad)
            with self.assertRaises(ValueError):
                read_png(self.root, "fake.png")

    def test_interrupted_snapshot_can_retry_without_overwriting(self):
        root = self.store.run_dir
        with patch.object(os, "fsync", side_effect=OSError("disk full")), self.assertRaises(OSError):
            ui_store.snapshot(root, "shot.png", b"image")
        self.assertFalse((root / "shot.png").exists())
        ui_store.snapshot(root, "shot.png", b"image")
        ui_store.snapshot(root, "shot.png", b"image")
        with self.assertRaises(ValueError):
            ui_store.snapshot(root, "shot.png", b"other")
        self.assertEqual((root / "shot.png").read_bytes(), b"image")

    def test_resume_after_link_before_temp_cleanup(self):
        root = self.store.run_dir
        with patch.object(os, "unlink", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            ui_store.snapshot(root, "shot.png", b"image")
        self.assertEqual((root / "shot.png").read_bytes(), b"image")
        ui_store.snapshot(root, "shot.png", b"image")
        self.assertEqual((root / "shot.png").stat().st_nlink, 1)
