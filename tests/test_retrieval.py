import json
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from my_ai_novel.retrieval import retrieve_context
from my_ai_novel.storage import NovelStore


TEST_OUTPUT = ROOT / "test-output"


class RetrievalTests(unittest.TestCase):
    def setUp(self) -> None:
        TEST_OUTPUT.mkdir(exist_ok=True)
        self.store = NovelStore(
            TEST_OUTPUT / f"retrieval_{uuid.uuid4().hex}.db",
            TEST_OUTPUT / f"retrieval_projects_{uuid.uuid4().hex}",
        )
        self.project_id = self.store.create_project({"title": "测试"})

    def test_context_includes_previous_finalized_section(self) -> None:
        cid = self.store.save_chapter(self.project_id, {"number": 1, "title": "章一"})
        s1 = self.store.save_section(cid, {"number": 1, "title": "第一节", "emotion_shift": "平静→警觉"})
        v1 = self.store.save_version(
            {"project_id": self.project_id, "chapter_id": cid, "section_id": s1,
             "kind": "rewrite", "label": "定稿", "content": "他推开门，雨水灌进来。"}
        )
        self.store.finalize_section(s1, v1)
        s2 = self.store.save_section(cid, {"number": 2, "title": "第二节"})
        pack = retrieve_context(self.store, self.project_id, cid, s2, "第二节")
        prev = pack["previous_section"]
        self.assertIsNotNone(prev)
        self.assertIn("他推开门", prev["content_tail"])
        self.assertEqual(prev["number"], 1)

    def test_previous_section_flags_overused_motifs(self) -> None:
        cid = self.store.save_chapter(self.project_id, {"number": 1, "title": "章一"})
        s1 = self.store.save_section(cid, {"number": 1, "title": "第一节"})
        v1 = self.store.save_version({
            "project_id": self.project_id, "chapter_id": cid, "section_id": s1,
            "kind": "rewrite", "label": "定稿", "content": "月光下她攥紧手。月光。攥紧。月光照在地上。",
        })
        self.store.finalize_section(s1, v1)
        s2 = self.store.save_section(cid, {"number": 2, "title": "第二节"})
        prev = retrieve_context(self.store, self.project_id, cid, s2, "x")["previous_section"]
        self.assertIn("月光", prev["overused_motifs"])

    def test_recent_plot_only_finalized_prose(self) -> None:
        cid = self.store.save_chapter(self.project_id, {"number": 1, "title": "章一"})
        s1 = self.store.save_section(cid, {"number": 1, "title": "第一节"})
        self.store.save_version({"project_id": self.project_id, "chapter_id": cid, "section_id": s1,
                                 "kind": "review", "label": "审稿意见", "content": '{"issues": []}'})
        self.store.save_version({"project_id": self.project_id, "chapter_id": cid, "section_id": s1,
                                 "kind": "section_plan", "label": "场景导演", "content": "场景方案文本"})
        v1 = self.store.save_version({"project_id": self.project_id, "chapter_id": cid, "section_id": s1,
                                      "kind": "rewrite", "label": "定稿", "content": "正文定稿内容。"})
        self.store.finalize_section(s1, v1)
        pack = retrieve_context(self.store, self.project_id, cid, None, "x")
        contents = [str(r.get("content", "")) for r in pack["recent_plot"]]
        self.assertTrue(any("正文定稿内容" in c for c in contents))
        self.assertFalse(any("issues" in c or "场景方案文本" in c for c in contents))

    def test_context_includes_keyword_and_forbidden_items(self) -> None:
        self.store.save_world_item(
            self.project_id,
            {"kind": "character", "name": "林砚", "summary": "旧宅调查者", "tags": "旧宅"},
        )
        self.store.save_world_item(
            self.project_id,
            {"kind": "forbidden", "name": "真相", "summary": "不要提前揭示父亲失踪真相"},
        )
        pack = retrieve_context(self.store, self.project_id, None, None, "林砚进入旧宅")
        self.assertEqual(pack["long_term"][0]["name"], "林砚")
        self.assertEqual(pack["forbidden"][0]["kind"], "forbidden")
        self.assertIn("向量检索未启用", pack["retrieval_notes"][0])

    def test_context_prioritizes_character_and_organization_for_writing(self) -> None:
        for kind, name in [
            ("rule", "共同规则"),
            ("timeline_event", "共同时间线"),
            ("location", "共同地点"),
            ("foreshadowing", "共同伏笔"),
            ("character", "共同角色"),
            ("organization", "共同组织"),
        ]:
            self.store.save_world_item(
                self.project_id,
                {"kind": kind, "name": name, "summary": "共同线索", "tags": "共同"},
            )

        pack = retrieve_context(self.store, self.project_id, None, None, "共同")
        kinds = [item["kind"] for item in pack["long_term"]]

        self.assertEqual(set(kinds[:2]), {"organization", "character"})
        self.assertEqual(set(kinds[2:5]), {"foreshadowing", "location", "timeline_event"})
        self.assertEqual(kinds[5], "rule")

    def test_character_voice_pack_uses_exact_section_character_names(self) -> None:
        cid = self.store.save_chapter(self.project_id, {"number": 1, "title": "章一"})
        sid = self.store.save_section(
            cid,
            {
                "number": 1,
                "title": "第一节",
                "characters_json": ["林砚", "顾眠", "缺失者"],
            },
        )
        self.store.save_world_item(
            self.project_id,
            {
                "kind": "character",
                "name": "林砚",
                "summary": "旧宅调查者",
                "details": {
                    "identity": "调查员",
                    "current_stance": "暂时隐瞒委托来源",
                    "speech_style": "短句，回避情绪",
                    "speech_style_profile": {
                        "sentence_length": "偏短",
                        "tone": ["克制"],
                        "catchphrases": ["先看证据"],
                        "taboo_words": ["命中注定"],
                        "emotion_leak": "紧张时省略主语",
                        "information_style": "先给结论，隐去来源",
                        "conflict_style": "先反问再沉默",
                    },
                    "hidden_intent": "不让同伴知道雇主身份",
                    "relationships": [{"target": "顾眠", "type": "ally"}],
                },
            },
        )
        self.store.save_world_item(
            self.project_id,
            {
                "kind": "character",
                "name": "林砚旧友",
                "summary": "名字相近但不应匹配",
                "details": {"speech_style": "热情长句"},
            },
        )
        self.store.save_world_item(
            self.project_id,
            {
                "kind": "location",
                "name": "顾眠",
                "summary": "同名非角色资料不应进入声音包",
            },
        )

        pack = retrieve_context(self.store, self.project_id, cid, sid, "完全无关的检索词")

        self.assertIn("林砚", [item["name"] for item in pack["long_term"]])
        voices = pack["character_voice_pack"]
        self.assertEqual([character["name"] for character in voices["characters"]], ["林砚"])
        self.assertEqual(voices["missing_characters"], ["顾眠", "缺失者"])
        voice = voices["characters"][0]
        self.assertEqual(voice["identity"], "调查员")
        self.assertEqual(voice["current_position"], "暂时隐瞒委托来源")
        self.assertEqual(voice["speech_style"], "短句，回避情绪")
        self.assertEqual(voice["speech_style_profile"]["sentence_length"], "偏短")
        self.assertEqual(voice["speech_style_profile"]["tone"], ["克制"])
        self.assertEqual(voice["sentence_pattern"], "偏短")
        self.assertEqual(voice["expression_habits"], ["先看证据"])
        self.assertEqual(voice["avoid_expressions"], ["命中注定"])
        self.assertEqual(voice["emotional_expression"], "紧张时省略主语")
        self.assertEqual(voice["hidden_intention"], "不让同伴知道雇主身份")
        self.assertEqual(voice["relationships_in_scene"], [{"target": "顾眠", "type": "ally"}])
        serialized = json.dumps(voices, ensure_ascii=False)
        self.assertNotIn("林砚旧友", serialized)
        self.assertNotIn("同名非角色资料", serialized)


if __name__ == "__main__":
    unittest.main()
