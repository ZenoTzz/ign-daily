"""Layer 2 zero-token deterministic Chinese style post-processor.

Handles mechanical formatting and lexical house rules in Python so first-pass
translation prompts stay short, faithful, and prefix-cache friendly.
"""
from __future__ import annotations

import re
from typing import Any

# Split text so URLs are never mutated by case/word replacements
_URL_SPLIT_RE = re.compile(r"(https?://[^\s\)\]>\"'，。；：！？]+)")
_XBOX_RE = re.compile(r"(?<![A-Za-z0-9_/@.-])xbox(?![A-Za-z0-9_.-])", re.IGNORECASE)
_DOUBLE_BOOK_OPEN_RE = re.compile(r"《{2,}")
_DOUBLE_BOOK_CLOSE_RE = re.compile(r"》{2,}")
_ROMAN_GAME_II_RE = re.compile(r"《([^《》]{2,40}?)II》")


def apply_deterministic_style(text: str, *, is_title: bool = False) -> str:
    """Apply zero-token deterministic house rules without altering facts or URLs."""
    if not text or not isinstance(text, str):
        return text

    parts = _URL_SPLIT_RE.split(text)
    out: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:  # URL token: preserve verbatim
            out.append(part)
            continue
        s = part
        # 1. House lexical norm: 报导 -> 报道
        s = s.replace("报导", "报道")
        # 2. House brand casing: Xbox -> XBOX
        s = _XBOX_RE.sub("XBOX", s)
        # 3. Clean accidental doubled book-title brackets from dict values
        s = _DOUBLE_BOOK_OPEN_RE.sub("《", s)
        s = _DOUBLE_BOOK_CLOSE_RE.sub("》", s)
        # 4. Canonical Switch 2 & Mortal Kombat 2 normalization
        s = s.replace("《真人快打II》", "《真人快打2》")
        out.append(s)
    result = "".join(out)
    if is_title:
        result = result.strip()
    return result


def postprocess_translation_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Apply Layer 2 deterministic style fixes across title, summary, and paragraphs."""
    if not isinstance(data, dict):
        return data
    if isinstance(data.get("cn_title"), str):
        data["cn_title"] = apply_deterministic_style(data["cn_title"], is_title=True)
    for key in ("subtitle", "summary", "opus_summary"):
        if isinstance(data.get(key), str):
            data[key] = apply_deterministic_style(data[key])
    for para in data.get("paragraphs") or []:
        if isinstance(para, dict) and isinstance(para.get("cn"), str):
            para["cn"] = apply_deterministic_style(para["cn"])
    return data
