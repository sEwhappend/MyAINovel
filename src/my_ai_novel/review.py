from __future__ import annotations

from typing import Any


CORE_ISSUE_TYPES = {
    "consistency",
    "pov",
    "style",
    "voice",
    "pacing",
}
VALID_ISSUE_TYPES = {
    *CORE_ISSUE_TYPES,
    "ooc",
    "world_conflict",
    "timeline_error",
    "foreshadowing",
    "goal_missing",
    "chatty_noise",
    "repetition",
    "early_reveal",
}
VALID_SEVERITIES = {"low", "medium", "high"}
DEFAULT_ISSUE_TYPE = "consistency"
ISSUE_TYPE_ALIASES = {
    "point_of_view": "pov",
    "viewpoint": "pov",
    "perspective": "pov",
    "character_voice": "voice",
    "dialogue_voice": "voice",
    "ai_style": "style",
    "tone": "style",
    "continuity": "consistency",
    "continuity_error": "consistency",
}

REWRITE_LAYERS = [
    "剧情事实/POV",
    "人物行为/对白",
    "删除解释复述",
    "句段节奏",
    "局部用词标点",
]


def validate_review_issues(data: dict[str, Any]) -> list[dict[str, str]]:
    issues = data.get("issues", [])
    if not isinstance(issues, list):
        raise ValueError("review issues must be a list")
    result = []
    for issue in issues:
        if not isinstance(issue, dict):
            raise ValueError("review issue must be an object")
        issue_type = str(issue.get("type", DEFAULT_ISSUE_TYPE)).strip().lower()
        issue_type = ISSUE_TYPE_ALIASES.get(issue_type, issue_type)
        severity = str(issue.get("severity", "medium")).strip().lower()
        if issue_type not in VALID_ISSUE_TYPES:
            issue_type = DEFAULT_ISSUE_TYPE
        if severity not in VALID_SEVERITIES:
            severity = "medium"
        evidence = str(issue.get("evidence", issue.get("description", "")))
        description = str(issue.get("description", evidence))
        result.append(
            {
                "type": issue_type,
                "severity": severity,
                "location": str(issue.get("location", "")),
                "evidence": evidence,
                "description": description,
                "suggestion": str(issue.get("suggestion", "")),
            }
        )
    return result


def build_rewrite_request(
    section: dict[str, Any],
    draft: str,
    issues: list[dict[str, Any]],
    mode: str,
    preserve: list[str],
    direction: str = "",
) -> dict[str, Any]:
    targeted_locations = [
        str(issue.get("location", "")).strip()
        for issue in issues
        if isinstance(issue, dict) and str(issue.get("location", "")).strip()
    ]
    local_editing_rules = [
        "按固定层级顺序处理：剧情事实/POV -> 人物行为/对白 -> 删除解释复述 -> 句段节奏 -> 局部用词标点",
        "默认只修改 issues 中 location 定位到的句子、段落或相邻必要衔接处",
        "没有 location 的问题只按 suggestion 做最小必要修改，不得虚构大范围重写目标",
        "未被定位且未受局部衔接影响的正文保持原样",
    ]
    if preserve:
        local_editing_rules.append("preserve 中的每一段文本必须逐字保留，不能改字、改标点、拆分、合并或调序")
    request = {
        "section": section,
        "draft": draft,
        "issues": issues,
        "rewrite_mode": mode,
        "preserve": preserve,
        "rewrite_layers": REWRITE_LAYERS,
        "targeted_locations": targeted_locations,
        "local_editing_rules": local_editing_rules,
        "rules": [
            "只处理审稿意见相关问题",
            "默认局部修改，不重写无问题段落",
            "按 rewrite_layers 的固定顺序逐层处理",
            "保留用户指定句子或段落；preserve 非空时必须逐字保护",
            "不要改变已确认设定",
            "输出 JSON object",
        ],
    }
    if str(direction or "").strip():
        request["rewrite_direction"] = str(direction or "").strip()
    return request
