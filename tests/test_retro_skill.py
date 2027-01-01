"""Offline tests for `skills/factory-retro/SKILL.md` and README retro references."""

from __future__ import annotations

import unittest
from pathlib import Path

from tests.arch.test_architecture_guards import validate_skill_frontmatter_text

REPO_ROOT = Path(__file__).resolve().parents[1]
RETRO_SKILL = REPO_ROOT / "skills" / "factory-retro" / "SKILL.md"
README_MD = REPO_ROOT / "README.md"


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
            "software-factory retro",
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
