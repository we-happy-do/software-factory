"""共享白板技能与交付、复盘入口的离线契约。"""

import json
import tempfile
import unittest
from pathlib import Path

from factory.doctor import run_doctor
from factory.repo_registry import ConfigError, load_defaults_config, load_repo_config
from tests.arch.test_architecture_guards import validate_skill_frontmatter_text

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"
WHITEBOARD = SKILLS / "factory-whiteboard" / "SKILL.md"
LINK = "[factory-whiteboard](../factory-whiteboard/SKILL.md)"


class WhiteboardSkillTests(unittest.TestCase):
    def test_shared_skill_is_discoverable_and_concise(self) -> None:
        self.assertTrue(WHITEBOARD.is_file(), str(WHITEBOARD))
        text = WHITEBOARD.read_text(encoding="utf-8")
        self.assertEqual(validate_skill_frontmatter_text(str(WHITEBOARD.relative_to(ROOT)), text), [])
        self.assertRegex(text, r"(?m)^name: factory-whiteboard$")
        self.assertLessEqual(len(text.splitlines()), 120)
        self.assertIn("(./skills/factory-whiteboard/SKILL.md)", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_theme_priority_and_palettes(self):
        text = WHITEBOARD.read_text(encoding="utf-8")
        self.assertRegex(text, r"对话.*>.*defaults\.whiteboard\.theme.*>.*默认.*dark")
        self.assertRegex(text, r"dark.*深炭灰.*暗色点阵.*浅色字迹.*深色便签")
        self.assertRegex(text, r"light.*暖白.*浅色点阵.*深色笔迹.*浅色便签")
        self.assertRegex((ROOT / "README.md").read_text(encoding="utf-8"),
                         r"defaults\.whiteboard\.theme.*默认.*dark.*light")

    def test_shared_skill_covers_drawing_rendering_and_both_layouts(self) -> None:
        self.assertTrue(WHITEBOARD.is_file(), str(WHITEBOARD))
        body = WHITEBOARD.read_text(encoding="utf-8").split("---", 2)[-1]
        for token in (
            "点阵", "feTurbulence", "feDisplacementMap", "双描边", "荧光笔", "弯曲箭头", "便签",
            "PPT", "通俗中文", "SVG", "无头浏览器", "两倍像素密度", "高清", "PNG", "打开实际 PNG", "裁切", "重叠", "层级",
            "Git 忽略", "临时目录", "factory-deliver", "前后对比", "factory-retro", "Top 3", "返工",
        ):
            with self.subTest(token=token):
                self.assertIn(token, body)

    def test_delivery_delegates_rendering_but_keeps_freeze_conditions(self) -> None:
        text = (SKILLS / "factory-deliver/SKILL.md").read_text(encoding="utf-8")
        rule = text.partition("冻结前必附图")[2].partition("\n")[0]
        self.assertIn(LINK, rule)
        self.assertRegex(rule, r"流程.*架构.*前后对比.*内联.*高清.*PNG.*单点文案.*参数微调.*豁免")
        self.assertNotRegex(text, r"feTurbulence|feDisplacementMap")

    def test_retro_illustrates_recommendations_only_and_preserves_readonly_scope(self) -> None:
        text = (SKILLS / "factory-retro/SKILL.md").read_text(encoding="utf-8")
        rules, _, card = text.partition("## 极简人话决策卡")
        proposals = card.partition("### 下一步决策")[0]
        self.assertIn(LINK, proposals)
        self.assertRegex(proposals, r"Top 3.*默认.*手绘白板图.*内联")
        self.assertRegex(proposals, r"无高杠杆.*免画")
        self.assertRegex(rules, r"白板图.*仅写.*Git 忽略.*临时目录")

    def test_temp_dir_and_inline_image_workspace_contract(self) -> None:
        whiteboard = WHITEBOARD.read_text(encoding="utf-8")
        retro = (SKILLS / "factory-retro/SKILL.md").read_text(encoding="utf-8")

        for name, text in (("factory-whiteboard", whiteboard), ("factory-retro", retro)):
            with self.subTest(skill=name):
                self.assertNotIn(".superpowers/diagrams", text)
                self.assertIn(".factory/diagrams/", text)

        self.assertIn("git check-ignore .factory/diagrams/board.png", whiteboard)
        self.assertRegex(whiteboard, r"严禁.*内联.*当前工作区外")
        self.assertRegex(whiteboard, r"/tmp")
        self.assertRegex(whiteboard, r"当前工作区内.*PNG.*相对路径.*\.factory/diagrams/")
        self.assertRegex(whiteboard, r"跨仓.*不要.*<run_dir>/design-diagrams/")
        self.assertRegex(whiteboard, r"不要在.*展示完前.*提前删除")


class WhiteboardConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.user = self.root / "repos.json"

    def test_legacy_defaults_and_local_override(self):
        self.user.write_text('{"defaults": {}}')
        self.assertEqual(getattr(load_defaults_config(self.user), "whiteboard_theme", None), "dark")
        legacy = self.root / "legacy.json"
        legacy.write_text('{}')
        self.assertEqual(load_repo_config(self.root, self.user, legacy).whiteboard_theme, "dark")
        self.user.write_text('{"defaults": {"whiteboard": {"theme": "light"}}}')
        self.assertEqual(load_repo_config(self.root, self.user).whiteboard_theme, "light")
        local = self.root / ".factory" / "repo.json"
        local.parent.mkdir()
        local.write_text('{"whiteboard": {"theme": "dark"}}')
        self.assertEqual(load_repo_config(self.root, self.user).whiteboard_theme, "dark")
        local.write_text('{"whiteboard": {"theme": "auto"}}')
        with self.assertRaisesRegex(ConfigError, "whiteboard.theme"):
            load_repo_config(self.root, self.user)

    def test_invalid_section_or_theme(self):
        for value in (None, [], "dark", {"theme": None}, {"theme": True}, {"theme": []}, {"theme": "DARK"}):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "whiteboard"):
                self.user.write_text(json.dumps({"defaults": {"whiteboard": value}}))
                load_defaults_config(self.user)

    def test_doctor_reports_invalid_theme_without_registered_repos(self):
        self.user.write_text('{"defaults": {"whiteboard": {"theme": "auto"}}, "repos": {}}')
        rc, report = run_doctor(str(self.user), scm_factory=lambda _: None, runner_factory=lambda _: None)
        config = next(check for check in report["checks"] if check["name"] == "config")
        self.assertFalse(config["ok"])
        self.assertIn("whiteboard.theme", config["detail"])
        self.assertEqual(rc, 1)
