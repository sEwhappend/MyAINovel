import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from my_ai_novel.prompts import AGENT_SYSTEM_PROMPTS, SCHEMA_HINTS
from my_ai_novel.review import build_rewrite_request, validate_review_issues


class ReviewTests(unittest.TestCase):
    def test_validate_review_issues_normalizes_unknowns(self) -> None:
        issues = validate_review_issues(
            {"issues": [{"type": "unknown", "severity": "bad", "description": "慢"}]}
        )
        self.assertEqual(issues[0]["type"], "consistency")
        self.assertEqual(issues[0]["severity"], "medium")
        self.assertEqual(issues[0]["evidence"], "慢")
        self.assertEqual(issues[0]["description"], "慢")

    def test_validate_review_issues_accepts_new_and_legacy_types(self) -> None:
        issues = validate_review_issues(
            {
                "issues": [
                    {
                        "type": "voice",
                        "severity": "high",
                        "location": "第2段",
                        "evidence": "两人说话一样",
                        "suggestion": "拉开句式",
                    },
                    {"type": "ooc", "severity": "low", "evidence": "突然改口"},
                ]
            }
        )

        self.assertEqual(issues[0]["type"], "voice")
        self.assertEqual(issues[0]["location"], "第2段")
        self.assertEqual(issues[0]["evidence"], "两人说话一样")
        self.assertEqual(issues[0]["suggestion"], "拉开句式")
        self.assertEqual(issues[1]["type"], "ooc")

    def test_build_rewrite_request_preserves_text(self) -> None:
        request = build_rewrite_request({"title": "走廊"}, "原文", [], "只改对白", ["保留句"])
        self.assertEqual(request["rewrite_mode"], "只改对白")
        self.assertEqual(request["preserve"], ["保留句"])
        self.assertEqual(
            request["rewrite_layers"],
            ["剧情事实/POV", "人物行为/对白", "删除解释复述", "句段节奏", "局部用词标点"],
        )
        self.assertTrue(any("逐字保留" in rule for rule in request["local_editing_rules"]))

    def test_build_rewrite_request_includes_optional_direction(self) -> None:
        request = build_rewrite_request(
            {"title": "走廊"},
            "原文",
            [{"location": "第3段", "suggestion": "压缩解释"}],
            "增强冲突",
            [],
            "让女主语气更冷，保留第三段",
        )

        self.assertEqual(request["rewrite_direction"], "让女主语气更冷，保留第三段")
        self.assertEqual(request["targeted_locations"], ["第3段"])
        self.assertTrue(any("默认只修改 issues 中 location" in rule for rule in request["local_editing_rules"]))

    def test_build_rewrite_request_does_not_invent_locations(self) -> None:
        request = build_rewrite_request(
            {"title": "走廊"},
            "原文",
            [{"type": "style", "suggestion": "删除解释"}],
            "按意见改",
            [],
        )

        self.assertEqual(request["targeted_locations"], [])
        self.assertTrue(any("不得虚构大范围重写目标" in rule for rule in request["local_editing_rules"]))

    def test_prompts_and_schema_describe_review_and_rewrite_contracts(self) -> None:
        self.assertIn("consistency、pov、style、voice、pacing", AGENT_SYSTEM_PROMPTS["reviewer"])
        self.assertIn("逐字", AGENT_SYSTEM_PROMPTS["rewriter"])
        self.assertIn("解释总结", AGENT_SYSTEM_PROMPTS["style_reviewer"])
        self.assertIn("character_voice_pack", AGENT_SYSTEM_PROMPTS["voice_reviewer"])
        issue_schema = SCHEMA_HINTS["reviewer"]["issues"][0]
        self.assertIn("evidence", issue_schema)
        self.assertIn("suggestion", issue_schema)
        self.assertIs(SCHEMA_HINTS["style_reviewer"], SCHEMA_HINTS["reviewer"])
        self.assertIs(SCHEMA_HINTS["voice_reviewer"], SCHEMA_HINTS["reviewer"])


if __name__ == "__main__":
    unittest.main()
