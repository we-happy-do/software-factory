"""共享白板技能与交付、复盘入口的离线契约。"""

import unittest
from pathlib import Path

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

    def test_shared_skill_covers_drawing_rendering_and_both_layouts(self) -> None:
        self.assertTrue(WHITEBOARD.is_file(), str(WHITEBOARD))
        body = WHITEBOARD.read_text(encoding="utf-8").split("---", 2)[-1]
        for token in (
            "点阵", "feTurbulence", "feDisplacementMap", "双描边", "荧光笔", "弯曲箭头", "便签",
            "PPT", "通俗中文", "SVG", "无头浏览器", "高清", "PNG", "裁切", "重叠", "层级",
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
