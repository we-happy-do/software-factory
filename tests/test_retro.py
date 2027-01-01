"""Offline tests for `factory.cli retro` and `skills/factory-retro/SKILL.md`."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from factory import cli
from factory.models import (
    DesignRef,
    EscalationInfo,
    IntakeSource,
    IntakeSpec,
    RunState,
    TargetRepoRef,
)
from factory.states import State
from factory.store import RunStore
from tests.arch.test_architecture_guards import validate_skill_frontmatter_text

REPO_ROOT = Path(__file__).resolve().parents[1]
RETRO_SKILL = REPO_ROOT / "skills" / "factory-retro" / "SKILL.md"
README_MD = REPO_ROOT / "README.md"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RetroCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.now = datetime.now(timezone.utc)
        self.cfg = self.base / "repos.json"
        self.cfg.write_text(
            json.dumps(
                {
                    "repos": {
                        "alpha": {"root": str(self.base / "alpha")},
                        "beta": {"root": str(self.base / "beta")},
                    }
                }
            ),
            encoding="utf-8",
        )

    def _create_run(
        self,
        repo: str,
        run_id: str,
        state: State,
        *,
        days_ago: float = 1.0,
        updated_at: str | None = None,
        created_at: str | None = None,
        review_rounds: int = 0,
        ci_fix_rounds: int = 0,
        local_fix_rounds: int = 0,
        dev_fix_rounds: int = 0,
        rebase_rounds: int = 0,
        blocking_details: list[dict] | None = None,
        escalation: EscalationInfo | None = None,
        history: list[dict] | None = None,
    ) -> Path:
        root = self.base / repo
        store = RunStore(root / ".factory" / "runs" / run_id)
        store.ensure_layout()
        ts = _iso(self.now - timedelta(days=days_ago))
        c_at = ts if created_at is None else created_at
        u_at = ts if updated_at is None else updated_at
        store.save_intake(
            IntakeSpec(
                run_id,
                c_at,
                IntakeSource(),
                TargetRepoRef(repo, str(root)),
                f"title-{run_id}",
                "",
                DesignRef("design.md"),
            )
        )
        st = RunState(
            run_id,
            repo,
            state,
            created_at=c_at,
            updated_at=u_at,
            last_review_blocking_details=list(blocking_details or []),
            escalation=escalation,
            history=list(history or []),
        )
        st.budgets.review_rounds = review_rounds
        st.budgets.ci_fix_rounds = ci_fix_rounds
        st.budgets.local_fix_rounds = local_fix_rounds
        st.budgets.dev_fix_rounds = dev_fix_rounds
        st.budgets.rebase_rounds = rebase_rounds
        store.save_state(st)
        return store.run_dir

    def _run_retro(self, *options: str, expected_rc: int = 0) -> dict:
        stream = io.StringIO()
        with redirect_stdout(stream):
            rc = cli.main(["retro", "--config", str(self.cfg), *options])
        raw = stream.getvalue()
        self.assertEqual(rc, expected_rc, raw)
        self.assertLessEqual(len(raw.splitlines()), 30, f"stdout exceeded 30 lines:\n{raw}")
        return json.loads(raw)

    def test_multi_repo_aggregation_metrics_defects_and_interventions(self) -> None:
        # 1. Clean first-pass merged run
        self._create_run("alpha", "r-clean", State.MERGED, days_ago=1)

        # 2. Merged run with review rework + accept-review waiver + historical waiting_human
        self._create_run(
            "alpha",
            "r-rework",
            State.MERGED,
            days_ago=2,
            review_rounds=2,
            ci_fix_rounds=1,
            local_fix_rounds=1,
            blocking_details=[
                {"fp": "fp1", "file": "factory/cli.py", "category": "error_handling", "severity": "P1"},
                {"fp": "fp2", "file": "factory/cli.py", "category": "error_handling", "severity": "P1"},
                {"fp": "fp3", "file": "factory/retro.py", "category": "edge_case", "severity": "P1"},
            ],
            history=[
                {"from": "RESOLVING", "to": "WAITING_HUMAN", "event": "waiting_human", "reason": "oscillation"},
                {
                    "from": "WAITING_HUMAN",
                    "to": "CI_WAITING",
                    "event": "resume",
                    "accept_review": True,
                    "accept_review_reason": "false positive style nit",
                    "head_sha": "abc123",
                    "waived_blocking_fps": ["fp1", "fp2"],
                },
            ],
        )

        # 3. Escalated run in beta with same defect hotspot
        self._create_run(
            "beta",
            "r-esc",
            State.ESCALATED,
            days_ago=3,
            review_rounds=1,
            blocking_details=[
                {"fp": "fp9", "file": "factory/cli.py", "category": "error_handling", "severity": "P0"},
            ],
            escalation=EscalationInfo(
                code="BUDGET_EXHAUSTED",
                reason="review_rounds budget exhausted",
                paused_from_state=State.REVIEWING,
            ),
            history=[
                {"from": "REVIEWING", "to": "ESCALATED", "event": "escalate", "code": "BUDGET_EXHAUSTED"},
            ],
        )

        # 4. Active WAITING_HUMAN run in beta
        self._create_run(
            "beta",
            "r-wait",
            State.WAITING_HUMAN,
            days_ago=0.5,
            escalation=EscalationInfo(
                code="NEEDS_HUMAN",
                reason="clarify API contract",
                paused_from_state=State.IMPLEMENTING,
            ),
        )

        # 5. Old run outside 7-day window (must be excluded)
        self._create_run("alpha", "r-old", State.MERGED, days_ago=12, review_rounds=5)

        out = self._run_retro("--all", "--days", "7")
        self.assertTrue(out["ok"])
        self.assertEqual(out["scope"], "all")
        self.assertEqual(out["days"], 7)

        baseline = out["baseline"]
        self.assertEqual(baseline["total_runs"], 4)
        self.assertEqual(baseline["merged_runs"], 2)
        self.assertEqual(baseline["first_pass_runs"], 1)
        self.assertAlmostEqual(baseline["first_pass_rate"], 0.5)
        self.assertAlmostEqual(baseline["avg_rounds"]["review_rounds"], 0.75)
        self.assertAlmostEqual(baseline["avg_rounds"]["ci_fix_rounds"], 0.25)

        defects = out["rework"]["top_defects"]
        self.assertGreaterEqual(len(defects), 2)
        self.assertEqual(defects[0], {"file": "factory/cli.py", "category": "error_handling", "count": 3})

        top_runs = out["rework"]["top_runs"]
        self.assertEqual(top_runs[0]["run_id"], "r-rework")
        self.assertEqual(top_runs[0]["repo"], "alpha")
        self.assertEqual(top_runs[0]["review_rounds"], 2)
        self.assertEqual(top_runs[0]["ci_fix_rounds"], 1)

        interventions = out["interventions"]
        self.assertEqual(interventions["escalated"]["by_code"], {"BUDGET_EXHAUSTED": 1})
        self.assertEqual(len(interventions["escalated"]["items"]), 1)
        self.assertEqual(interventions["escalated"]["items"][0]["run_id"], "r-esc")
        self.assertEqual(len(interventions["waiting_human"]), 2)
        self.assertEqual(len(interventions["accept_review"]), 1)
        self.assertEqual(interventions["accept_review"][0]["reason"], "false positive style nit")
        self.assertEqual(interventions["accept_review"][0]["waived_count"], 2)

    def test_repo_filter_default_scope_and_days_validation(self) -> None:
        self._create_run("alpha", "r-a", State.MERGED, days_ago=1)
        self._create_run("beta", "r-b", State.MERGED, days_ago=1)

        # Default (neither --repo nor --all) scans all registered repos like watchdog
        out_default = self._run_retro()
        self.assertEqual(out_default["scope"], "all")
        self.assertEqual(out_default["baseline"]["total_runs"], 2)

        # --repo by name
        out_alpha = self._run_retro("--repo", "alpha")
        self.assertEqual(out_alpha["scope"], "repo")
        self.assertEqual(out_alpha["baseline"]["total_runs"], 1)

        # --repo by path
        out_beta = self._run_retro("--repo", str(self.base / "beta"))
        self.assertEqual(out_beta["baseline"]["total_runs"], 1)

        # Invalid --days <= 0
        out_bad_days = self._run_retro("--days", "0", expected_rc=2)
        self.assertFalse(out_bad_days["ok"])
        self.assertEqual(out_bad_days["error_code"], "INVALID_ARGUMENTS")

        # Unregistered repo
        out_missing = self._run_retro("--repo", "gamma", expected_rc=1)
        self.assertFalse(out_missing["ok"])
        self.assertEqual(out_missing["error_code"], "REPO_NOT_REGISTERED")

    def test_corrupt_state_and_missing_timestamp_handled_gracefully(self) -> None:
        self._create_run("alpha", "r-good", State.MERGED, days_ago=1)
        self._create_run("alpha", "r-no-ts", State.MERGED, updated_at="", created_at="")

        corrupt_dir = self.base / "alpha" / ".factory" / "runs" / "r-corrupt"
        corrupt_dir.mkdir(parents=True, exist_ok=True)
        (corrupt_dir / "state.json").write_text("{broken json", encoding="utf-8")
        (corrupt_dir / "intake.json").write_text("{}", encoding="utf-8")

        out = self._run_retro("--repo", "alpha")
        self.assertTrue(out["ok"])
        self.assertTrue(out["partial"])
        self.assertEqual(out["baseline"]["total_runs"], 1)
        self.assertGreaterEqual(out["warnings"].get("INVALID_RUN", 0), 1)
        self.assertGreaterEqual(out["warnings"].get("MISSING_TIMESTAMP", 0), 1)


class FactoryRetroSkillTests(unittest.TestCase):
    def test_skill_exists_valid_frontmatter_and_concise(self) -> None:
        self.assertTrue(RETRO_SKILL.is_file(), "skills/factory-retro/SKILL.md must exist")
        text = RETRO_SKILL.read_text(encoding="utf-8")
        violations = validate_skill_frontmatter_text("skills/factory-retro/SKILL.md", text)
        self.assertEqual(violations, [], "\n".join(violations))
        self.assertRegex(text, r"(?m)^name:\s*factory-retro\s*$")
        self.assertLessEqual(len(text.splitlines()), 120)

    def test_skill_enforces_inverted_trust_pyramid_top3_and_readonly_handoff(self) -> None:
        text = RETRO_SKILL.read_text(encoding="utf-8")
        for token in (
            "factory.cli retro",
            "Top 3",
            "倒置信任金字塔",
            "只读",
            "factory-deliver",
            "escalation-report.md",
            "triage-report",
        ):
            with self.subTest(token=token):
                self.assertIn(token, text)

    def test_readme_references_retro_command_and_skill(self) -> None:
        readme = README_MD.read_text(encoding="utf-8")
        self.assertIn("factory.cli retro", readme)
        self.assertIn("skills/factory-retro/SKILL.md", readme)


if __name__ == "__main__":
    unittest.main()
