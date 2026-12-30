"""Read-only delivery CLI against disposable real Git repositories."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.delivery_contract import digest
from tests.delivery_fixtures import materials, mutate, one, review_for, three, three_materials
from tests.test_cli_e2e import _init_git_repo, _invoke_cli, _run_git


class DeliveryCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = _init_git_repo(self.root / "repo")
        _run_git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.design = self.root / "design.md"
        self.design.write_bytes(materials()[1])
        entry = {"root": str(self.repo), "commands": {"verify": ["touch", str(self.root / "ran")]}}
        self.config = self.save(
            "repos",
            {
                "defaults": {"queue": {"state_dir": str(self.root / "queue")}},
                "repos": {"factory": entry, "alias": dict(entry, commands={"verify": None})},
            },
        )

    def save(self, name, data):
        path = self.root / (name + ".json")
        path.write_text(json.dumps(data), encoding="utf8")
        return path

    def snapshot(self):
        return {
            p: p.readlink() if p.is_symlink() else p.read_bytes() if p.is_file() else None
            for p in self.root.rglob("*")
        }

    def call(self, *args, command="delivery-preview"):
        before = self.snapshot()
        with (
            patch("factory.cli.create_runner", side_effect=AssertionError),
            patch("factory.cli.create_scm_adapter", side_effect=AssertionError),
        ):
            result = _invoke_cli(
                [
                    command,
                    "--design-file",
                    str(self.design),
                    "--config",
                    str(self.config),
                    *map(str, args),
                ]
            )
        self.assertEqual(before, self.snapshot())
        return result

    def run_plan(self, request, proposal, review=None):
        extra = ["--review", self.save("review", review)] if review else []
        return self.call(
            "--request",
            self.save("request", request),
            "--proposal",
            self.save("proposal", proposal),
            *extra,
        )

    def reject(self, result, code, location):
        rc, out, _ = result
        self.assertEqual((rc, out.get("error_code")), (1, code), out)
        self.assertIn(location, out["message"])
        self.assertFalse(out["dispatchable"])

    def test_new_file_cannot_also_be_directory(self):
        paths = ["newfeature", "newfeature/code.py"]
        request = mutate(materials()[0], "targets.0.paths", paths)
        proposal = mutate(one(), "single.paths", paths)
        with self.subTest(stage="freeze"):
            result = self.call("--request", self.save("req", request), command="delivery-freeze")
            self.reject(result, "INVALID_PATH", "newfeature")
        with self.subTest(stage="preview"):
            self.reject(self.run_plan(request, proposal), "INVALID_PATH", "newfeature")

    def test_import_rechecks_conflicts_across_units(self):
        request, proposal = three_materials()[0], three()
        paths = ["newfeature/test.py", "newfeature/code.py"]
        request["targets"][0]["paths"].extend(paths)
        for unit, path in zip(proposal["units"], paths, strict=False):
            unit["paths"].append(path)
        rc, fresh, _ = self.run_plan(request, proposal)
        self.assertEqual(rc, 0, fresh)
        rc, envelope, _ = self.call(
            "--request", self.save("req", request), command="delivery-freeze"
        )
        self.assertEqual(rc, 0, envelope)
        frozen = envelope["frozen"]
        frozen["targets"][0]["paths"][-2] = "newfeature"
        proposal["units"][0]["paths"][-1] = "newfeature"
        del frozen["freeze_sha256"]
        frozen["freeze_sha256"] = digest(frozen)
        result = self.call(
            "--frozen",
            self.save("frozen", envelope),
            "--expected-freeze-sha256",
            frozen["freeze_sha256"],
            "--proposal",
            self.save("proposal", proposal),
        )
        self.reject(result, "INVALID_PATH", "newfeature")

    def test_preview_has_no_side_effects(self):
        rc, out, raw = self.run_plan(materials()[0], one())
        self.assertEqual(rc, 0, out)
        self.assertEqual((out["boundary"], out["dispatchable"]), ("deferred_to_audit", False))
        self.assertTrue(out["pending"]["review"])
        self.assertLessEqual(len(raw.splitlines()), 30)

    def test_import_matches_request(self):
        req = three_materials()[0]
        rc, fresh, _ = self.run_plan(req, three())
        self.assertEqual(rc, 0, fresh)
        self.assertEqual(fresh["plan"]["roots"], ["A", "C"])
        self.assertEqual((fresh["boundary"], fresh["dispatchable"]), ("review_required", False))
        rc, frozen, raw = self.call("--request", self.save("req", req), command="delivery-freeze")
        self.assertEqual(rc, 0, frozen)
        self.assertNotIn('"touch"', raw)
        path = self.root / "frozen.json"
        path.write_text(raw, encoding="utf8")
        args = ["--frozen", path, "--proposal", self.save("p", three())]
        self.assertEqual(self.call(*args)[0], 2)
        args.append("--expected-freeze-sha256")
        self.reject(self.call(*args, "0" * 64), "FREEZE_MISMATCH", "freeze")
        self.assertEqual(self.call(*args, frozen["frozen"]["freeze_sha256"])[1], fresh)
        review = review_for(fresh["plan"])
        rc, reviewed, _ = self.run_plan(req, three(), review)
        self.assertEqual(
            (rc, reviewed["boundary"], reviewed["dispatchable"]), (0, "reviewed", False)
        )
        self.reject(
            self.run_plan(req, three(), dict(review, reviewer_id="planner")),
            "SELF_REVIEW",
            "reviewer",
        )
        review["edges"][0]["needed"] = False
        self.reject(self.run_plan(req, three(), review), "FALSE_DEPENDENCY", "edges")

    def test_freeze_output_limit_includes_envelope_escaping_and_newline(self):
        limit = 4 * 1024 * 1024
        request = materials()[0]
        request["intent"] = "中\u2028文\u0085行\u2029尾"
        path = self.root / "request.json"

        def freeze():
            path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf8")
            self.assertLess(path.stat().st_size, limit)
            return self.call("--request", path, command="delivery-freeze")

        rc, _, raw = freeze()
        self.assertEqual(rc, 0)
        request["intent"] += "a" * (limit - len(raw.encode()))
        rc, out, raw = freeze()
        self.assertEqual(rc, 0)
        self.assertEqual(len(raw.encode()), limit)
        frozen = self.root / "frozen.json"
        frozen.write_bytes(raw.encode())
        rc, _, _ = self.call(
            "--frozen",
            frozen,
            "--expected-freeze-sha256",
            out["frozen"]["freeze_sha256"],
            "--proposal",
            self.save("proposal", one()),
        )
        self.assertEqual(rc, 0)
        request["intent"] += "b"
        rc, out, _ = freeze()
        self.assertEqual((rc, out.get("error_code")), (1, "INVALID_INPUT"))
        self.assertNotIn("frozen", out)
        self.assertIn("4 MiB", out["message"])

    def test_invalid_plans(self):
        req = three_materials()[0]
        self.reject(
            self.run_plan(req, mutate(three(), "units", three()["units"][:2])),
            "UNCOVERED_AC",
            "AC3",
        )
        self.reject(
            self.run_plan(req, mutate(three(), "units.2.paths", ["outside"])),
            "OUT_OF_SCOPE",
            "outside",
        )
        req["checks"]["publish"] = dict(
            repo="factory", criterion="AC2", kind="test", target="test_publish"
        )
        p = three()
        p["units"][1]["provides"] = ["publish"]
        p["units"][0]["after"] = [dict(unit="B", uses="发布结果", check="publish")]
        self.reject(self.run_plan(req, p), "CYCLIC_DEPENDENCY", "after")

    def test_single_review_rejects_bundling(self):
        req = materials()[0]
        rc, out, _ = self.run_plan(req, one())
        self.assertEqual(rc, 0, out)
        review = review_for(out["plan"])
        review["units"][0]["outcomes"].append("新目标")
        self.reject(self.run_plan(req, one(), review), "BUNDLED_OUTCOMES", "outcomes")

    def test_registry_and_base(self):
        req = materials()[0]
        self.reject(
            self.run_plan(mutate(req, "targets.0.repo", str(self.repo)), one()),
            "UNKNOWN_REPO",
            "repo",
        )
        self.reject(
            self.run_plan(mutate(req, "targets.0.repo", "alias"), one()), "INVALID_VERIFY", "verify"
        )
        req["targets"].append(dict(req["targets"][0], repo="alias"))
        self.reject(self.run_plan(req, one()), "REPO_ALIAS", "alias")
        _run_git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        self.reject(self.run_plan(materials()[0], one()), "INVALID_BASE", "origin/main")

    def test_unsafe_paths(self):
        req = materials()[0]
        (self.repo / "factory").symlink_to(self.root)
        self.reject(self.run_plan(req, one()), "FORBIDDEN_PATH", "recovery")
        link = self.root / "linked"
        link.symlink_to(self.root / ".env.private")
        self.reject(
            self.call("--request", link, "--proposal", self.save("p", one())),
            "INVALID_INPUT",
            "request",
        )
        link.unlink()
        link.symlink_to(self.config)
        self.config = link
        self.reject(self.run_plan(req, one()), "INVALID_CONFIG", "config")

    def test_override_symlink(self):
        folder = self.repo / ".factory"
        folder.mkdir()
        (folder / "repo.json").symlink_to(self.save("override", {}))
        self.reject(self.run_plan(materials()[0], one()), "INVALID_CONFIG", "config")

    def test_strict_inputs(self):
        req = self.save("req", materials()[0])
        p = self.root / "proposal"
        for raw in (b'{"a":1,"a":2}', b'{"a":NaN}', b"\xff", b"[]"):
            p.write_bytes(raw)
            self.reject(self.call("--request", req, "--proposal", p), "INVALID_INPUT", "proposal")
        self.reject(
            self.run_plan(materials()[0], dict(one(), review={})), "INVALID_FIELDS", "proposal"
        )

    def test_no_git_environment_redirect(self):
        other = _init_git_repo(self.root / "other")
        with patch.dict("os.environ", {"GIT_DIR": str(other / ".git")}):
            result = self.run_plan(materials()[0], one())
            self.reject(result, "INVALID_BASE", "Git")

    def test_unicode_separators_keep_stdout_compact(self):
        rc, out, _ = self.run_plan(materials()[0], dict(one(), reason="a\u2028" * 40 + "b"))
        self.assertEqual(rc, 0, out)

    def test_paths_must_designate_files(self):
        import os

        os.mkfifo(self.repo / "pipe")
        for path in ["tests", "README.md/child", "pipe"]:
            with self.subTest(path=path):
                req = mutate(materials()[0], "targets.0.paths", [path])
                proposal = mutate(one(), "single.paths", [path])
                self.reject(self.run_plan(req, proposal), "FORBIDDEN_PATH", path)

    def test_lookalike_local_branch_does_not_replace_remote_ref(self):
        _run_git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        _run_git(self.repo, "update-ref", "refs/heads/refs/remotes/origin/main", "HEAD")
        self.reject(self.run_plan(materials()[0], one()), "INVALID_BASE", "origin/main")

    def test_registered_subdirectory_cannot_borrow_parent_identity(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["repos"]["factory"]["root"] = str(self.repo / "tests")
        self.config = self.save("subdir", config)
        self.reject(self.run_plan(materials()[0], one()), "INVALID_BASE", "factory")

    def test_pin_links_are_rejected_even_when_absent_locally(self):
        import subprocess

        def plumbing(*args, data):
            return (
                subprocess.check_output(["git", "-C", str(self.repo), *args], input=data.encode())
                .decode()
                .strip()
            )

        blob = plumbing("hash-object", "-w", "--stdin", data="../outside")
        tree = plumbing("mktree", data=f"120000 blob {blob}\tfactory\n100644 blob {blob}\tplain\n")
        actor = "Test <test@example.com> 1700000000 +0000"
        pin = plumbing(
            "hash-object",
            "-t",
            "commit",
            "-w",
            "--stdin",
            data=f"tree {tree}\nauthor {actor}\ncommitter {actor}\n\nfixture\n",
        )
        _run_git(self.repo, "update-ref", "refs/remotes/origin/main", pin)
        for path in ("factory/recovery.py", "factory", "plain/child"):
            with self.subTest(path=path):
                req = mutate(materials()[0], "targets.0.paths", [path])
                proposal = mutate(one(), "single.paths", [path])
                self.reject(self.run_plan(req, proposal), "FORBIDDEN_PATH", path)
        req = mutate(materials()[0], "targets.0.paths", ["plain", "new/file"])
        proposal = mutate(one(), "single.paths", ["plain", "new/file"])
        self.assertEqual(self.run_plan(req, proposal)[0], 0)
