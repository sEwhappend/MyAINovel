from __future__ import annotations

import json
import re
import time
from typing import Any

from . import style_library
from .llm import LLMClient, LLMError, parse_json_response
from .models import WORLD_ITEM_KINDS, validate_world_kind
from .prompts import SCHEMA_HINTS, build_messages, build_project_writing_constraints
from .retrieval import retrieve_context
from .review import build_rewrite_request, validate_review_issues
from .storage import NovelStore
from .style_ingest import (
    chunk,
    clean_text,
    estimate_tokens,
    metrics,
    recommend_sampling,
    sample_chunks,
    text_sha1,
)
from .style_tags import list_style_tag_catalog
from .world_modules import (
    character_basic_fields_from_details,
    merge_module_patches,
    normalize_character_card_details,
)


DEFAULT_SECTION_TARGET_WORDS = 1200
OUTLINE_MODE_FULL_BOOK = "full_book"
OUTLINE_MODE_SERIAL = "serial"
SERIAL_ACTION_REVISE_CURRENT = "revise_current"
SERIAL_ACTION_NEXT_PART = "next_part"
MIN_SECTION_TARGET_WORDS = 100
PROJECT_ASSIST_PATCH_FIELDS = (
    "title",
    "genre",
    "style",
    "target_readers",
    "pov",
    "world_summary",
    "writing_style_guide",
    "global_concept",
)


def _append_to_first_system_before_user(messages: list[dict[str, str]], content: str) -> None:
    first_user_index = next(
        (index for index, message in enumerate(messages) if message.get("role") == "user"),
        len(messages),
    )
    system_index = next(
        (
            index
            for index, message in enumerate(messages[:first_user_index])
            if message.get("role") == "system"
        ),
        None,
    )
    if system_index is not None:
        current = str(messages[system_index].get("content", "") or "")
        messages[system_index] = {
            **messages[system_index],
            "content": f"{current}\n\n{content}" if current else content,
        }
        return
    messages.insert(first_user_index, {"role": "system", "content": content})


def parse_length_target(value: Any) -> int | None:
    """Parse project length targets such as 80000字, 8万字, 约10万, or 10w."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        words = int(value)
        return words if words > 0 else None

    text = str(value).strip().lower()
    if not text:
        return None
    text = text.replace(",", "").replace("，", "").replace(" ", "")
    unit_match = re.search(r"(\d+(?:\.\d+)?)(?:万|w)", text)
    if unit_match:
        words = int(float(unit_match.group(1)) * 10000)
        return words if words > 0 else None
    number_match = re.search(r"\d+(?:\.\d+)?", text)
    if number_match:
        words = int(float(number_match.group(0)))
        return words if words > 0 else None
    return None


_STYLE_PROFILE_INJECT_KEYS = (
    "summary",
    "narrative",
    "sentence",
    "paragraph",
    "dialogue",
    "description",
    "emotion",
    "pacing",
    "punctuation_conventions",
    "anti_ai_rules",
    "rewrite_guides",
    "metrics",
    "sampling",
)


def compact_style_profile(profile: dict[str, Any] | None) -> dict[str, Any]:
    """精简文风画像用于注入正文/审稿/改写：保留叙述特征与统计，丢弃样本原文与溯源。"""
    if not isinstance(profile, dict) or not profile:
        return {}
    compact: dict[str, Any] = {}
    for key in _STYLE_PROFILE_INJECT_KEYS:
        value = profile.get(key)
        if value not in (None, "", [], {}):
            compact[key] = value
    return compact


class NovelPipeline:
    def __init__(self, store: NovelStore, llm: LLMClient) -> None:
        self.store = store
        self.llm = llm
        # 文风分析对瞬时网络错误（连接重置/超时/5xx）的有界重试退避秒数。
        self.style_retry_delays = [3, 8, 20]

    def generate_novel_candidates(self, generation_profile: dict[str, Any]) -> dict[str, Any]:
        """Generate editable novel project candidates from search-style input."""
        payload = self._novel_candidate_payload(generation_profile)
        result = self._call("novel_candidate_generator", payload)
        candidates = result.get("candidates")
        if not isinstance(candidates, list):
            candidates = []
        return {**result, "candidates": candidates}

    def generate_novel_candidates_streaming(
        self,
        generation_profile: dict[str, Any],
        on_delta=None,
    ) -> dict[str, Any]:
        """Generate editable novel project candidates with streamed JSON preview."""
        payload = self._novel_candidate_payload(generation_profile)
        messages = build_messages("novel_candidate_generator", payload)
        _append_to_first_system_before_user(
            messages,
            "输出必须是 JSON object，字段要求："
            + json.dumps(SCHEMA_HINTS["novel_candidate_generator"], ensure_ascii=False)
            + "。流式输出时仍只输出这个 JSON object，不要输出说明、寒暄或 Markdown 代码块。",
        )
        model = self.llm.config.get("chat_model") or self.llm.config.get("review_model") or ""
        chunks: list[str] = []

        def collect(delta: str) -> None:
            chunks.append(delta)
            if on_delta:
                on_delta(delta)

        try:
            text = self.llm.stream_text(model, messages, collect)
            raw = text or "".join(chunks)
            result = parse_json_response(raw)
            self.store.save_llm_call_log(
                {
                    "project_id": None,
                    "agent_name": "novel_candidate_generator",
                    "model": model,
                    "request_summary": self._request_summary(payload),
                    "response_summary": raw[:500],
                    "success": True,
                }
            )
        except Exception as exc:
            self.store.save_llm_call_log(
                {
                    "project_id": None,
                    "agent_name": "novel_candidate_generator",
                    "model": model,
                    "request_summary": self._request_summary(payload),
                    "response_summary": "".join(chunks)[:500],
                    "success": False,
                    "error": str(exc),
                }
            )
            raise
        candidates = result.get("candidates")
        if not isinstance(candidates, list):
            candidates = []
        return {**result, "candidates": candidates}

    @staticmethod
    def _novel_candidate_payload(generation_profile: dict[str, Any] | None) -> dict[str, Any]:
        profile = dict(generation_profile or {})
        return {
            "generation_profile": profile,
            "candidate_count": profile.get("candidate_count") or profile.get("count") or "3-6",
        }

    def candidate_to_project_draft(
        self,
        candidate: dict[str, Any],
        generation_profile: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Convert one generated candidate into editable project fields."""
        profile = generation_profile or {}
        selected_tags = profile.get("selected_tags") if isinstance(profile.get("selected_tags"), dict) else {}
        normalized_tags = self._normalized_selected_tags(selected_tags)
        tags = self._text_list(candidate.get("tags"))
        stateful_requirements = self._text_list(candidate.get("stateful_requirements"))
        risk_notes = self._text_list(candidate.get("risk_notes"))
        forbidden_tags = normalized_tags.get("forbidden") or profile.get("exclude_tags") or []
        forbidden = self._text_list(forbidden_tags)
        style_text = self._clean_candidate_text(candidate.get("style_direction"))
        if not style_text:
            style_text = self._joined(self._tag_labels(normalized_tags.get("style")))
        writing_style_parts = [
            style_text,
            self._prefixed_lines("状态记忆要求", stateful_requirements),
            self._prefixed_lines("风险提示", risk_notes),
            self._prefixed_lines("排除项", forbidden),
        ]
        world_summary = self._candidate_world_summary(candidate)
        global_concept = self._candidate_novel_blurb(candidate)

        draft = {
            "title": str(candidate.get("temporary_title") or "").strip(),
            "genre": self._joined(normalized_tags.get("genre")) or self._joined(tags),
            "style": style_text,
            "target_readers": str(candidate.get("target_readers") or profile.get("reader_target") or "").strip(),
            "length_target": str(profile.get("planning_target_words") or profile.get("length_target") or "").strip(),
            "pov": str(candidate.get("pov") or profile.get("pov") or "").strip(),
            "selected_genre_tags": self._text_list(normalized_tags.get("genre")),
            "selected_setting_tags": self._text_list(normalized_tags.get("setting")),
            "selected_character_tags": self._text_list(normalized_tags.get("character")),
            "selected_structure_tags": self._text_list(normalized_tags.get("structure")),
            "selected_style_tags": self._text_list(normalized_tags.get("style")),
            "selected_forbidden_tags": self._text_list(normalized_tags.get("forbidden")),
            "dialogue_quote_style": self._dialogue_quote_style(profile, normalized_tags),
            "world_summary": world_summary,
            "character_brief": str(candidate.get("main_character_direction") or "").strip(),
            "writing_style_guide": "\n".join(part for part in writing_style_parts if part),
            "global_concept": global_concept,
        }
        return draft

    def assist_project_edit(self, profile: dict[str, Any]) -> dict[str, Any]:
        payload = self._project_assist_payload(profile)
        result = self._call("project_assistant", payload)
        return self._normalized_project_assist_result(result)

    def assist_project_edit_streaming(self, profile: dict[str, Any], on_delta=None) -> dict[str, Any]:
        payload = self._project_assist_payload(profile)
        messages = build_messages("project_assistant", payload)
        _append_to_first_system_before_user(
            messages,
            "输出必须是 JSON object，字段要求："
            + json.dumps(SCHEMA_HINTS["project_assistant"], ensure_ascii=False)
            + "。流式输出时仍只输出这个 JSON object，不要输出说明、寒暄或 Markdown 代码块。",
        )
        config = getattr(self.llm, "config", {})
        model = config.get("chat_model") or config.get("review_model") or ""
        chunks: list[str] = []

        def collect(delta: str) -> None:
            chunks.append(delta)
            if on_delta:
                on_delta(delta)

        try:
            text = self.llm.stream_text(model, messages, collect)
            raw = text or "".join(chunks)
            result = self._normalized_project_assist_result(parse_json_response(raw))
            self.store.save_llm_call_log(
                {
                    "project_id": payload.get("project", {}).get("id") or payload.get("project_id"),
                    "agent_name": "project_assistant",
                    "model": model,
                    "request_summary": self._request_summary(payload),
                    "response_summary": raw[:500],
                    "success": True,
                }
            )
        except Exception as exc:
            self.store.save_llm_call_log(
                {
                    "project_id": payload.get("project", {}).get("id") or payload.get("project_id"),
                    "agent_name": "project_assistant",
                    "model": model,
                    "request_summary": self._request_summary(payload),
                    "response_summary": "".join(chunks)[:500],
                    "success": False,
                    "error": str(exc),
                }
            )
            raise
        return result

    def _project_assist_payload(self, profile: dict[str, Any] | None) -> dict[str, Any]:
        profile = dict(profile or {})
        selected_tags = profile.get("selected_tags")
        if not isinstance(selected_tags, dict):
            selected_tags = {}
        normalized_tags = self._normalized_selected_tags(selected_tags)
        return {
            "project_id": profile.get("project_id"),
            "project": self._compact_project_for_assist(profile.get("project")),
            "selected_tags": {
                "selected_genre_tags": self._text_list(normalized_tags.get("genre")),
                "selected_setting_tags": self._text_list(normalized_tags.get("setting")),
                "selected_character_tags": self._text_list(normalized_tags.get("character")),
                "selected_structure_tags": self._text_list(normalized_tags.get("structure")),
                "selected_style_tags": self._text_list(normalized_tags.get("style")),
                "selected_forbidden_tags": self._text_list(normalized_tags.get("forbidden")),
            },
            "exclude_tags": self._text_list(profile.get("exclude_tags")),
            "dialogue_quote_style": str(profile.get("dialogue_quote_style") or "cn_quotes").strip(),
            "direction": str(profile.get("direction") or "").strip(),
            "selected_tag_definitions": self._project_assist_tag_definitions(normalized_tags),
        }

    @staticmethod
    def _compact_project_for_assist(project: Any) -> dict[str, Any]:
        project = project if isinstance(project, dict) else {}
        fields = ("id", *PROJECT_ASSIST_PATCH_FIELDS)
        return {field: project.get(field, "") for field in fields if project.get(field) not in (None, "")}

    def _project_assist_tag_definitions(self, normalized_tags: dict[str, Any]) -> list[dict[str, Any]]:
        fields = {
            "genre": "genre_tags",
            "setting": "setting_tags",
            "character": "character_tags",
            "structure": "structure_tags",
            "style": "style_tags",
            "forbidden": "forbidden_tags",
        }
        catalog = list_style_tag_catalog()
        definitions: list[dict[str, Any]] = []
        for field, category in fields.items():
            by_id = {str(tag.get("id", "")): tag for tag in catalog.get(category, [])}
            for tag_id in self._text_list(normalized_tags.get(field)):
                tag = by_id.get(tag_id)
                if tag is None:
                    definitions.append({"category": category, "id": tag_id, "label": tag_id})
                else:
                    definitions.append({"category": category, **tag})
        return definitions

    @staticmethod
    def _normalized_project_assist_result(result: dict[str, Any]) -> dict[str, Any]:
        result = result if isinstance(result, dict) else {}
        patch = result.get("project_patch") if isinstance(result.get("project_patch"), dict) else {}
        normalized_patch = {
            field: str(patch.get(field) or "").strip()
            for field in PROJECT_ASSIST_PATCH_FIELDS
            if str(patch.get(field) or "").strip()
        }
        warnings = result.get("warnings")
        if not isinstance(warnings, list):
            warnings = []
        return {
            "project_patch": normalized_patch,
            "reasoning_summary": str(result.get("reasoning_summary") or "").strip(),
            "warnings": [str(item).strip() for item in warnings if str(item).strip()],
        }

    def expand_global_concept(self, project_id: int, planning_options: dict[str, Any] | None = None) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        outline_planning = self._outline_planning(project, planning_options)
        result = self._outline_expansion_result(
            self._call(
                "global_architect",
                self._outline_expansion_payload(project_id, project, outline_planning),
            )
        )
        result["outline_planning"] = outline_planning
        content = result.get("expanded_outline") or json.dumps(result, ensure_ascii=False, indent=2)
        version_id = self.store.save_version(
            {
                "project_id": project_id,
                "kind": "global_outline",
                "label": self._outline_version_label(outline_planning),
                "content": content,
                "metadata": result,
            }
        )
        return {"version_id": version_id, **result}

    def expand_global_concept_streaming(
        self,
        project_id: int,
        on_delta=None,
        planning_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        outline_planning = self._outline_planning(project, planning_options)
        payload = self._with_project_writing_constraints(
            self._outline_expansion_payload(project_id, project, outline_planning)
        )
        messages = build_messages("global_architect", payload, output_json=False)
        _append_to_first_system_before_user(
            messages,
            "本次为流式输出：直接输出全书故事大纲正文。不要输出 JSON、代码块、字段名、解释、寒暄、章节列表、小节列表或字数分配。不要把内容写成设定清单；用自然段讲清楚整本小说的故事走向。",
        )
        config = getattr(self.llm, "config", {})
        model = config.get("review_model") or config.get("chat_model") or ""
        chunks: list[str] = []

        def collect(delta: str) -> None:
            chunks.append(delta)
            if on_delta:
                on_delta(delta)

        try:
            text = self.llm.stream_text(model, messages, collect)
            raw = (text or "".join(chunks)).strip()
            if not raw:
                raise ValueError("全书故事大纲为空")
            result = self._outline_expansion_result({"expanded_outline": raw, "source": "streaming_text"})
            result["outline_planning"] = outline_planning
            self.store.save_llm_call_log(
                {
                    "project_id": project_id,
                    "agent_name": "global_architect",
                    "model": model,
                    "request_summary": self._request_summary(payload),
                    "response_summary": raw[:500],
                    "success": True,
                }
            )
        except Exception as exc:
            self.store.save_llm_call_log(
                {
                    "project_id": project_id,
                    "agent_name": "global_architect",
                    "model": model,
                    "request_summary": self._request_summary(payload),
                    "response_summary": "".join(chunks)[:500],
                    "success": False,
                    "error": str(exc),
                }
            )
            raise
        content = result.get("expanded_outline") or json.dumps(result, ensure_ascii=False, indent=2)
        version_id = self.store.save_version(
            {
                "project_id": project_id,
                "kind": "global_outline",
                "label": self._outline_version_label(outline_planning),
                "content": content,
                "metadata": result,
            }
        )
        return {"version_id": version_id, **result}

    def confirm_outline_split(self, project_id: int, version_id: int) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        version = self._require(self.store.get_version(version_id), "version")
        metadata = self._loads(version.get("metadata_json")) or self._loads(version.get("content"))
        split_metadata = self._outline_split_metadata(project, version, metadata)
        return self._apply_outline_split(project_id, project, split_metadata)

    def confirm_outline_split_streaming(self, project_id: int, version_id: int, on_delta=None) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        version = self._require(self.store.get_version(version_id), "version")
        metadata = self._loads(version.get("metadata_json")) or self._loads(version.get("content"))
        if isinstance(metadata.get("chapters"), list):
            return self._apply_outline_split(project_id, project, self._limit_serial_split_to_capacity(metadata))

        payload = self._outline_split_payload(project, version, metadata)
        messages = build_messages("outline_splitter", self._with_project_writing_constraints(payload))
        _append_to_first_system_before_user(
            messages,
            "输出必须是 JSON object，字段要求："
            + json.dumps(SCHEMA_HINTS["outline_splitter"], ensure_ascii=False),
        )
        config = getattr(self.llm, "config", {})
        model = config.get("chat_model") or config.get("review_model") or ""
        chunks: list[str] = []

        def collect(delta: str) -> None:
            chunks.append(delta)
            if on_delta:
                on_delta(delta)

        try:
            text = self.llm.stream_text(model, messages, collect)
            raw = text or "".join(chunks)
            split_metadata = parse_json_response(raw)
            split_metadata = self._with_split_planning(split_metadata, metadata)
            self.store.save_llm_call_log(
                {
                    "project_id": project_id,
                    "agent_name": "outline_splitter",
                    "model": model,
                    "request_summary": self._request_summary(self._with_project_writing_constraints(payload)),
                    "response_summary": raw[:500],
                    "success": True,
                }
            )
        except Exception as exc:
            self.store.save_llm_call_log(
                {
                    "project_id": project_id,
                    "agent_name": "outline_splitter",
                    "model": model,
                    "request_summary": self._request_summary(self._with_project_writing_constraints(payload)),
                    "response_summary": "".join(chunks)[:500],
                    "success": False,
                    "error": str(exc),
                }
            )
            raise
        self._save_outline_split_version(project_id, split_metadata)
        return self._apply_outline_split(project_id, project, split_metadata)

    def _apply_outline_split(
        self,
        project_id: int,
        project: dict[str, Any],
        split_metadata: dict[str, Any],
    ) -> dict[str, Any]:
        chapters = split_metadata.get("chapters", [])
        outline_planning = self._outline_planning(project, split_metadata.get("outline_planning"))
        self._apply_section_word_budget(
            chapters,
            parse_length_target(outline_planning.get("planning_target_words")) or parse_length_target(project.get("length_target")),
            parse_length_target(outline_planning.get("default_section_target_words")),
        )
        append_mode = (
            outline_planning.get("outline_mode") == OUTLINE_MODE_SERIAL
            and outline_planning.get("serial_action") == SERIAL_ACTION_NEXT_PART
        )
        chapter_offset = self._chapter_number_offset(project_id) if append_mode else 0
        if not append_mode:
            self.store.reset_outline_split_content(project_id)
        created_chapters = 0
        created_sections = 0
        for index, chapter_data in enumerate(chapters, 1):
            chapter_number = chapter_offset + index if append_mode else chapter_data.get("number", index)
            chapter_id = self.store.save_chapter(
                project_id,
                {**chapter_data, "number": chapter_number, "status": "planned"},
            )
            created_chapters += 1
            for section_data in chapter_data.get("sections", []):
                section_payload = {**section_data, "status": "planned"}
                if outline_planning.get("outline_mode") == OUTLINE_MODE_SERIAL:
                    section_payload = self._serial_density_section_payload(section_payload)
                self.store.save_section(chapter_id, section_payload)
                created_sections += 1
        world_items = 0
        for item in self._outline_world_item_candidates(split_metadata, self._existing_world_item_keys(project_id)):
            self.store.upsert_world_item(project_id, item)
            world_items += 1
        return {"chapters": created_chapters, "sections": created_sections, "world_items": world_items}

    def _serial_density_section_payload(self, section_data: dict[str, Any]) -> dict[str, Any]:
        data = dict(section_data)
        density_fields = (
            ("section_focus", "小节唯一重点"),
            ("immediate_goal", "即时目标"),
            ("immediate_obstacle", "即时阻力"),
            ("information_release", "信息释放"),
            ("ending_push", "结尾推动"),
        )
        scene_notes = [
            f"{label}：{str(data.get(key) or '').strip()}"
            for key, label in density_fields
            if str(data.get(key) or "").strip()
        ]
        if scene_notes:
            scene = str(data.get("scene") or "").strip()
            data["scene"] = "\n".join([part for part in [scene, *scene_notes] if part])
        if str(data.get("immediate_goal") or "").strip() and not str(data.get("goal") or "").strip():
            data["goal"] = str(data.get("immediate_goal") or "").strip()
        if str(data.get("immediate_obstacle") or "").strip() and not str(data.get("conflict") or "").strip():
            data["conflict"] = str(data.get("immediate_obstacle") or "").strip()
        if str(data.get("emotion_shift") or "").strip():
            data["emotion_shift"] = str(data.get("emotion_shift") or "").strip()
        if str(data.get("ending_push") or "").strip():
            must_happen = self._text_list(data.get("must_happen_json", data.get("must_happen", [])))
            ending_push = f"结尾推动：{str(data.get('ending_push') or '').strip()}"
            if ending_push not in must_happen:
                must_happen.append(ending_push)
            data["must_happen"] = must_happen
        density_guard = self._text_list(data.get("density_guard", []))
        if density_guard:
            forbidden = self._text_list(data.get("forbidden_json", data.get("forbidden", [])))
            for item in density_guard:
                guard = f"密度限制：{item}"
                if guard not in forbidden:
                    forbidden.append(guard)
            data["forbidden"] = forbidden
        return data

    def _chapter_number_offset(self, project_id: int) -> int:
        chapter_numbers = [
            int(chapter.get("number", 0) or 0)
            for chapter in self.store.list_chapters(project_id)
        ]
        return max(chapter_numbers) if chapter_numbers else 0

    def enrich_world_item(self, project_id: int, item_id: int, direction: str = "") -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        item = self._require(self.store.get_world_item(project_id, item_id), "world_item")
        payload = {"project": project, "world_item": item}
        if str(direction or "").strip():
            payload["enrich_direction"] = str(direction or "").strip()
        result = self._call("world_item_enricher", payload)
        details = self._merged_details(item.get("details_json"), result.get("details"))
        if item["kind"] == "character":
            details = normalize_character_card_details(details)
        enriched = {
            "id": item_id,
            "kind": item["kind"],
            "name": str(result.get("name", item.get("name", "")) or "").strip() or item["name"],
            "summary": result.get("summary", item.get("summary", "")),
            "details": details,
            "tags": self._merge_csv(item.get("tags", ""), result.get("tags", "AI补全")),
            "status": result.get("status") or item.get("status") or "active",
        }
        return {"world_item_id": item_id, "world_item": enriched, **result}

    def generate_world_item(self, project_id: int, kind: str) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        kind = validate_world_kind(kind)
        payload = self._world_item_creation_payload(project_id, project, kind)
        result = self._call_world_item_creator(project_id, payload)
        return self._save_generated_world_item(project_id, kind, result)

    def generate_world_item_streaming(self, project_id: int, kind: str, on_delta=None) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        kind = validate_world_kind(kind)
        payload = self._world_item_creation_payload(project_id, project, kind)
        messages = build_messages("world_item_creator", payload)
        _append_to_first_system_before_user(
            messages,
            "输出必须是 JSON object，字段要求："
            + json.dumps(SCHEMA_HINTS["world_item_creator"], ensure_ascii=False)
            + "。流式输出时仍只输出这个 JSON object，不要输出说明、寒暄或 Markdown 代码块。",
        )
        model = self.llm.config.get("chat_model") or self.llm.config.get("review_model") or ""
        chunks: list[str] = []

        def collect(delta: str) -> None:
            chunks.append(delta)
            if on_delta:
                on_delta(delta)

        try:
            text = self.llm.stream_text(model, messages, collect)
            raw = text or "".join(chunks)
            result = parse_json_response(raw)
            self.store.save_llm_call_log(
                {
                    "project_id": project_id,
                    "agent_name": "world_item_creator",
                    "model": model,
                    "request_summary": self._request_summary(payload),
                    "response_summary": raw[:500],
                    "success": True,
                }
            )
        except Exception as exc:
            self.store.save_llm_call_log(
                {
                    "project_id": project_id,
                    "agent_name": "world_item_creator",
                    "model": model,
                    "request_summary": self._request_summary(payload),
                    "response_summary": "".join(chunks)[:500],
                    "success": False,
                    "error": str(exc),
                }
            )
            raise
        return self._save_generated_world_item(project_id, kind, result)

    def generate_tagged_character(self, project_id: int, profile: dict[str, Any]) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        payload = self._tagged_character_payload(project_id, project, profile)
        result = self._call("tagged_character_creator", payload)
        return self._save_tagged_character(project_id, result, payload)

    def generate_tagged_character_streaming(
        self,
        project_id: int,
        profile: dict[str, Any],
        on_delta=None,
    ) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        payload = self._tagged_character_payload(project_id, project, profile)
        messages = build_messages("tagged_character_creator", payload)
        _append_to_first_system_before_user(
            messages,
            "输出必须是 JSON object，字段要求："
            + json.dumps(SCHEMA_HINTS["tagged_character_creator"], ensure_ascii=False)
            + "。流式输出时仍只输出这个 JSON object，不要输出说明、寒暄或 Markdown 代码块。",
        )
        model = self.llm.config.get("chat_model") or self.llm.config.get("review_model") or ""
        chunks: list[str] = []

        def collect(delta: str) -> None:
            chunks.append(delta)
            if on_delta:
                on_delta(delta)

        try:
            text = self.llm.stream_text(model, messages, collect)
            raw = text or "".join(chunks)
            result = parse_json_response(raw)
            self.store.save_llm_call_log(
                {
                    "project_id": project_id,
                    "agent_name": "tagged_character_creator",
                    "model": model,
                    "request_summary": self._request_summary(payload),
                    "response_summary": raw[:500],
                    "success": True,
                }
            )
        except Exception as exc:
            self.store.save_llm_call_log(
                {
                    "project_id": project_id,
                    "agent_name": "tagged_character_creator",
                    "model": model,
                    "request_summary": self._request_summary(payload),
                    "response_summary": "".join(chunks)[:500],
                    "success": False,
                    "error": str(exc),
                }
            )
            raise
        return self._save_tagged_character(project_id, result, payload)

    def _world_item_creation_payload(self, project_id: int, project: dict[str, Any], kind: str) -> dict[str, Any]:
        payload = {"project": self._world_item_creation_project_context(project), "current_kind": kind}
        outline = self._latest_outline_snapshot(project_id)
        if outline:
            payload["current_outline"] = self._compact_outline_snapshot(outline)
        return payload

    def _tagged_character_payload(
        self,
        project_id: int,
        project: dict[str, Any],
        profile: dict[str, Any],
    ) -> dict[str, Any]:
        normalized_profile = self._normalized_tagged_character_profile(profile)
        payload = {
            "project": self._world_item_creation_project_context(project),
            "current_kind": "character",
            "character_generation_profile": normalized_profile,
            "selected_tag_definitions": self._tagged_character_tag_definitions(normalized_profile),
            "existing_characters": self._compact_existing_characters(project_id),
        }
        outline = self._latest_outline_snapshot(project_id)
        if outline:
            payload["current_outline"] = self._compact_outline_snapshot(outline)
        return payload

    def _normalized_tagged_character_profile(self, profile: dict[str, Any]) -> dict[str, Any]:
        profile = profile if isinstance(profile, dict) else {}
        role_profile = str(profile.get("role_profile") or "protagonist").strip()
        allowed_roles = {"protagonist", "pov", "ensemble_main", "supporting"}
        if role_profile not in allowed_roles:
            role_profile = "protagonist"
        return {
            "mode": "tagged_character",
            "role_profile": role_profile,
            "selected_character_tags": self._text_list(profile.get("selected_character_tags")),
            "selected_setting_tags": self._text_list(profile.get("selected_setting_tags")),
            "selected_style_tags": self._text_list(profile.get("selected_style_tags")),
            "selected_forbidden_tags": self._text_list(profile.get("selected_forbidden_tags")),
            "generation_direction": str(profile.get("generation_direction") or "").strip(),
        }

    def _tagged_character_tag_definitions(self, profile: dict[str, Any]) -> list[dict[str, Any]]:
        fields = {
            "selected_character_tags": "character_tags",
            "selected_setting_tags": "setting_tags",
            "selected_style_tags": "style_tags",
            "selected_forbidden_tags": "forbidden_tags",
        }
        catalog = list_style_tag_catalog()
        definitions: list[dict[str, Any]] = []
        for field, category in fields.items():
            by_id = {str(tag.get("id", "")): tag for tag in catalog.get(category, [])}
            for tag_id in self._text_list(profile.get(field)):
                tag = by_id.get(tag_id)
                if tag is None:
                    definitions.append(
                        {
                            "category": category,
                            "id": tag_id,
                            "label": tag_id,
                            "style_rule": "",
                            "usage_rule": "用户本次角色创建选择的自定义标签。",
                            "requires_memory": False,
                            "memory_kinds": [],
                        }
                    )
                else:
                    definitions.append({"category": category, **tag})
        return definitions

    def _compact_existing_characters(self, project_id: int) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        for item in self.store.list_world_items(project_id, "character"):
            details = self._loads(item.get("details_json"))
            fields = character_basic_fields_from_details(details)
            cards.append(
                {
                    "name": item.get("name", ""),
                    "summary": item.get("summary", ""),
                    "tags": item.get("tags", ""),
                    "identity": fields.get("identity", ""),
                    "personality": fields.get("personality", ""),
                    "motivation": fields.get("motivation", ""),
                    "speech_style": fields.get("speech_style", ""),
                    "role_flags": fields.get("role_flags", {}),
                }
            )
        return cards

    def _call_world_item_creator(self, project_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        messages = build_messages("world_item_creator", payload)
        try:
            result = self.llm.chat_json("world_item_creator", messages, SCHEMA_HINTS.get("world_item_creator"))
            self.store.save_llm_call_log(
                {
                    "project_id": project_id,
                    "agent_name": "world_item_creator",
                    "model": self.llm.config.get("chat_model", ""),
                    "request_summary": self._request_summary(payload),
                    "response_summary": json.dumps(result, ensure_ascii=False)[:500],
                    "success": True,
                }
            )
            return result
        except Exception as exc:
            self.store.save_llm_call_log(
                {
                    "project_id": project_id,
                    "agent_name": "world_item_creator",
                    "model": self.llm.config.get("chat_model", ""),
                    "request_summary": self._request_summary(payload),
                    "response_summary": "",
                    "success": False,
                    "error": str(exc),
                }
            )
            raise

    def _save_generated_world_item(self, project_id: int, kind: str, result: dict[str, Any]) -> dict[str, Any]:
        created = {
            "kind": kind,
            "name": str(result.get("name", "") or "").strip() or f"新{kind}",
            "summary": str(result.get("summary", "") or "").strip(),
            "details": self._normalized_world_item_details(
                kind,
                result.get("details") if isinstance(result.get("details"), dict) else {},
            ),
            "tags": str(result.get("tags", "") or "").strip(),
            "status": str(result.get("status", "") or "candidate").strip() or "candidate",
        }
        item_id = self.store.save_world_item(project_id, created)
        saved = self.store.get_world_item(project_id, item_id) or {**created, "id": item_id}
        return {"world_item_id": item_id, "world_item": saved, **result}

    def _save_tagged_character(
        self,
        project_id: int,
        result: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        profile = payload.get("character_generation_profile", {})
        tag_definitions = payload.get("selected_tag_definitions", [])
        details = result.get("details") if isinstance(result.get("details"), dict) else {}
        details = self._normalized_tagged_character_details(details, profile, tag_definitions)
        labels = [
            str(tag.get("label") or tag.get("id") or "").strip()
            for tag in tag_definitions
            if str(tag.get("label") or tag.get("id") or "").strip()
        ]
        saved_result = {
            **result,
            "kind": "character",
            "details": details,
            "tags": self._merge_csv(result.get("tags", ""), "角色卡,AI生成,标签化生成", ",".join(labels)),
            "status": result.get("status") or "candidate",
        }
        return self._save_generated_world_item(project_id, "character", saved_result)

    def _normalized_tagged_character_details(
        self,
        details: dict[str, Any],
        profile: dict[str, Any],
        tag_definitions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        details = dict(details)
        role = str(profile.get("role_profile") or "protagonist").strip()
        details["role_flags"] = {
            "protagonist": role == "protagonist",
            "pov": role == "pov",
            "ensemble_main": role == "ensemble_main",
            "supporting": role == "supporting",
        }
        modules = details.get("modules")
        if not isinstance(modules, dict):
            modules = {}
        for tag in tag_definitions:
            tag_id = str(tag.get("id", "") or "").strip()
            memory_kinds = tag.get("memory_kinds", [])
            if (
                tag_id
                and tag.get("requires_memory")
                and isinstance(memory_kinds, list)
                and "character" in memory_kinds
                and tag_id not in modules
            ):
                usage_rule = str(tag.get("usage_rule") or "").strip()
                modules[tag_id] = {
                    "enabled": True,
                    "summary": usage_rule or str(tag.get("style_rule") or "").strip(),
                    "constraints": [usage_rule] if usage_rule else [],
                }
        details["modules"] = modules
        if not isinstance(details.get("relationships"), list):
            details["relationships"] = []
        for key in ("identity", "personality", "motivation", "speech_style"):
            details[key] = str(details.get(key, "") or "").strip()
        return normalize_character_card_details(details)

    def _world_item_creation_project_context(self, project: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": project.get("id"),
            "title": project.get("title", ""),
            "genre": project.get("genre", ""),
            "style": self._truncate_text(project.get("style", ""), 600),
            "target_readers": self._truncate_text(project.get("target_readers", ""), 400),
            "length_target": project.get("length_target", ""),
            "pov": project.get("pov", ""),
            "world_summary": self._truncate_text(project.get("world_summary", ""), 1200),
            "writing_style_guide": self._truncate_text(project.get("writing_style_guide", ""), 800),
            "global_concept": self._truncate_text(project.get("global_concept", ""), 1200),
        }

    def _compact_outline_snapshot(self, outline: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": outline.get("id"),
            "label": outline.get("label", ""),
            "content": self._truncate_text(outline.get("content", ""), 2500),
        }

    def generate_default_main_character(self, project_id: int) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        result = self._call("main_character_generator", {"project": project})
        details = result.get("details") if isinstance(result.get("details"), dict) else {}
        details = normalize_character_card_details(details)
        role_flags = details.get("role_flags")
        if not isinstance(role_flags, dict) or not any(role_flags.values()):
            details["role_flags"] = {
                "protagonist": True,
                "pov": False,
                "ensemble_main": False,
                "supporting": False,
            }
        details.setdefault("modules", {})
        item = {
            "kind": "character",
            "name": str(result.get("name", "") or "").strip() or "默认主角",
            "summary": str(result.get("summary", "") or "").strip(),
            "details": details,
            "tags": self._merge_csv(result.get("tags", ""), "主角,AI生成"),
            "status": result.get("status") or "candidate",
        }
        item_id = self.store.save_world_item(project_id, item)
        saved = self.store.get_world_item(project_id, item_id) or {**item, "id": item_id}
        return {"world_item_id": item_id, "world_item": saved, **result}

    def write_chapter_memory(self, project_id: int, chapter_id: int) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        chapter = self._require(self.store.get_chapter(chapter_id), "chapter")
        finalized_sections = self.store.list_finalized_section_versions(chapter_id)
        if not finalized_sections:
            raise ValueError("章节没有已定稿小节，不能反写章末记忆")
        result = self._call(
            "chapter_memory_writer",
            {
                "project": project,
                "chapter": chapter,
                "finalized_sections": finalized_sections,
                "called_world_items": self._chapter_retrieved_world_items(project_id, chapter_id),
            },
        )
        saved_ids = [
            self.store.upsert_world_item(project_id, item)
            for item in self._chapter_memory_world_items(result)
        ]
        return {
            "chapter_id": chapter_id,
            "world_items": len(saved_ids),
            "world_item_ids": saved_ids,
            "notes": result.get("notes", ""),
        }

    def generate_chapter_plan(self, project_id: int, chapter_id: int) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        chapter = self._require(self.store.get_chapter(chapter_id), "chapter")
        context = self._with_retrieval_trace(
            retrieve_context(self.store, project_id, chapter_id, None, chapter.get("goal", ""), self.llm)
        )
        result = self._call("chapter_architect", {"project": project, "chapter": chapter, "context": context})
        outline = result.get("chapter_plan") or json.dumps(result, ensure_ascii=False, indent=2)
        self.store.save_chapter(project_id, {**chapter, "outline": outline, "goal": result.get("goal", chapter.get("goal", "")), "status": "planned"})
        version_id = self.store.save_version(
            {
                "project_id": project_id,
                "chapter_id": chapter_id,
                "kind": "chapter_plan",
                "label": "章节架构",
                "content": outline,
                "metadata": result,
            }
        )
        return {"version_id": version_id, **result}

    def generate_section_plan(self, project_id: int, section_id: int) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        section = self._require(self.store.get_section(section_id), "section")
        chapter = self._require(self.store.get_chapter(section["chapter_id"]), "chapter")
        context = self._with_retrieval_trace(
            retrieve_context(self.store, project_id, chapter["id"], section_id, section.get("goal", ""), self.llm)
        )
        result = self._call("section_planner", {"project": project, "chapter": chapter, "section": section, "context": context})
        planned = result.get("section") or result
        self.store.save_section(chapter["id"], {**section, **planned, "status": "planned"})
        version_id = self.store.save_version(
            {
                "project_id": project_id,
                "chapter_id": chapter["id"],
                "section_id": section_id,
                "kind": "section_plan",
                "label": "小节规划",
                "content": json.dumps(planned, ensure_ascii=False, indent=2),
                "metadata": result,
            }
        )
        return {"version_id": version_id, **result}

    def direct_scene(self, project_id: int, section_id: int) -> dict[str, Any]:
        return self._section_step(
            project_id,
            section_id,
            "scene_director",
            "scene_plan",
            "场景导演",
            version_kind="scene_plan",
        )

    def generate_dialogue_psychology(self, project_id: int, section_id: int) -> dict[str, Any]:
        return self._section_step(
            project_id,
            section_id,
            "dialogue_psychology",
            "dialogue_rules",
            "对白心理",
            version_kind="dialogue_plan",
        )

    def write_section_draft(self, project_id: int, section_id: int, mode: str = "rough") -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        section = self._require(self.store.get_section(section_id), "section")
        if section.get("status") == "finalized":
            raise ValueError("小节已定稿，不能覆盖生成")
        chapter = self._require(self.store.get_chapter(section["chapter_id"]), "chapter")
        context = self._with_retrieval_trace(
            retrieve_context(self.store, project_id, chapter["id"], section_id, section.get("goal", ""), self.llm)
        )
        draft_payload = self._section_writing_payload(project, chapter, section, context, mode)
        with self.llm.override_params(self._style_sampling_overrides(project)):
            result = self._call("draft_writer", draft_payload)
        content = result.get("content", "")
        version_id = self.store.save_version(
            {
                "project_id": project_id,
                "chapter_id": chapter["id"],
                "section_id": section_id,
                "kind": "draft",
                "label": "粗稿" if mode == "rough" else mode,
                "content": content,
                "metadata": self._draft_metadata(result, context, draft_payload, mode),
            }
        )
        self.store.update_section_status(section_id, "generated")
        return {"version_id": version_id, **result}

    def write_section_draft_streaming(
        self,
        project_id: int,
        section_id: int,
        mode: str = "rough",
        on_delta=None,
    ) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        section = self._require(self.store.get_section(section_id), "section")
        if section.get("status") == "finalized":
            raise ValueError("小节已定稿，不能覆盖生成")
        chapter = self._require(self.store.get_chapter(section["chapter_id"]), "chapter")
        context = self._with_retrieval_trace(
            retrieve_context(self.store, project_id, chapter["id"], section_id, section.get("goal", ""), self.llm)
        )
        stream_payload = self._section_writing_payload(project, chapter, section, context, mode)
        payload = self._with_project_writing_constraints(stream_payload)
        messages = build_messages("draft_writer", payload, output_json=False)
        _append_to_first_system_before_user(messages, "这次只输出正文内容本身，不要输出 JSON、标题、说明或寒暄。")
        model = self.llm.config.get("chat_model") or self.llm.config.get("review_model") or ""
        chunks: list[str] = []

        def collect(delta: str) -> None:
            chunks.append(delta)
            if on_delta:
                on_delta(delta)

        try:
            with self.llm.override_params(self._style_sampling_overrides(project)):
                content = self.llm.stream_text(model, messages, collect)
            result = {"content": content or "".join(chunks), "notes": "streaming"}
            self.store.save_llm_call_log(
                {
                    "project_id": project_id,
                    "agent_name": "draft_writer",
                    "model": model,
                    "request_summary": self._request_summary(payload),
                    "response_summary": result["content"][:500],
                    "success": True,
                }
            )
        except Exception as exc:
            self.store.save_llm_call_log(
                {
                    "project_id": project_id,
                    "agent_name": "draft_writer",
                    "model": model,
                    "request_summary": self._request_summary(payload),
                    "response_summary": "",
                    "success": False,
                    "error": str(exc),
                }
            )
            raise
        version_id = self.store.save_version(
            {
                "project_id": project_id,
                "chapter_id": chapter["id"],
                "section_id": section_id,
                "kind": "draft",
                "label": "粗稿" if mode == "rough" else mode,
                "content": result["content"],
                "metadata": self._draft_metadata(result, context, stream_payload, mode),
            }
        )
        self.store.update_section_status(section_id, "generated")
        return {"version_id": version_id, **result}

    def review_section(self, project_id: int, section_id: int, version_id: int) -> dict[str, Any]:
        project = self._require(self.store.get_project(project_id), "project")
        section = self._require(self.store.get_section(section_id), "section")
        chapter = self._require(self.store.get_chapter(section["chapter_id"]), "chapter")
        version = self._require(self.store.get_version(version_id), "version")
        context = self._with_retrieval_trace(
            retrieve_context(self.store, project_id, chapter["id"], section_id, section.get("goal", ""), self.llm)
        )
        review_payload = self._section_writing_payload(project, chapter, section, context, "review")
        review_payload["draft"] = version["content"]
        diagnostic_passes = (
            ("reviewer", ["consistency", "pov"]),
            ("style_reviewer", ["style", "pacing"]),
            ("voice_reviewer", ["voice", "ooc"]),
        )
        issues: list[dict[str, str]] = []
        summaries: list[str] = []
        with self.llm.override_params(self._style_sampling_overrides(project)):
            for agent_name, dimensions in diagnostic_passes:
                result = self._call(
                    agent_name,
                    {**review_payload, "review_dimensions": dimensions},
                )
                issues.extend(validate_review_issues(result))
                summary = str(result.get("summary") or "").strip()
                if summary:
                    summaries.append(summary)
        summary_text = "\n".join(summaries)
        categories = sorted({str(issue.get("type") or "consistency") for issue in issues})
        saved_id = self.store.save_version(
            {
                "project_id": project_id,
                "chapter_id": chapter["id"],
                "section_id": section_id,
                "kind": "review",
                "label": "审稿意见",
                "content": json.dumps({"issues": issues, "summary": summary_text}, ensure_ascii=False, indent=2),
                "metadata": self._metadata_with_trace(
                    {
                        "issues": issues,
                        "summary": summary_text,
                        "source_version_id": int(version_id),
                        "diagnostic_categories": categories,
                        "diagnostic_passes": [name for name, _ in diagnostic_passes],
                        "character_voice_names": self._voice_pack_names(review_payload),
                    },
                    context,
                ),
            }
        )
        self.store.update_section_status(section_id, "review_pending")
        return {"version_id": saved_id, "issues": issues, "summary": summary_text}

    def rewrite_section(
        self,
        project_id: int,
        section_id: int,
        version_id: int,
        review_id: int,
        rewrite_mode: str,
        preserve: list[str] | None = None,
        direction: str = "",
    ) -> dict[str, Any]:
        section = self._require(self.store.get_section(section_id), "section")
        if section.get("status") == "finalized":
            raise ValueError("小节已定稿，不能改写")
        project = self._require(self.store.get_project(project_id), "project")
        draft = self._require(self.store.get_version(version_id), "draft")
        review = self._require(self.store.get_version(review_id), "review")
        review_data = self._loads(review.get("content"))
        issues = validate_review_issues(review_data)
        chapter = self._require(self.store.get_chapter(section["chapter_id"]), "chapter")
        context = self._with_retrieval_trace(
            retrieve_context(self.store, project_id, chapter["id"], section_id, section.get("goal", ""), self.llm)
        )
        request = self._section_writing_payload(project, chapter, section, context, "rewrite")
        request.update(build_rewrite_request(section, draft["content"], issues, rewrite_mode, preserve or [], direction))
        with self.llm.override_params(self._style_sampling_overrides(project)):
            result = self._call("rewriter", request)
        rewritten_content = str(result.get("content", "") or "")
        missing_preserved = [text for text in (preserve or []) if text and text not in rewritten_content]
        if missing_preserved:
            raise ValueError("改写结果未逐字保留用户锁定文本，已拒绝保存")
        chapter_id = section["chapter_id"]
        categories = sorted({str(issue.get("type") or "consistency") for issue in issues})
        saved_id = self.store.save_version(
            {
                "project_id": project_id,
                "chapter_id": chapter_id,
                "section_id": section_id,
                "kind": "rewrite",
                "label": rewrite_mode,
                "content": rewritten_content,
                "metadata": self._metadata_with_trace(
                    {
                        **result,
                        "source_version_id": int(version_id),
                        "review_version_id": int(review_id),
                        "rewrite_stage": "layered_local_rewrite",
                        "rewrite_mode": rewrite_mode,
                        "diagnostic_categories": categories,
                        "preserve_count": len(preserve or []),
                        "character_voice_names": self._voice_pack_names(request),
                    },
                    context,
                ),
            }
        )
        return {"version_id": saved_id, **result}

    def continue_next_section(self, section_id: int) -> dict[str, Any]:
        section = self._require(self.store.get_section(section_id), "section")
        if section.get("status") != "finalized":
            raise ValueError("上一节必须定稿后才能继续下一节")
        sections = self.store.list_sections(section["chapter_id"])
        for candidate in sections:
            if candidate["number"] > section["number"]:
                return candidate
        raise ValueError("当前章节没有下一节")

    def next_unfinalized_section(
        self, project_id: int, chapter_id: int, section_number: int, cross_chapter: bool
    ) -> dict[str, Any] | None:
        """CW-001 连续写作推进：返回下一个「未定稿」小节，跳过已定稿的，避免自动化重写已定稿内容。

        先在本章内找 number 更大且未定稿的最小节；找不到且 cross_chapter 时，
        再到后续章节里找第一个未定稿小节。全部已定稿则返回 None。
        """
        in_chapter = sorted(self.store.list_sections(chapter_id), key=lambda s: int(s.get("number", 0)))
        for candidate in in_chapter:
            if int(candidate.get("number", 0)) > int(section_number) and candidate.get("status") != "finalized":
                return candidate
        if not cross_chapter:
            return None
        chapters = self.store.list_chapters(project_id)
        index = next((i for i, c in enumerate(chapters) if int(c["id"]) == int(chapter_id)), None)
        if index is None:
            return None
        for chapter in chapters[index + 1:]:
            for candidate in sorted(self.store.list_sections(int(chapter["id"])), key=lambda s: int(s.get("number", 0))):
                if candidate.get("status") != "finalized":
                    return candidate
        return None

    def first_unfinalized_section(self, project_id: int) -> dict[str, Any] | None:
        """CW-002 断点续写：按阅读顺序返回全书第一个未定稿小节；全定稿返回 None。"""
        for chapter in self.store.list_chapters(project_id):
            for candidate in sorted(self.store.list_sections(int(chapter["id"])), key=lambda s: int(s.get("number", 0))):
                if candidate.get("status") != "finalized":
                    return candidate
        return None

    def count_writable_sections(
        self, project_id: int, start_section_id: int, cross_chapter: bool
    ) -> int:
        """CW-004 启动确认：从起始节起、按连续写作推进规则，将实际生成的小节数（含起始节）。"""
        start = self.store.get_section(start_section_id)
        if not start:
            return 0
        count = 1
        chapter_id = int(start["chapter_id"])
        number = int(start.get("number", 0))
        while True:
            nxt = self.next_unfinalized_section(project_id, chapter_id, number, cross_chapter)
            if not nxt:
                break
            count += 1
            chapter_id = int(nxt["chapter_id"])
            number = int(nxt.get("number", 0))
        return count

    def _section_step(
        self,
        project_id: int,
        section_id: int,
        agent_name: str,
        content_key: str,
        label: str,
        version_kind: str = "section_plan",
    ) -> dict[str, Any]:
        section = self._require(self.store.get_section(section_id), "section")
        project = self._require(self.store.get_project(project_id), "project")
        chapter = self._require(self.store.get_chapter(section["chapter_id"]), "chapter")
        context = self._with_retrieval_trace(
            retrieve_context(self.store, project_id, chapter["id"], section_id, section.get("goal", ""), self.llm)
        )
        result = self._call(agent_name, {"project": project, "chapter": chapter, "section": section, "context": context})
        version_id = self.store.save_version(
            {
                "project_id": project_id,
                "chapter_id": chapter["id"],
                "section_id": section_id,
                "kind": version_kind,
                "label": label,
                "content": result.get(content_key, json.dumps(result, ensure_ascii=False)),
                "metadata": result,
            }
        )
        return {"version_id": version_id, **result}

    def estimate_style_cost(
        self,
        sample_texts: list[str],
        sample_count: int = 12,
    ) -> dict[str, int]:
        """分析前的成本预估：抽样块数与近似输入 token。"""
        texts = [t for t in (sample_texts or [])]
        if not texts:
            return {"sampled_chunks": 0, "approx_input_tokens": 0}
        per = max(1, round(sample_count / len(texts)))
        sampled_chunks = 0
        sampled_chars = 0
        for text in texts:
            picked = sample_chunks(chunk(clean_text(text)), per)
            sampled_chunks += len(picked)
            sampled_chars += sum(len(piece["text"]) for piece in picked)
        return {"sampled_chunks": sampled_chunks, "approx_input_tokens": round(sampled_chars * 0.6)}

    def analyze_style_chunk(
        self,
        chunk_text: str,
        context: dict[str, Any] | None = None,
        on_delta: Any = None,
    ) -> dict[str, Any]:
        """Map：流式分析单个样本片段，返回局部文风观察。"""
        model = (
            self.llm.config.get("style_model")
            or self.llm.config.get("chat_model")
            or self.llm.config.get("review_model")
            or ""
        )
        payload = {"sample_excerpt": chunk_text, "context": context or {}}
        return self._style_stream_json("style_analyzer_chunk", payload, model, on_delta)

    def build_style_profile(
        self,
        observations: list[dict[str, Any]],
        local_metrics: dict[str, Any],
        context: dict[str, Any] | None = None,
        on_delta: Any = None,
    ) -> dict[str, Any]:
        """Reduce：流式把多段局部观察 + 本地统计聚合成项目级文风画像。"""
        model = (
            self.llm.config.get("style_model")
            or self.llm.config.get("review_model")
            or self.llm.config.get("chat_model")
            or ""
        )
        payload = {
            "chunk_observations": observations,
            "metrics": local_metrics,
            "context": context or {},
        }
        profile = dict(self._style_stream_json("style_profile_builder", payload, model, on_delta))
        profile.setdefault("version", 1)
        profile["source"] = "file_ingest"
        profile["metrics"] = local_metrics
        profile["sampling"] = recommend_sampling(local_metrics)
        return profile

    def _style_stream_json(
        self,
        agent_name: str,
        payload: dict[str, Any],
        model: str,
        on_delta: Any = None,
    ) -> dict[str, Any]:
        """以流式方式调用文风 Agent 并累积成 JSON，过程中把增量回传 on_delta。"""
        messages = build_messages(agent_name, payload)
        schema = SCHEMA_HINTS.get(agent_name)
        if schema:
            _append_to_first_system_before_user(
                messages,
                "输出必须是 JSON object，字段要求："
                + json.dumps(schema, ensure_ascii=False)
                + "。流式输出时仍只输出这个 JSON object，不要输出说明、寒暄或 Markdown 代码块。",
            )
        chunks: list[str] = []

        def collect(delta: str) -> None:
            chunks.append(delta)
            if on_delta:
                on_delta(delta)

        text = self.llm.stream_text(model, messages, collect)
        raw = text or "".join(chunks)
        return parse_json_response(raw)

    def analyze_style_samples(
        self,
        style_name: str,
        samples: list[dict[str, Any]],
        *,
        sample_count: int = 12,
        on_progress: Any = None,
        on_delta: Any = None,
        persist: bool = True,
        root: Any = style_library.DEFAULT_STYLES_ROOT,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """编排：清洗→抽样→Map→Reduce→（可选）落盘到全局文风库 styles/<name>/。

        samples: [{"name": str, "text": str, "sha1": optional str}]。
        对瞬时网络错误（连接重置/超时/5xx）做有界重试，避免单次 10054 中断整轮分析。
        若已有画像的 source_files sha1 与本次相同，直接返回缓存，不重复调用 LLM。
        """
        sample_list = list(samples or [])
        cleaned_texts: list[str] = []
        source_files: list[dict[str, Any]] = []
        for sample in sample_list:
            raw = str(sample.get("text", "") or "")
            cleaned = clean_text(raw)
            cleaned_texts.append(cleaned)
            source_files.append(
                {
                    "name": str(sample.get("name", "") or ""),
                    "sha1": str(sample.get("sha1") or text_sha1(raw)),
                    "chars": len(cleaned),
                }
            )
        if persist and style_name:
            cached = style_library.load_style_profile(style_name, root)
            if cached and self._same_source_sha1s(cached.get("source_files"), source_files):
                return cached

        observations: list[dict[str, Any]] = []
        per = max(1, round(sample_count / len(sample_list))) if sample_list else 0
        for cleaned in cleaned_texts:
            for piece in sample_chunks(chunk(cleaned), per):
                index = len(observations) + 1
                observations.append(
                    self._style_analysis_retry(
                        lambda text=piece["text"]: self.analyze_style_chunk(text, context, on_delta),
                        "style_analyzer_chunk",
                        f"文风分析·Map 第{index}段[{style_name}]",
                    )
                )
                if on_progress:
                    on_progress(len(observations))

        local_metrics = metrics("\n".join(cleaned_texts))
        profile = self._style_analysis_retry(
            lambda: self.build_style_profile(observations, local_metrics, context, on_delta),
            "style_profile_builder",
            f"文风分析·Reduce 聚合[{style_name}]",
        )
        profile["source_files"] = source_files
        if persist and style_name:
            style_library.write_style_profile(style_name, profile, root)
        return profile

    def _style_analysis_retry(self, action: Any, agent_name: str, stage: str) -> Any:
        """对文风分析的单次 LLM 调用做有界重试，仅重试瞬时网络/服务端错误。

        每次成功/失败都写入 LLM 调用日志，便于在“日志”页定位是哪一段、哪次重试断开。
        """
        delays = self.style_retry_delays or [0]
        attempts = len(delays) + 1
        for attempt in range(attempts):
            try:
                result = action()
            except LLMError as exc:
                text = str(exc)
                transient = (
                    "连接失败" in text
                    or "连接被" in text
                    or "重置" in text
                    or "读取响应超时" in text
                    or "timed out" in text.lower()
                    or any(
                        f"HTTP {code}" in text
                        for code in ("429", "500", "502", "503", "504", "524")
                    )
                )
                final = (not transient) or (attempt == attempts - 1)
                label = stage if final else f"{stage} 重试#{attempt + 1}"
                self._log_style_call(agent_name, label, success=False, error=text)
                if final:
                    raise
                time.sleep(delays[min(attempt, len(delays) - 1)])
            else:
                self._log_style_call(agent_name, stage, success=True)
                return result

    def _log_style_call(
        self,
        agent_name: str,
        stage: str,
        *,
        success: bool,
        error: str = "",
    ) -> None:
        """把文风分析调用写入 LLM 调用日志；store 缺失或失败时静默跳过。"""
        store = getattr(self, "store", None)
        if store is None or not hasattr(store, "save_llm_call_log"):
            return
        config = getattr(self.llm, "config", {}) or {}
        model = (
            config.get("style_model")
            or config.get("chat_model")
            or config.get("review_model")
            or ""
        )
        try:
            store.save_llm_call_log(
                {
                    "project_id": None,
                    "agent_name": agent_name,
                    "model": model,
                    "request_summary": stage,
                    "response_summary": "ok" if success else "",
                    "success": success,
                    "error": error,
                }
            )
        except Exception:  # noqa: BLE001 - logging must never break analysis
            pass

    def _with_style_profile(self, payload: dict[str, Any]) -> dict[str, Any]:
        """若项目引用了全局文风(style_ref)，把精简画像注入 payload（不含样本原文）。"""
        project = payload.get("project")
        if not project:
            return payload
        style_ref = str(project.get("style_ref", "") or "").strip()
        if not style_ref:
            return payload
        compact = compact_style_profile(style_library.load_style_profile(style_ref))
        if not compact:
            return payload
        return {**payload, "style_profile": compact}

    def _section_style_contract(
        self,
        project: dict[str, Any],
        section: dict[str, Any],
        style_profile: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """把项目风格与画像压成当前小节可执行且不携带样本原文的合同。"""
        constraints = build_project_writing_constraints(project)
        prompt_modules = constraints.get("prompt_modules")
        if not isinstance(prompt_modules, dict):
            prompt_modules = {}
        profile = style_profile if isinstance(style_profile, dict) else {}
        narrative_guidance: list[str] = []
        for value in (project.get("style"), project.get("writing_style_guide"), profile.get("summary")):
            text = str(value or "").strip()
            if text and text not in narrative_guidance:
                narrative_guidance.append(text)
        anti_ai_rules: list[str] = []
        raw_rules = profile.get("anti_ai_rules")
        if isinstance(raw_rules, list):
            for value in raw_rules:
                text = str(value or "").strip()
                if text and text not in anti_ai_rules:
                    anti_ai_rules.append(text)
        contract = {
            "pov": str(project.get("pov") or "").strip(),
            "dialogue_quote_style": prompt_modules.get("dialogue_quote_style")
            or project.get("dialogue_quote_style")
            or "",
            "narrative_guidance": narrative_guidance,
            "sentence": profile.get("sentence", {}),
            "paragraph": profile.get("paragraph", {}),
            "dialogue": profile.get("dialogue", {}),
            "description": profile.get("description", {}),
            "emotion": profile.get("emotion", {}),
            "pacing": profile.get("pacing", {}),
            "punctuation_conventions": profile.get("punctuation_conventions", {}),
            "scene_balance": {
                "goal": section.get("goal", ""),
                "conflict": section.get("conflict", ""),
                "emotion_shift": section.get("emotion_shift", ""),
                "target_words": section.get("target_words"),
                "rule": "动作、心理和对白按场景需要变化，不机械平均，不用解释性心理代替行动。",
            },
            "anti_ai_rules": anti_ai_rules,
            "active_style_tags": (prompt_modules.get("selected_tags") or {}).get("style", []),
        }
        return {key: value for key, value in contract.items() if value not in (None, "", [], {})}

    def _section_writing_payload(
        self,
        project: dict[str, Any],
        chapter: dict[str, Any],
        section: dict[str, Any],
        context: dict[str, Any],
        mode: str,
    ) -> dict[str, Any]:
        """组装正文、审稿和改写共用的稳定动态上下文顺序。"""
        styled = self._with_style_profile({"project": project})
        style_profile = styled.get("style_profile") if isinstance(styled.get("style_profile"), dict) else {}
        voice_pack = context.get("character_voice_pack")
        if not isinstance(voice_pack, dict):
            voice_pack = {"characters": [], "missing_characters": []}
        payload: dict[str, Any] = {
            "project": project,
            "chapter": chapter,
            "section": section,
            "mode": mode,
            "character_voice_pack": voice_pack,
            "missing_character_cards": voice_pack.get("missing_characters", []),
            "context": context,
        }
        scene_brief = self._latest_scene_brief(int(project["id"]), int(section["id"]))
        dialogue_brief = self._latest_dialogue_brief(int(project["id"]), int(section["id"]))
        if scene_brief:
            payload["scene_brief"] = scene_brief
        if dialogue_brief:
            payload["dialogue_brief"] = dialogue_brief
        if style_profile:
            payload["style_profile"] = style_profile
        payload["section_style_contract"] = self._section_style_contract(project, section, style_profile)
        return payload

    @staticmethod
    def _voice_pack_names(payload: dict[str, Any]) -> list[str]:
        pack = payload.get("character_voice_pack")
        if isinstance(pack, dict):
            pack = pack.get("characters", [])
        if not isinstance(pack, list):
            return []
        return [
            str(item.get("name") or "")
            for item in pack
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]

    def _draft_metadata(
        self,
        result: dict[str, Any],
        context: dict[str, Any],
        payload: dict[str, Any],
        mode: str,
    ) -> dict[str, Any]:
        return self._metadata_with_trace(
            {
                **result,
                "generation_mode": mode,
                "character_voice_names": self._voice_pack_names(payload),
                "style_contract_applied": bool(payload.get("section_style_contract")),
                "scene_plan_applied": bool(payload.get("scene_brief")),
                "dialogue_plan_applied": bool(payload.get("dialogue_brief")),
            },
            context,
        )

    def _latest_plan_metadata(
        self,
        project_id: int,
        section_id: int,
        kind: str,
        legacy_label: str,
    ) -> dict[str, Any] | None:
        versions = self.store.list_versions(project_id, section_id=section_id, kind=kind)
        if not versions:
            legacy = self.store.list_versions(project_id, section_id=section_id, kind="section_plan")
            versions = [row for row in legacy if str(row.get("label") or "") == legacy_label]
        if not versions:
            return None
        meta = self._loads(versions[0].get("metadata_json"))
        return meta or None

    def _latest_scene_brief(self, project_id: int, section_id: int) -> dict[str, Any] | None:
        """读取独立场景方案，并兼容旧版标签明确的 section_plan。"""
        return self._latest_plan_metadata(project_id, section_id, "scene_plan", "场景导演")

    def _latest_dialogue_brief(self, project_id: int, section_id: int) -> dict[str, Any] | None:
        """读取独立对白心理方案，并兼容旧版标签明确的 section_plan。"""
        return self._latest_plan_metadata(project_id, section_id, "dialogue_plan", "对白心理")

    def automate_review_rewrite(
        self,
        project_id: int,
        section_id: int,
        draft_version_id: int,
        rewrite_mode: str,
        preserve: list[str] | None = None,
        direction: str = "",
        max_rounds: int = 2,
    ) -> dict[str, Any]:
        """审稿→改写，若仍有高严重度问题则再复审改写，最多 max_rounds 轮。"""
        version_to_review = int(draft_version_id)
        last_rewrite: dict[str, Any] | None = None
        last_review_version_id: int | None = None
        review_rounds = 0
        rewrite_count = 0
        for index in range(max(1, max_rounds)):
            review = self.review_section(project_id, section_id, version_to_review)
            review_rounds += 1
            last_review_version_id = int(review["version_id"])
            high = any(str(issue.get("severity")) == "high" for issue in review.get("issues", []))
            if index > 0 and not high:
                break  # 上一轮改写后已无高严重度问题
            rewrite = self.rewrite_section(
                project_id, section_id, version_to_review, int(review["version_id"]),
                rewrite_mode, preserve or [], direction,
            )
            last_rewrite = rewrite
            rewrite_count += 1
            version_to_review = int(rewrite["version_id"])
            if not high:
                break  # 首轮即无高严重度问题，改一次即可
        return {
            "rewrite": last_rewrite,
            "review_version_id": last_review_version_id,
            "review_rounds": review_rounds,
            "rewrite_count": rewrite_count,
        }

    def _style_sampling_overrides(self, project: dict[str, Any] | None) -> dict[str, Any]:
        """项目所引用文风推荐的采样参数（temperature/top_p/penalties），无则返回 {}。"""
        if not project:
            return {}
        style_ref = str(project.get("style_ref", "") or "").strip()
        if not style_ref:
            return {}
        profile = style_library.load_style_profile(style_ref)
        sampling = profile.get("sampling") if isinstance(profile, dict) else None
        if not isinstance(sampling, dict):
            return {}
        keys = ("temperature", "top_p", "top_k", "presence_penalty", "frequency_penalty")
        return {key: sampling[key] for key in keys if sampling.get(key) is not None}

    @staticmethod
    def _same_source_sha1s(existing: Any, current: Any) -> bool:
        def sha1_set(value: Any) -> set[str]:
            if not isinstance(value, list):
                return set()
            return {
                str(item.get("sha1"))
                for item in value
                if isinstance(item, dict) and item.get("sha1")
            }

        new = sha1_set(current)
        return bool(new) and sha1_set(existing) == new

    def _call(self, agent_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload = self._with_project_writing_constraints(payload)
        messages = build_messages(agent_name, payload)
        try:
            result = self.llm.chat_json(agent_name, messages, SCHEMA_HINTS.get(agent_name))
            self.store.save_llm_call_log(
                {
                    "project_id": payload.get("project", {}).get("id") or payload.get("project_id"),
                    "agent_name": agent_name,
                    "model": self.llm.config.get("chat_model", ""),
                    "request_summary": self._request_summary(payload),
                    "response_summary": json.dumps(result, ensure_ascii=False)[:500],
                    "success": True,
                }
            )
            return result
        except Exception as exc:
            self.store.save_llm_call_log(
                {
                    "project_id": payload.get("project", {}).get("id") or payload.get("project_id"),
                    "agent_name": agent_name,
                    "model": self.llm.config.get("chat_model", ""),
                    "request_summary": self._request_summary(payload),
                    "response_summary": "",
                    "success": False,
                    "error": str(exc),
                }
            )
            raise

    def _outline_expansion_result(self, result: dict[str, Any]) -> dict[str, Any]:
        expanded = dict(result)
        expanded.pop("chapters", None)
        expanded.pop("world_items", None)
        expanded["source"] = expanded.get("source") or "global_expander"
        return expanded

    def main_character_cards(self, project_id: int) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        role_labels = {
            "protagonist": "主角",
            "pov": "POV",
            "ensemble_main": "群像主要角色",
            "supporting": "重要配角",
        }
        for item in self.store.list_world_items(project_id, "character"):
            details = self._loads(item.get("details_json"))
            fields = character_basic_fields_from_details(details)
            role_flags = fields.get("role_flags", {})
            roles = [
                label
                for key, label in role_labels.items()
                if isinstance(role_flags, dict) and role_flags.get(key)
            ]
            tags = str(item.get("tags", "") or "")
            if not roles:
                roles = [label for label in role_labels.values() if label in tags]
            if not roles:
                continue
            modules = details.get("modules") if isinstance(details.get("modules"), dict) else {}
            card = {
                "name": item.get("name", ""),
                "role": roles[0],
                "roles": roles,
                "summary": item.get("summary", ""),
                "tags": tags,
                "identity": fields.get("identity", ""),
                "personality": fields.get("personality", ""),
                "motivation": fields.get("motivation", ""),
                "speech_style": fields.get("speech_style", ""),
            }
            if modules:
                card["modules"] = modules
            cards.append(card)
        return cards

    def _outline_expansion_payload(
        self,
        project_id: int,
        project: dict[str, Any],
        planning_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        outline_planning = self._outline_planning(project, planning_options)
        payload = {
            "project": project,
            "project_length_target": outline_planning.get("planning_target_words") or project.get("length_target", ""),
            "outline_planning": outline_planning,
        }
        world_context = self.outline_world_context(project_id)
        if world_context:
            payload["outline_world_context"] = world_context
        main_character_cards = self.main_character_cards(project_id)
        if main_character_cards:
            payload["main_character_cards"] = main_character_cards
        return payload

    def _outline_planning(
        self,
        project: dict[str, Any],
        planning_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raw = planning_options or {}
        outline_mode = str(raw.get("outline_mode") or raw.get("mode") or OUTLINE_MODE_FULL_BOOK)
        if outline_mode not in {OUTLINE_MODE_FULL_BOOK, OUTLINE_MODE_SERIAL}:
            outline_mode = OUTLINE_MODE_FULL_BOOK
        serial_action = str(raw.get("serial_action") or SERIAL_ACTION_REVISE_CURRENT)
        if serial_action not in {SERIAL_ACTION_REVISE_CURRENT, SERIAL_ACTION_NEXT_PART}:
            serial_action = SERIAL_ACTION_REVISE_CURRENT
        planning_target_words = str(
            raw.get("planning_target_words")
            or raw.get("target_words")
            or project.get("length_target", "")
            or ""
        ).strip()
        planning_chapter_count = str(
            raw.get("planning_chapter_count")
            or raw.get("chapter_count")
            or raw.get("planning_section_count")
            or raw.get("section_count")
            or project.get("estimated_total_sections", "")
            or ""
        ).strip()
        default_chapter_target_words = str(
            raw.get("default_chapter_target_words")
            or raw.get("default_chapter_words")
            or raw.get("default_section_target_words")
            or project.get("default_section_target_words", "")
            or ""
        ).strip()
        if not default_chapter_target_words:
            total = parse_length_target(planning_target_words)
            chapters = parse_length_target(planning_chapter_count)
            if total and chapters:
                default_chapter_target_words = str(max(1, round(total / chapters)))
        planning = {
            "outline_mode": outline_mode,
            "serial_action": serial_action,
            "planning_target_words": planning_target_words,
            "planning_chapter_count": planning_chapter_count,
            "default_chapter_target_words": default_chapter_target_words,
            "section_count_approx": str(
                raw.get("section_count_approx")
                or raw.get("section_count")
                or raw.get("section_count_min")
                or raw.get("section_count_max")
                or ""
            ).strip(),
            "planning_note": str(raw.get("planning_note") or "").strip(),
        }
        chapters = parse_length_target(planning["planning_chapter_count"])
        sections_per_chapter = parse_length_target(planning["section_count_approx"])
        if chapters and sections_per_chapter:
            planning["estimated_total_sections"] = str(chapters * sections_per_chapter)
            if outline_mode == OUTLINE_MODE_SERIAL:
                planning["serial_content_budget"] = {
                    "planned_chapters": chapters,
                    "sections_per_chapter": sections_per_chapter,
                    "total_sections": chapters * sections_per_chapter,
                    "rule": "本次大纲内容量必须适配 total_sections；每个小节只承载一个可表演场景，不要输出超过可拆小节数的剧情拍点。",
                }
        legacy_section_min = str(raw.get("section_count_min") or "").strip()
        legacy_section_max = str(raw.get("section_count_max") or "").strip()
        if legacy_section_min:
            planning["section_count_min"] = legacy_section_min
        if legacy_section_max:
            planning["section_count_max"] = legacy_section_max
        legacy_section_words = str(raw.get("default_section_target_words") or "").strip()
        if legacy_section_words and not raw.get("default_chapter_target_words"):
            planning["default_section_target_words"] = legacy_section_words
        legacy_section_count = str(raw.get("planning_section_count") or raw.get("section_count") or "").strip()
        if legacy_section_count and not raw.get("planning_chapter_count"):
            planning["planning_section_count"] = legacy_section_count
        if raw.get("append_after_chapter_number") not in (None, ""):
            planning["append_after_chapter_number"] = int(raw.get("append_after_chapter_number") or 0)
        return planning

    def _outline_version_label(self, outline_planning: dict[str, Any]) -> str:
        if outline_planning.get("outline_mode") != OUTLINE_MODE_SERIAL:
            return "全书故事大纲"
        if outline_planning.get("serial_action") == SERIAL_ACTION_NEXT_PART:
            return "下一部分连载大纲"
        return "修改当前连载大纲"

    def outline_world_context(self, project_id: int) -> dict[str, list[dict[str, Any]]]:
        context: dict[str, list[dict[str, Any]]] = {}
        for kind in sorted(WORLD_ITEM_KINDS):
            entries: list[dict[str, Any]] = []
            for item in self.store.list_world_items(project_id, kind):
                details = self._loads(item.get("details_json"))
                entry: dict[str, Any] = {
                    "id": item.get("id"),
                    "kind": item.get("kind", kind),
                    "name": item.get("name", ""),
                    "summary": item.get("summary", ""),
                    "tags": item.get("tags", ""),
                    "status": item.get("status", ""),
                }
                if details:
                    entry["details"] = details
                entries.append(entry)
            if entries:
                context[kind] = entries
        return context

    def _outline_split_metadata(
        self,
        project: dict[str, Any],
        version: dict[str, Any],
        outline_metadata: dict[str, Any],
    ) -> dict[str, Any]:
        if isinstance(outline_metadata.get("chapters"), list):
            return self._limit_serial_split_to_capacity(outline_metadata)
        result = self._call("outline_splitter", self._outline_split_payload(project, version, outline_metadata))
        result = self._with_split_planning(result, outline_metadata)
        self._save_outline_split_version(int(project["id"]), result)
        return result

    def _with_split_planning(self, split_metadata: dict[str, Any], outline_metadata: dict[str, Any]) -> dict[str, Any]:
        if split_metadata.get("outline_planning"):
            return self._limit_serial_split_to_capacity(split_metadata)
        planning = outline_metadata.get("outline_planning")
        if isinstance(planning, dict):
            return self._limit_serial_split_to_capacity({**split_metadata, "outline_planning": planning})
        return self._limit_serial_split_to_capacity(split_metadata)

    def _limit_serial_split_to_capacity(self, split_metadata: dict[str, Any]) -> dict[str, Any]:
        planning = self._outline_planning({}, split_metadata.get("outline_planning")) if isinstance(split_metadata.get("outline_planning"), dict) else {}
        if planning.get("outline_mode") != OUTLINE_MODE_SERIAL:
            return split_metadata
        chapter_limit = parse_length_target(planning.get("planning_chapter_count"))
        section_limit = parse_length_target(planning.get("section_count_approx"))
        total_limit = parse_length_target(planning.get("estimated_total_sections"))
        if not chapter_limit and not section_limit and not total_limit:
            return split_metadata

        remaining_sections = total_limit
        trimmed_chapters: list[dict[str, Any]] = []
        for chapter in split_metadata.get("chapters", []):
            if not isinstance(chapter, dict):
                continue
            if chapter_limit and len(trimmed_chapters) >= chapter_limit:
                break
            chapter_copy = dict(chapter)
            sections = [section for section in chapter_copy.get("sections", []) if isinstance(section, dict)]
            per_chapter_limit = section_limit or len(sections)
            if remaining_sections is not None:
                per_chapter_limit = min(per_chapter_limit, max(remaining_sections, 0))
            chapter_copy["sections"] = sections[:per_chapter_limit]
            if remaining_sections is not None:
                remaining_sections -= len(chapter_copy["sections"])
            trimmed_chapters.append(chapter_copy)
            if remaining_sections is not None and remaining_sections <= 0:
                break

        if len(trimmed_chapters) == len(split_metadata.get("chapters", [])):
            unchanged = True
            for original, trimmed in zip(split_metadata.get("chapters", []), trimmed_chapters):
                if not isinstance(original, dict) or len(original.get("sections", [])) != len(trimmed.get("sections", [])):
                    unchanged = False
                    break
            if unchanged:
                return {**split_metadata, "outline_planning": planning}
        return {**split_metadata, "chapters": trimmed_chapters, "outline_planning": planning}

    def _outline_split_payload(
        self,
        project: dict[str, Any],
        version: dict[str, Any],
        outline_metadata: dict[str, Any],
    ) -> dict[str, Any]:
        payload = {
            "project": project,
            "outline_version": {
                "id": version.get("id"),
                "label": version.get("label", ""),
                "content": version.get("content", ""),
                "metadata": outline_metadata,
            },
            "expanded_outline": version.get("content", ""),
            "project_length_target": (
                outline_metadata.get("outline_planning", {}).get("planning_target_words")
                if isinstance(outline_metadata.get("outline_planning"), dict)
                else project.get("length_target", "")
            ),
            "outline_planning": outline_metadata.get("outline_planning", {}),
        }
        world_context = self.outline_world_context(int(project["id"]))
        if world_context:
            payload["outline_world_context"] = world_context
        return payload

    def _save_outline_split_version(self, project_id: int, split_metadata: dict[str, Any]) -> int:
        return self.store.save_version(
            {
                "project_id": project_id,
                "kind": "outline_split",
                "label": "章节拆分方案",
                "content": json.dumps(split_metadata, ensure_ascii=False, indent=2),
                "metadata": split_metadata,
            }
        )

    def _outline_world_item_candidates(
        self,
        metadata: dict[str, Any],
        existing_keys: set[tuple[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        source = "来自总体框架/章节拆分"
        candidates.extend(self._explicit_world_item_candidates(metadata.get("world_items"), source))
        top_level_fields = {
            "character": ("characters", "character_cards", "roles"),
            "location": ("locations", "places"),
            "organization": ("organizations", "factions", "forces"),
            "rule": ("rules", "world_rules"),
            "timeline_event": ("timeline", "timeline_events"),
            "foreshadowing": ("foreshadowing", "foreshadowings"),
            "forbidden": ("forbidden", "forbidden_items", "taboos"),
        }
        for kind, keys in top_level_fields.items():
            for key in keys:
                candidates.extend(self._world_items_from_value(kind, metadata.get(key), source))

        for chapter in metadata.get("chapters", []):
            if not isinstance(chapter, dict):
                continue
            candidates.extend(self._world_items_from_value("character", chapter.get("characters"), source))
            candidates.extend(self._world_items_from_value("location", chapter.get("location"), source))
            candidates.extend(self._world_items_from_value("forbidden", chapter.get("forbidden"), source))
            for section in chapter.get("sections", []):
                if not isinstance(section, dict):
                    continue
                candidates.extend(self._world_items_from_value("character", section.get("characters"), source))
                candidates.extend(self._world_items_from_value("location", section.get("location"), source))
                candidates.extend(self._world_items_from_value("forbidden", section.get("forbidden"), source))

        existing_keys = existing_keys or set()
        deduped: dict[tuple[str, str], dict[str, Any]] = {}
        for item in candidates:
            name = item.get("name", "").strip()
            if not name:
                continue
            key = (item.get("kind", ""), self._normalized_world_candidate_name(name))
            if key in existing_keys and not self._has_relation_graph_details(item):
                continue
            deduped.setdefault(key, item)
        return list(deduped.values())

    def _existing_world_item_keys(self, project_id: int) -> set[tuple[str, str]]:
        keys: set[tuple[str, str]] = set()
        for item in self.store.list_world_items(project_id):
            kind = str(item.get("kind", "") or "")
            name = self._normalized_world_candidate_name(item.get("name", ""))
            if kind and name:
                keys.add((kind, name))
        return keys

    @staticmethod
    def _normalized_world_candidate_name(name: Any) -> str:
        text = str(name or "").strip().casefold()
        text = re.sub(r"（[^）]*）|\([^)]*\)|\[[^\]]*\]|【[^】]*】", "", text)
        text = re.sub(r"\s+", "", text)
        text = re.sub(r"^[：:【\[]?(主角|角色|人物|地点|场景|组织|势力|规则|设定|伏笔|时间线|事件|禁止事项)[：:】\]]?", "", text)
        text = re.sub(r"[，,。.!！?？;；:：、·\-—_《》\"“”'‘’]", "", text)
        return text

    def _latest_outline_snapshot(self, project_id: int) -> dict[str, Any]:
        versions = self.store.list_versions(project_id, kind="global_outline")
        if not versions:
            return {}
        latest = versions[0]
        metadata = self._loads(latest.get("metadata_json")) or {}
        return {
            "id": latest.get("id"),
            "label": latest.get("label", ""),
            "content": latest.get("content", ""),
            "metadata": metadata,
        }

    def _explicit_world_item_candidates(self, raw_items: Any, source: str) -> list[dict[str, Any]]:
        if not isinstance(raw_items, list):
            return []
        valid_kinds = {
            "character",
            "location",
            "organization",
            "rule",
            "timeline_event",
            "foreshadowing",
            "forbidden",
        }
        items: list[dict[str, Any]] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            kind = str(raw.get("kind", "")).strip()
            name = str(raw.get("name", "")).strip()
            if kind not in valid_kinds or not name:
                continue
            details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
            module_patches = raw.get("module_patches") if isinstance(raw.get("module_patches"), dict) else {}
            details = merge_module_patches(details, module_patches) if module_patches else details
            if kind == "timeline_event":
                details = self._timeline_event_details(raw, details)
            details = self._normalized_world_item_details(kind, details)
            items.append(
                {
                    "kind": kind,
                    "name": name,
                    "summary": raw.get("summary", source),
                    "details": {"source": "outline_split", **details},
                    "tags": self._merge_csv(raw.get("tags", ""), "总体框架,自动候选"),
                    "status": raw.get("status") or "candidate",
                }
            )
        return items

    def _chapter_memory_world_items(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        valid_kinds = {
            "character",
            "location",
            "organization",
            "rule",
            "timeline_event",
            "foreshadowing",
            "forbidden",
        }
        items: list[dict[str, Any]] = []
        raw_items = result.get("world_items", [])
        if not isinstance(raw_items, list):
            return items
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            kind = str(raw.get("kind", "")).strip()
            name = str(raw.get("name", "")).strip()
            if kind not in valid_kinds or not name:
                continue
            details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
            details = self._normalized_world_item_details(kind, details)
            items.append(
                {
                    "kind": kind,
                    "name": name,
                    "summary": raw.get("summary", "来自章末记忆反写"),
                    "details": {
                        **details,
                        "source": "chapter_memory",
                        "chapter_memory": [
                            {
                                "summary": raw.get("summary", ""),
                                "impact": details.get("impact", ""),
                                "memory_delta": details.get("memory_delta", ""),
                                "relationship_delta": details.get("relationship_delta", ""),
                                "forbidden_check": details.get("forbidden_check", ""),
                                **details,
                            }
                        ],
                    },
                    "tags": self._merge_csv(raw.get("tags", ""), "章末记忆,自动候选"),
                    "status": raw.get("status") or "candidate",
                }
            )
        return items

    def _with_project_writing_constraints(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("project_writing_constraints"):
            return payload
        constraints = build_project_writing_constraints(payload.get("project"))
        if not constraints:
            return payload
        return {**payload, "project_writing_constraints": constraints}

    def _with_retrieval_trace(self, context: dict[str, Any]) -> dict[str, Any]:
        return {**context, "retrieval_trace": self._retrieval_trace(context)}

    def _request_summary(self, payload: dict[str, Any]) -> str:
        summary = {
            "retrieval_trace": self._payload_retrieval_trace(payload),
            "project_constraints": payload.get("project_writing_constraints", {}),
            "payload": payload,
        }
        return json.dumps(summary, ensure_ascii=False, default=str)[:500]

    def _metadata_with_trace(self, metadata: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        if isinstance(context.get("retrieval_trace"), list):
            raw_trace = context["retrieval_trace"]
        else:
            raw_trace = self._retrieval_trace(context)
        trace = [
            item
            for item in raw_trace
            if item.get("id") is not None and item.get("source") in {"long_term", "forbidden"}
        ]
        return {
            **metadata,
            "retrieved_world_item_ids": [item["id"] for item in trace],
            "retrieved_world_items": trace,
        }

    def _payload_retrieval_trace(self, value: Any) -> list[dict[str, Any]]:
        traces: list[dict[str, Any]] = []
        if isinstance(value, dict):
            trace = value.get("retrieval_trace")
            if isinstance(trace, list):
                traces.extend(trace)
            for child in value.values():
                traces.extend(self._payload_retrieval_trace(child))
        elif isinstance(value, list):
            for child in value:
                traces.extend(self._payload_retrieval_trace(child))
        return traces

    def _retrieval_trace(self, context: dict[str, Any]) -> list[dict[str, Any]]:
        trace: list[dict[str, Any]] = []
        for source, rows in (
            ("long_term", context.get("long_term", [])),
            ("forbidden", context.get("forbidden", [])),
            ("recent_plot", context.get("recent_plot", [])),
        ):
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                trace.append(
                    {
                        "source": source,
                        "id": row.get("id"),
                        "kind": row.get("kind"),
                        "name": row.get("name") or row.get("label") or row.get("title"),
                        "version_kind": row.get("kind") if source == "recent_plot" else None,
                    }
                )
        for note in context.get("retrieval_notes", []):
            trace.append({"source": "retrieval_note", "note": note})
        return trace

    def _chapter_retrieved_world_items(self, project_id: int, chapter_id: int) -> list[dict[str, Any]]:
        rows = self.store.list_versions(project_id, chapter_id=chapter_id)
        items: dict[int, dict[str, Any]] = {}
        for row in rows:
            metadata = self._loads(row.get("metadata_json"))
            for item in metadata.get("retrieved_world_items", []):
                if not isinstance(item, dict) or item.get("id") is None:
                    continue
                try:
                    item_id = int(item["id"])
                except (TypeError, ValueError):
                    continue
                world_item = self.store.get_world_item(project_id, item_id)
                if world_item:
                    items[item_id] = world_item
        return list(items.values())

    def _apply_section_word_budget(
        self,
        chapters: Any,
        total_words: int | None,
        default_section_words: int | None = None,
    ) -> None:
        sections: list[dict[str, Any]] = []
        if isinstance(chapters, list):
            for chapter in chapters:
                if not isinstance(chapter, dict):
                    continue
                for section in chapter.get("sections", []):
                    if isinstance(section, dict):
                        sections.append(section)
        if not sections:
            return

        if total_words is None:
            for section in sections:
                target_words = (
                    parse_length_target(section.get("target_words"))
                    or default_section_words
                    or DEFAULT_SECTION_TARGET_WORDS
                )
                section["target_words"] = max(1, int(target_words))
            return

        weights = [
            float(parse_length_target(section.get("target_words")) or default_section_words or 1)
            for section in sections
        ]
        budgets = self._normalized_word_budgets(total_words, weights)
        for section, budget in zip(sections, budgets):
            section["target_words"] = budget

    @staticmethod
    def _normalized_word_budgets(total_words: int, weights: list[float]) -> list[int]:
        if not weights:
            return []
        count = len(weights)
        floor = min(MIN_SECTION_TARGET_WORDS, max(1, total_words // count))
        reserved = floor * count
        if reserved >= total_words:
            budgets = [floor] * count
            for index in range(reserved - total_words):
                budgets[-1 - index % count] -= 1
            return [max(1, budget) for budget in budgets]

        remaining = total_words - reserved
        weight_sum = sum(weight for weight in weights if weight > 0) or float(count)
        raw_shares = [(max(weight, 0.0) / weight_sum) * remaining for weight in weights]
        extra = [int(share) for share in raw_shares]
        budgets = [floor + value for value in extra]
        remainder = total_words - sum(budgets)
        order = sorted(
            range(count),
            key=lambda index: raw_shares[index] - extra[index],
            reverse=True,
        )
        for index in order[:remainder]:
            budgets[index] += 1
        return budgets

    def _world_items_from_value(self, kind: str, value: Any, source: str) -> list[dict[str, Any]]:
        if value is None or value == "":
            return []
        if isinstance(value, (str, int, float)):
            return [self._world_item(kind, str(value), source)]
        if isinstance(value, dict):
            name = self._first_text(value, ("name", "title", "event", "rule", "content", "text", "item"))
            summary = self._first_text(value, ("summary", "description", "details", "goal", "outline"))
            if kind == "timeline_event":
                value = self._timeline_event_details(value, value)
            return [self._world_item(kind, name, summary or source, value)]
        if isinstance(value, list):
            items: list[dict[str, Any]] = []
            for entry in value:
                items.extend(self._world_items_from_value(kind, entry, source))
            return items
        return []

    def _world_item(self, kind: str, name: str, summary: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "kind": kind,
            "name": name.strip(),
            "summary": summary,
            "details": {"source": "outline_split", **self._normalized_world_item_details(kind, details or {})},
            "tags": "总体框架,章节拆分,自动候选",
            "status": "candidate",
        }

    @staticmethod
    def _timeline_event_details(raw: dict[str, Any], details: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(details)
        for source_key, target_key in (
            ("time_text", "time_text"),
            ("time", "time_text"),
            ("story_time", "time_text"),
            ("sequence", "sequence"),
            ("order", "sequence"),
            ("phase", "phase"),
            ("status", "status"),
        ):
            value = raw.get(source_key)
            if value not in (None, "") and normalized.get(target_key) in (None, ""):
                normalized[target_key] = value
        return normalized

    def _normalized_world_item_details(self, kind: str, details: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(details)
        nested_details = normalized.get("details")
        if isinstance(nested_details, dict):
            normalized.update({key: value for key, value in nested_details.items() if key not in normalized})
        note = normalized.get("note")
        if isinstance(note, dict):
            for key in self._relation_graph_detail_fields(kind):
                value = note.get(key)
                if self._has_value(value) and not self._has_value(normalized.get(key)):
                    normalized[key] = value
        if kind == "timeline_event":
            normalized = self._timeline_event_details(normalized, normalized)
        if kind == "character":
            normalized = normalize_character_card_details(normalized)
        return normalized

    @staticmethod
    def _relation_graph_detail_fields(kind: str) -> tuple[str, ...]:
        fields = {
            "character": (
                "relationships",
                "organization",
                "organizations",
                "faction",
                "affiliation",
                "affiliations",
            ),
            "organization": ("members", "member_names", "leader", "leaders"),
            "timeline_event": (
                "graph_links",
                "causes",
                "caused_by",
                "participants",
                "characters",
                "location",
                "locations",
                "related_organizations",
                "organizations",
                "related_foreshadowing",
                "related_rules",
                "forbidden",
            ),
        }
        return fields.get(kind, ())

    @staticmethod
    def _has_value(value: Any) -> bool:
        if value in (None, ""):
            return False
        if isinstance(value, (list, tuple, set, dict)):
            return bool(value)
        return True

    def _has_relation_graph_details(self, item: dict[str, Any]) -> bool:
        kind = str(item.get("kind") or "")
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        normalized = self._normalized_world_item_details(kind, details)
        return any(self._has_value(normalized.get(key)) for key in self._relation_graph_detail_fields(kind))

    @staticmethod
    def _merged_details(existing_json: str | None, incoming: Any) -> dict[str, Any]:
        try:
            existing = json.loads(existing_json or "{}")
        except json.JSONDecodeError:
            existing = {}
        if not isinstance(existing, dict):
            existing = {}
        if isinstance(incoming, dict):
            existing.update({key: value for key, value in incoming.items() if value not in ("", None)})
        existing["source"] = "ai_enriched"
        return existing

    @staticmethod
    def _merge_csv(*values: Any) -> str:
        merged: list[str] = []
        seen: set[str] = set()
        for value in values:
            for part in str(value or "").split(","):
                clean = part.strip()
                key = clean.casefold()
                if clean and key not in seen:
                    merged.append(clean)
                    seen.add(key)
        return ",".join(merged)

    @staticmethod
    def _text_list(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            parts = re.split(r"[,，、\n]+", value)
            return [part.strip() for part in parts if part.strip()]
        if isinstance(value, dict):
            return [
                str(value.get(key, "")).strip()
                for key in ("id", "label", "name")
                if str(value.get(key, "")).strip()
            ][:1]
        if isinstance(value, (list, tuple, set)):
            result: list[str] = []
            for item in value:
                result.extend(NovelPipeline._text_list(item))
            return result
        text = str(value).strip()
        return [text] if text else []

    @staticmethod
    def _truncate_text(value: Any, limit: int) -> str:
        text = str(value or "").strip()
        if len(text) <= limit:
            return text
        return text[:limit].rstrip() + "\n[已截断：资料库自动创建只使用项目摘要上下文]"

    @staticmethod
    def _joined(value: Any, separator: str = "、") -> str:
        items: list[str] = []
        seen: set[str] = set()
        for item in NovelPipeline._text_list(value):
            key = item.casefold()
            if key not in seen:
                items.append(item)
                seen.add(key)
        return separator.join(items)

    @staticmethod
    def _clean_candidate_text(value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        if text.startswith("<") and text.endswith(">"):
            text = text[1:-1].strip()
        if text.casefold() in {"xxx", "xx", "placeholder", "todo", "待填", "待定", "占位"}:
            return ""
        return text

    @staticmethod
    def _tag_labels(tag_ids: Any) -> list[str]:
        ids = NovelPipeline._text_list(tag_ids)
        if not ids:
            return []
        by_id = {
            str(tag.get("id", "")): str(tag.get("label", ""))
            for tags in list_style_tag_catalog().values()
            for tag in tags
        }
        return [by_id.get(tag_id, tag_id) for tag_id in ids]

    @staticmethod
    def _candidate_world_summary(candidate: dict[str, Any]) -> str:
        explicit = NovelPipeline._clean_candidate_text(candidate.get("world_summary"))
        if explicit:
            return explicit
        parts = [
            NovelPipeline._clean_candidate_text(candidate.get("world_form")),
            NovelPipeline._clean_candidate_text(candidate.get("world_history")),
            NovelPipeline._clean_candidate_text(candidate.get("world_direction")),
        ]
        return "\n".join(part for part in parts if part)

    @staticmethod
    def _candidate_novel_blurb(candidate: dict[str, Any]) -> str:
        explicit = NovelPipeline._clean_candidate_text(candidate.get("novel_blurb"))
        if explicit:
            return explicit
        parts = [
            NovelPipeline._clean_candidate_text(candidate.get("one_line_hook")),
            NovelPipeline._clean_candidate_text(candidate.get("story_start")),
            NovelPipeline._clean_candidate_text(candidate.get("main_character_direction")),
            NovelPipeline._clean_candidate_text(candidate.get("relationship_direction")),
        ]
        return "\n".join(part for part in parts if part)

    @staticmethod
    def _prefixed_lines(title: str, items: list[str]) -> str:
        if not items:
            return ""
        return f"{title}：\n" + "\n".join(f"- {item}" for item in items)

    @staticmethod
    def _dialogue_quote_style(profile: dict[str, Any], selected_tags: dict[str, Any]) -> str:
        explicit = str(profile.get("dialogue_quote_style") or "").strip()
        if explicit:
            return explicit
        style_tags = set(NovelPipeline._text_list(selected_tags.get("style")))
        if "corner_quotes" in style_tags:
            return "corner_quotes"
        if "cn_quotes" in style_tags:
            return "cn_quotes"
        return "cn_quotes"

    @staticmethod
    def _normalized_selected_tags(selected_tags: dict[str, Any]) -> dict[str, Any]:
        return {
            "genre": selected_tags.get("genre", selected_tags.get("selected_genre_tags", [])),
            "setting": selected_tags.get("setting", selected_tags.get("selected_setting_tags", [])),
            "character": selected_tags.get("character", selected_tags.get("selected_character_tags", [])),
            "structure": selected_tags.get("structure", selected_tags.get("selected_structure_tags", [])),
            "style": selected_tags.get("style", selected_tags.get("selected_style_tags", [])),
            "forbidden": selected_tags.get("forbidden", selected_tags.get("selected_forbidden_tags", [])),
        }

    @staticmethod
    def _first_text(data: dict[str, Any], keys: tuple[str, ...]) -> str:
        for key in keys:
            value = data.get(key)
            if isinstance(value, (str, int, float)) and str(value).strip():
                return str(value).strip()
        return ""

    @staticmethod
    def _numbered_label(template: str, data: dict[str, Any]) -> str:
        number = data.get("number")
        title = data.get("title", "")
        if number:
            label = template.format(number=number)
            return f"{label}{title}" if title else label
        return str(title or "").strip()

    @staticmethod
    def _loads(raw: str | None) -> dict[str, Any]:
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _require(value: Any, name: str) -> Any:
        if value is None:
            raise ValueError(f"missing {name}")
        return value
