"""Self-tests for pure-Python gate scripts, Git hooks, CI workflow, and ARCH guard helpers."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check as check_script  # noqa: E402
import check_pr_docs  # noqa: E402
import install_hooks  # noqa: E402
import verify as verify_script  # noqa: E402
import wiki_index  # noqa: E402


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


class TestWikiIndexAndPrDocs(unittest.TestCase):
    def test_wiki_index_write_and_check_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wiki_dir = Path(tmp) / "docs" / "wiki"
            wiki_dir.mkdir(parents=True)
            (wiki_dir / "alpha.md").write_text(
                "---\n"
                "title: Alpha Engine\n"
                "category: 架构与治理\n"
                "summary: Deterministic orchestrator overview\n"
                "---\n\n# Alpha\n",
                encoding="utf-8",
            )
            res_write = wiki_index.sync_wiki_index(wiki_dir, check=False)
            self.assertTrue(res_write.ok, res_write.errors)
            self.assertTrue(res_write.changed)
            self.assertTrue((wiki_dir / "index.md").is_file())

            res_check = wiki_index.sync_wiki_index(wiki_dir, check=True)
            self.assertTrue(res_check.ok, res_check.errors)
            self.assertFalse(res_check.changed)

            (wiki_dir / "index.md").write_text("# stale\n", encoding="utf-8")
            res_stale = wiki_index.sync_wiki_index(wiki_dir, check=True)
            self.assertFalse(res_stale.ok)

    def test_wiki_index_rejects_forbidden_keys_and_subdirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wiki_dir = Path(tmp) / "docs" / "wiki"
            (wiki_dir / "nested").mkdir(parents=True)
            (wiki_dir / "bad.md").write_text(
                "---\n"
                "title: Bad\n"
                "category: 架构与治理\n"
                "summary: Has forbidden key\n"
                "updated: 2026-12-28\n"
                "---\n\nBody\n",
                encoding="utf-8",
            )
            res = wiki_index.sync_wiki_index(wiki_dir, check=True)
            self.assertFalse(res.ok)
            joined = "\n".join(res.errors)
            self.assertIn("子目录", joined)
            self.assertIn("updated", joined)

    def test_evaluate_wiki_health_catches_broken_links_and_changelog_outside_fence(self) -> None:
        page_content = (
            "---\n"
            "title: Sample\n"
            "category: 架构与治理\n"
            "summary: Summary\n"
            "---\n\n"
            "```md\n## Changelog\n[not-a-link](./missing-in-fence.md)\n```\n\n"
            "See [real-missing](./does-not-exist.md).\n\n"
            "## 变更日志\n- bad\n"
        )
        expected_index = wiki_index.render_wiki_index(
            [wiki_index.WikiPageMeta("sample.md", "Sample", "架构与治理", "Summary")]
        )
        res = check_pr_docs.evaluate_wiki_health(
            wiki_files={"sample.md": page_content, "index.md": expected_index},
            repo_files={
                "docs/wiki/sample.md",
                "docs/wiki/index.md",
                "AGENTS.md",
                "README.md",
                "config/repos.example.json",
                "skills/factory-deliver/SKILL.md",
            },
        )
        self.assertFalse(res.ok)
        joined = "\n".join(res.violations)
        self.assertIn("does-not-exist.md", joined)
        self.assertNotIn("missing-in-fence.md", joined)
        self.assertIn("集中式历史小节", joined)

    def test_evaluate_pr_docs_zero_residue_and_draft_rfc_modes(self) -> None:
        valid_page = (
            "---\n"
            "title: Core\n"
            "category: 架构与治理\n"
            "summary: Core summary\n"
            "---\n\nBody\n"
        )
        idx = wiki_index.render_wiki_index(
            [wiki_index.WikiPageMeta("core.md", "Core", "架构与治理", "Core summary")]
        )
        base_repo_files = {
            "docs/wiki/core.md",
            "docs/wiki/index.md",
            "AGENTS.md",
            "README.md",
            "config/repos.example.json",
            "skills/factory-deliver/SKILL.md",
        }
        spec_path = "docs/superpowers/specs/2026-12-28-rfc.md"
        draft_spec = "---\nstatus: draft-rfc\n---\n\n# Draft\n"

        strict = check_pr_docs.evaluate_pr_docs(
            wiki_files={"core.md": valid_page, "index.md": idx},
            repo_files=base_repo_files | {spec_path},
            all_tracked_files=sorted(base_repo_files | {spec_path}),
            changed_files=[spec_path],
            spec_contents={spec_path: draft_spec},
            allow_draft_rfc=False,
        )
        self.assertFalse(strict.ok)

        rfc_ok = check_pr_docs.evaluate_pr_docs(
            wiki_files={"core.md": valid_page, "index.md": idx},
            repo_files=base_repo_files | {spec_path},
            all_tracked_files=sorted(base_repo_files | {spec_path}),
            changed_files=[spec_path],
            spec_contents={spec_path: draft_spec},
            allow_draft_rfc=True,
        )
        self.assertTrue(rfc_ok.ok, rfc_ok.violations)
        self.assertEqual(rfc_ok.draft_rfcs, [spec_path])

        rfc_with_code = check_pr_docs.evaluate_pr_docs(
            wiki_files={"core.md": valid_page, "index.md": idx},
            repo_files=base_repo_files | {spec_path},
            all_tracked_files=sorted(base_repo_files | {spec_path}),
            changed_files=[spec_path, "factory/cli.py"],
            spec_contents={spec_path: draft_spec},
            allow_draft_rfc=True,
        )
        self.assertFalse(rfc_with_code.ok)


class TestVerifyStampHooksAndCi(unittest.TestCase):
    def test_check_and_verify_cli_parsers(self) -> None:
        check_args = check_script.build_parser().parse_args(["--guards-only", "--skip-ruff"])
        self.assertTrue(check_args.guards_only)
        self.assertTrue(check_args.skip_ruff)

        verify_args = verify_script.build_parser().parse_args(["--skip-ruff", "--json-out", "out.json"])
        self.assertTrue(verify_args.skip_ruff)
        self.assertEqual(verify_args.json_out, "out.json")

    def test_verify_stamp_only_writes_on_clean_matching_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, _clean_git_env(), clear=True
        ):
            repo = Path(tmp)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "feat: init")

            tree_sha = verify_script.current_head_tree(repo)
            self.assertTrue(verify_script.is_working_tree_clean(repo))

            stamp = verify_script.write_verify_stamp(repo, expected_tree=tree_sha, started_clean=True)
            self.assertIsNotNone(stamp)
            assert stamp is not None
            self.assertEqual(stamp.read_text(encoding="utf-8").strip(), tree_sha)

            (repo / "dirty.txt").write_text("x\n", encoding="utf-8")
            self.assertIsNone(
                verify_script.write_verify_stamp(repo, expected_tree=tree_sha, started_clean=True)
            )

    def test_verify_json_summary_writes_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "summary.json"
            verify_script._write_json_summary(
                str(out_path),
                ok=False,
                started_clean=True,
                stamp_written=None,
                total_sec=1.23,
                steps=[{"name": "guards", "returncode": 1, "elapsed_sec": 0.5}],
            )
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertFalse(data["ok"])
            self.assertIsNone(data["stamp_written"])
            self.assertEqual(data["steps"][0]["returncode"], 1)

    def test_install_hooks_and_hook_shell_syntax(self) -> None:
        for hook_name in ("pre-commit", "pre-push"):
            hook_path = SCRIPTS_DIR / "git-hooks" / hook_name
            self.assertTrue(hook_path.is_file(), f"Missing {hook_path}")
            self.assertTrue(os.access(hook_path, os.X_OK), f"Hook not executable: {hook_path}")
            proc = subprocess.run(["bash", "-n", str(hook_path)], check=False)
            self.assertEqual(proc.returncode, 0, f"bash -n failed for {hook_path}")

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, _clean_git_env(), clear=True
        ):
            repo = Path(tmp)
            _git(repo, "init", "-b", "main")
            hooks_dir = repo / "scripts" / "git-hooks"
            hooks_dir.mkdir(parents=True)
            for name in ("pre-commit", "pre-push"):
                (hooks_dir / name).write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            install_hooks.install_hooks(repo)
            configured = _git(repo, "config", "--get", "core.hooksPath")
            self.assertEqual(configured, "scripts/git-hooks")

    def test_scripts_stdlib_only_and_ci_budget_contract(self) -> None:
        stdlib = set(sys.stdlib_module_names)
        local_script_mods = {p.stem for p in SCRIPTS_DIR.glob("*.py")}
        expected_scripts = {
            "check.py",
            "verify.py",
            "install_hooks.py",
            "wiki_index.py",
            "check_pr_docs.py",
        }
        actual_scripts = {p.name for p in SCRIPTS_DIR.glob("*.py")}
        self.assertTrue(expected_scripts.issubset(actual_scripts), actual_scripts)
        self.assertNotIn("check_pr_commits.py", actual_scripts)

        for py_file in sorted(SCRIPTS_DIR.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=py_file.name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(
                            top,
                            stdlib | local_script_mods | {"factory"},
                            f"Non-stdlib import {alias.name} in scripts/{py_file.name}",
                        )
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    self.assertIn(
                        top,
                        stdlib | local_script_mods | {"factory"},
                        f"Non-stdlib import {node.module} in scripts/{py_file.name}",
                    )

        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertNotIn("ubuntu-latest", ci_text)
        self.assertIn("pip install --disable-pip-version-check ruff", ci_text)
        self.assertIn("include-hidden-files: true", ci_text)
        self.assertNotRegex(
            ci_text,
            r"pull_request:\s+types:\s+(?:\s*-\s*\S+\s*)*?-\s*edited\b",
        )
        self.assertNotIn("pr-title:", ci_text)
        self.assertNotIn("pr-commits:", ci_text)
        self.assertNotIn("check_pr_commits.py", ci_text)
        runs_on = re.findall(r"runs-on:\s*(\S+)", ci_text)
        timeouts = re.findall(r"timeout-minutes:\s*(\d+)", ci_text)
        self.assertEqual(len(runs_on), 4)
        self.assertTrue(all(r == "ubuntu-24.04" for r in runs_on), runs_on)
        self.assertEqual(len(timeouts), 4)
        self.assertTrue(all(int(t) <= 3 for t in timeouts), timeouts)

        pr_title_path = REPO_ROOT / ".github" / "workflows" / "pr-title.yml"
        self.assertTrue(pr_title_path.is_file(), f"Missing {pr_title_path}")
        pr_title_text = pr_title_path.read_text(encoding="utf-8")
        self.assertNotIn("ubuntu-latest", pr_title_text)
        self.assertRegex(
            pr_title_text,
            r"pull_request:\s+types:\s+(?:\s*-\s*\S+\s*)*?-\s*edited\b",
        )
        self.assertIn("pr-title:", pr_title_text)
        self.assertIn("PR_TITLE: ${{ github.event.pull_request.title }}", pr_title_text)
        pr_runs_on = re.findall(r"runs-on:\s*(\S+)", pr_title_text)
        pr_timeouts = re.findall(r"timeout-minutes:\s*(\d+)", pr_title_text)
        self.assertEqual(pr_runs_on, ["ubuntu-24.04"])
        self.assertEqual(len(pr_timeouts), 1)
        self.assertLessEqual(int(pr_timeouts[0]), 3)

    def test_pre_push_hook_omits_pr_commits_guard_and_keeps_docs_and_stamp(self) -> None:
        hook_text = (SCRIPTS_DIR / "git-hooks" / "pre-push").read_text(encoding="utf-8")
        self.assertIn("check_pr_docs.py", hook_text)
        self.assertIn("check_verify_stamp", hook_text)
        self.assertNotIn("check_pr_commits.py", hook_text)
        self.assertNotIn("SKIP_COMMIT_GUARD", hook_text)

    def test_ci_pr_title_regex_contract(self) -> None:
        pr_title_text = (REPO_ROOT / ".github" / "workflows" / "pr-title.yml").read_text(encoding="utf-8")
        match = re.search(r'pattern = re\.compile\(r"([^"]+)"\)', pr_title_text)
        self.assertIsNotNone(match, "Expected pr-title regex pattern in pr-title.yml")
        assert match is not None
        expected_regex = (
            r"^(feat|fix|chore|docs|refactor|test|perf|ci|build|style|revert)"
            r"(\([a-z0-9._/-]+\))?!?: .+$"
        )
        self.assertEqual(match.group(1), expected_regex)
        pattern = re.compile(match.group(1))

        valid_titles = (
            "feat(workflow): replace squash",
            "fix!: drop old gate",
            'chore(ci/pr): handle $(id) & "quotes"',
        )
        for title in valid_titles:
            self.assertIsNotNone(pattern.match(title), f"Expected valid PR title: {title!r}")

        invalid_titles = (
            "wip: draft",
            "Update README",
            "feat(Upper): bad scope",
            "feat: ",
            "feat:",
        )
        for title in invalid_titles:
            self.assertIsNone(pattern.match(title), f"Expected invalid PR title: {title!r}")


class TestArchGuardsAdversarial(unittest.TestCase):
    def test_arch_001_catches_cross_layer_and_cycle_and_allows_runner_factory(self) -> None:
        from tests.arch.test_architecture_guards import check_layer_dag_sources

        # L2 importing L1 must fail
        bad_l2 = check_layer_dag_sources(
            {
                "factory.machine": ("factory/machine.py", False, "from factory.store import RunStore\n"),
                "factory.store": ("factory/store.py", False, ""),
            }
        )
        self.assertTrue(any("[ARCH-001]" in v and "L2" in v for v in bad_l2), bad_l2)

        # L3 importing L2 must fail
        bad_l3 = check_layer_dag_sources(
            {
                "factory.runner.paseo": ("factory/runner/paseo.py", False, "from factory.machine import step\n"),
                "factory.machine": ("factory/machine.py", False, ""),
            }
        )
        self.assertTrue(any("[ARCH-001]" in v and "L3" in v for v in bad_l3), bad_l3)

        # Valid L3 package __init__ importing paseo + paseo importing L0 runner.base must NOT cycle
        good_l3 = check_layer_dag_sources(
            {
                "factory.runner": ("factory/runner/__init__.py", True, "from factory.runner.paseo import PaseoRunner\n"),
                "factory.runner.paseo": ("factory/runner/paseo.py", False, "from factory.runner.base import AgentRunner\n"),
                "factory.runner.base": ("factory/runner/base.py", False, "from factory.models import RunState\n"),
                "factory.models": ("factory/models.py", False, ""),
            }
        )
        self.assertEqual(good_l3, [])

    def test_arch_003_004_005_007_009_catch_real_violations(self) -> None:
        from tests.arch.test_architecture_guards import (
            check_cli_confinement_source,
            check_purity_source,
            check_secret_file_reads_source,
            validate_skill_frontmatter_text,
        )

        # ARCH-003: subprocess + environ mutation in L2
        purity_v = check_purity_source(
            "factory.machine",
            "factory/machine.py",
            "import subprocess\nimport os\nos.environ['X'] = '1'\n",
        )
        self.assertGreaterEqual(len(purity_v), 3)

        # ARCH-004: gh outside github.py caught; inside github.py allowed
        gh_bad = check_cli_confinement_source(
            "factory/cli.py",
            'cmd = ["gh", "auth", "status"]\n',
            binary="gh",
            allowed_rel="factory/scm/github.py",
            arch_code="ARCH-004",
            check_dangerous=True,
        )
        self.assertTrue(any("[ARCH-004]" in v for v in gh_bad), gh_bad)
        gh_ok = check_cli_confinement_source(
            "factory/scm/github.py",
            'cmd = ["gh", "auth", "status"]\n',
            binary="gh",
            allowed_rel="factory/scm/github.py",
            arch_code="ARCH-004",
            check_dangerous=True,
        )
        self.assertEqual(gh_ok, [])

        # ARCH-005: paseo subprocess outside paseo.py caught; config literal comparison allowed
        paseo_bad = check_cli_confinement_source(
            "factory/engine.py",
            'subprocess.run(["paseo", "status"])\n',
            binary="paseo",
            allowed_rel="factory/runner/paseo.py",
            arch_code="ARCH-005",
        )
        self.assertTrue(any("[ARCH-005]" in v for v in paseo_bad), paseo_bad)
        paseo_cfg_ok = check_cli_confinement_source(
            "factory/runner/__init__.py",
            'if runner_type == "paseo":\n    pass\n',
            binary="paseo",
            allowed_rel="factory/runner/paseo.py",
            arch_code="ARCH-005",
        )
        self.assertEqual(paseo_cfg_ok, [])

        # ARCH-007: reading .env or .config.json caught; reading .env.example & defining globs allowed
        sec_bad = check_secret_file_reads_source(
            "factory/store.py",
            'x = open(".env").read()\ny = Path(".config.json").read_text()\n',
        )
        self.assertEqual(len(sec_bad), 2)
        sec_ok = check_secret_file_reads_source(
            "factory/repo_registry.py",
            'GLOBS = (".env", "**/.config.json")\ntpl = Path(".env.example").read_text()\n',
        )
        self.assertEqual(sec_ok, [])

        # ARCH-009: skill frontmatter validation
        self.assertEqual(
            validate_skill_frontmatter_text(
                "skills/factory-deliver/SKILL.md",
                "---\nname: factory-deliver\ndescription: Use when delivering\n---\n# Skill\n",
            ),
            [],
        )
        self.assertTrue(
            validate_skill_frontmatter_text("skills/bad/SKILL.md", "# No frontmatter\n")
        )


if __name__ == "__main__":
    unittest.main()
