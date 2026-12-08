#!/usr/bin/env python3
"""Normalize hard-rule Chinese punctuation in translated fields."""
from __future__ import annotations

import re
from typing import Any


# Accept legacy corner quotes when checking saved articles. New output is
# normalized separately, without touching the English source anchors.
DISALLOWED_DOUBLE_QUOTES = ('"', "\uff02")
CHINESE_QUOTE_RULE = (
    "中文引号仅用于直接引语、确需保留的原文措辞，或不加就会误读的情况。"
    "必要时用“”，引号内再引用用‘’。普通强调、术语和间接转述不加引号；"
    "不机械照搬英文引号，不为减少引号把直接引语改成转述，也不改变归属、含义或语气。"
)


def normalize_chinese_quotes(text: str) -> str:
    """Normalize quote glyphs, not wording or editorial use of quotes."""
    value = str(text or "").replace("「", "“").replace("」", "”")
    value = re.sub(r'["＂]([^"＂\n]+)["＂]', r"“\1”", value)
    value = re.sub(r"“[^”]*”", lambda m: m[0].replace("『", "‘").replace("』", "’"), value)
    return value.replace("『", "“").replace("』", "”")


def normalize_translation_quotes(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize Chinese-facing fields in a translation object in place."""
    for key in ("cn_title", "subtitle", "summary", "opus_summary"):
        if isinstance(data.get(key), str):
            data[key] = normalize_chinese_quotes(data[key])
    for paragraph in data.get("paragraphs", []):
        if isinstance(paragraph, dict) and isinstance(paragraph.get("cn"), str):
            paragraph["cn"] = normalize_chinese_quotes(paragraph["cn"])
    return data


def disallowed_double_quotes(text: str) -> list[str]:
    return [char for char in DISALLOWED_DOUBLE_QUOTES if char in str(text or "")]
