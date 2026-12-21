#!/usr/bin/env python3
"""Faithfully translate requested articles once, for human editorial review.

No model-based audit, repair or paragraph regeneration follows the first
generation. Structural failures are kept as recoverable drafts and removed from
the retry queue; successful output is explicitly marked pending human review.

Usage:
  TRANSLATOR_API_KEY=... python3 scripts/translate_fulltext_api.py [YYYY-MM-DD|--all]
"""
from __future__ import annotations

import concurrent.futures
import copy
import json
import os
import re
import hashlib
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from runtime_write_lock import RuntimeConflict, write_lock, atomic_json, article_snapshot, article_transaction, subprocess_lock_kwargs
from common_paths import DATA_DIR, REPO_ROOT, configure_utf8_stdio, dict_path, env_paths
from api_provider import api_key_help, is_claude_model, resolve_api_key
from api_translation_audit import SUMMARY_HARD_MAX, SUMMARY_TARGET_MAX, check_translation, compact_char_len
from chinese_punctuation import normalize_translation_quotes
from check_source_alignment import expected_paragraphs
from currency_utils import normalize_translation_currency
from dict_matcher import restore_dictionary_spacing_in_data, term_in_text
from dict_matcher import matched_terms_for_article
from dict_matcher import normalize_pending_dict
from dict_candidates_store import append_dict_candidates
from douban_terms import pending_for_translation
from style_postprocess import postprocess_translation_payload
from job_progress import set_article_step
from normalize_currency_files import normalize_date as normalize_currency_date
from platform_names import normalize_platform_names_in_translation
from prompt_blocks import (
    chunk_user_payload,
    stable_json,
    with_translation_style,
    validate_style_check,
)
from translate_titles_deepseek import (
    apply_title_dictionary, call_deepseek_response, extract_article_text, extract_json,
    flatten_dict_terms, is_source_error_page,
)
from translation_memory import (
    apply_paragraph_locks,
    find_hits as find_memory_hits,
    prompt_payload as translation_memory_prompt,
    validate_locks as validate_memory_locks,
)
from translation_media import merge_images
from usage_logger import record_deepseek_usage_safe
from api_translation_prompt import PROMPT_VERSION, fulltext_user_payload, translation_system_prompt

sys.path.insert(0, str(REPO_ROOT / "server_api"))
from translation_quality import QUALITY_GATE_VERSION, validate_translation_quality  # noqa: E402


configure_utf8_stdio()
CST = timezone(timedelta(hours=8))
DEFAULT_MODEL = "deepseek-v4-pro"
DEFAULT_BASE_URL = "https://api.deepseek.com"
FAILED_ARTICLES = 0
_COUNTER_LOCK = threading.Lock()


def load_env_file() -> None:
    for path in env_paths():
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def default_date() -> str:
    now = datetime.now(CST)
    today_0800 = now.replace(hour=8, minute=0, second=0, microsecond=0)
    return now.strftime("%Y-%m-%d") if now < today_0800 else (now + timedelta(days=1)).strftime("%Y-%m-%d")


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8-sig") as f:
        return json.load(f)


def write_json(path: Path, data: Any) -> None:
    atomic_json(path, data)


def now_iso() -> str:
    return datetime.now(CST).isoformat()


def failure_path(date: str) -> Path:
    return DATA_DIR / date / "translation_failures.json"


def failure_fingerprint(article: dict[str, Any], model: str, issues: list[dict[str, str]] | None, text: str) -> str:
    payload = {
        "id": article.get("id"),
        "url": article.get("url"),
        "model": model,
        "issue_types": [x.get("type") for x in (issues or [])],
        "issue_details": [x.get("detail") for x in (issues or [])][:8],
        "source_sha1": hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest(),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def readable_subprocess_failure(exc: subprocess.CalledProcessError) -> str:
    output = "\n".join(
        part for part in [
            str(getattr(exc, "stdout", "") or ""),
            str(getattr(exc, "stderr", "") or ""),
        ] if part
    )
    match = re.search(r"Remaining issues:\s*(.+)", output)
    if match:
        return match.group(1).strip()
    output = output.strip()
    if output:
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        return lines[-1][:500] if lines else output[:500]
    return str(exc)


def load_failures(date: str) -> dict[str, Any]:
    path = failure_path(date)
    if not path.exists():
        return {"date": date, "items": {}}
    try:
        data = load_json(path)
    except Exception:
        return {"date": date, "items": {}}
    if not isinstance(data, dict):
        return {"date": date, "items": {}}
    data.setdefault("date", date)
    data.setdefault("items", {})
    return data


def save_manual_review_failure(**kwargs):
    global FAILED_ARTICLES
    with _COUNTER_LOCK:
        FAILED_ARTICLES += 1
    snapshot = kwargs.pop("expected_snapshot", None)
    with article_transaction(DATA_DIR, kwargs["date"], kwargs["article"], kwargs["index"], kwargs["req"], snapshot):
        return _save_manual_review_failure(**kwargs)


def _save_manual_review_failure(
    *,
    date: str,
    index: dict[str, Any],
    req_path: Path,
    req: dict[str, Any],
    article: dict[str, Any],
    model: str,
    text: str,
    issues: list[dict[str, str]] | None,
    details: str,
    draft: dict[str, Any] | None = None,
) -> dict[str, Any]:
    aid = int(article["id"])
    ts = now_iso()
    fp = failure_fingerprint(article, model, issues, text)
    trans_rel = f"translations/{aid:02d}.json" if draft else ""

    if draft:
        draft["quality_status"] = "needs_manual_review"
        draft["manual_release_required"] = True
        draft["audit_issues"] = issues or []
        draft["audit_failed_at"] = ts
        draft["audit_failure_reason"] = details
        write_json(DATA_DIR / date / trans_rel, draft)

    failures = load_failures(date)
    failures["updated_at"] = ts
    failures.setdefault("items", {})[str(aid)] = {
        "id": aid,
        "url": article.get("url"),
        "en_title": article.get("en_title"),
        "cn_title": (draft or article).get("cn_title") or article.get("cn_title") or article.get("en_title"),
        "model": model,
        "status": "needs_manual_review",
        "failed_at": ts,
        "reason": details,
        "audit_issues": issues or [],
        "fingerprint": fp,
        "translation_path": trans_rel,
        "retry_policy": "manual_only",
    }
    write_json(failure_path(date), failures)

    for item in index.get("articles", []):
        if int(item.get("id", -1)) != aid:
            continue
        item["translation_status"] = "needs_review"
        item["translation_error"] = details
        item["translation_failed_at"] = ts
        item["translator"] = "api"
        item["translator_provider"] = "openai-compatible"
        item["translator_model"] = model
        if trans_rel:
            item["translation_path"] = trans_rel
        if draft:
            if draft.get("cn_title"):
                item["cn_title"] = draft["cn_title"]
            if draft.get("opus_summary"):
                item["summary"] = draft["opus_summary"]
            elif draft.get("summary"):
                item["summary"] = draft["summary"]
            if draft.get("cover"):
                item["cover_image"] = draft["cover"]
        break
    write_json(DATA_DIR / date / "index.json", index)

    req = remove_completed_request(req, article)
    write_json(req_path, req)
    print(f"[REVIEW] fulltext #{aid} saved for manual review: {details}")
    return req


def clear_manual_review_failure(date: str, article_id: int) -> None:
    path = failure_path(date)
    if not path.exists():
        return
    failures = load_failures(date)
    items = failures.get("items", {})
    if str(article_id) not in items:
        return
    del items[str(article_id)]
    failures["updated_at"] = now_iso()
    write_json(path, failures)


def fetch_article_text(url: str, max_chars: int = 18000) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        html = resp.read().decode("utf-8", errors="replace")
    return extract_article_text(html, max_chars)


def cached_source_path(date: str, article: dict[str, Any]) -> Path:
    return DATA_DIR / date / "sources" / f"{int(article['id']):02d}.json"


def load_cached_source(date: str, article: dict[str, Any]) -> dict[str, Any]:
    path = cached_source_path(date, article)
    if not path.exists():
        return {}
    try:
        data = load_json(path)
    except Exception:
        return {}
    if isinstance(data, dict) and data.get("url") != article.get("url"):
        raise RuntimeConflict("Cached source URL differs from the selected article; refresh source first")
    return data if isinstance(data, dict) else {}


def ensure_cached_source(date: str, article: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        source = load_cached_source(date, article)
    except RuntimeConflict:
        source = {}
    if not authoritative_source_paragraphs(source):
        from article_cache import cache_date
        cache_date(date, missing_only=False, limit=1, target_ids={int(article["id"])})
        with write_lock():
            latest = load_json(DATA_DIR / date / "index.json")
            current = next((a for a in latest.get("articles", []) if a.get("id") == article["id"]), None)
            if not current or current.get("url") != article.get("url"):
                raise RuntimeConflict("Selected article changed while caching source")
            article = current
            source = load_cached_source(date, article)
    if not authoritative_source_paragraphs(source):
        raise RuntimeError("Source cache unavailable; translation was not submitted to the model")
    return article, source


def source_text(source: dict[str, Any]) -> str:
    body = str(source.get("body_en") or "").strip()
    if body:
        return body
    paragraphs = source.get("paragraphs_en")
    if isinstance(paragraphs, list):
        return "\n\n".join(str(p).strip() for p in paragraphs if str(p).strip())
    return ""


def authoritative_source_paragraphs(source: dict[str, Any]) -> list[str]:
    """Return the exact publishable source anchors used by the release gate."""
    if isinstance(source.get("paragraphs_en"), list):
        paragraphs = expected_paragraphs(source)
        if not is_source_error_page(str(source.get("body_en") or "")) and not is_source_error_page("\n".join(paragraphs)):
            return paragraphs
    return []


def split_paragraphs(text: str) -> list[str]:
    chunks = [p.strip() for p in re.split(r"\n{1,}", text) if p.strip()]
    bad = (
        "advertisement",
        "ign recommends",
        "continue reading",
        "sign up",
        "privacy policy",
        "terms of use",
        "contact us",
        "howlongtobeat",
        "mapgenie",
        "ign youtube",
    )
    def keep(p: str) -> bool:
        lower = p.lower()
        if any(b in lower for b in bad):
            return False
        if len(p) >= 40:
            return True
        return bool(re.match(r"^\d+[\.)]\s+\S", p))

    return [p for p in chunks if keep(p)][:35]


def matched_terms(text: str, limit: int | None = None, article: dict[str, Any] | None = None) -> dict[str, str]:
    return matched_terms_for_article(text, article=article, limit=limit, confirmed_only=True)


def read_optional(path: str, max_chars: int = 10000) -> str:
    p = REPO_ROOT / path
    if not p.exists():
        return ""
    return p.read_text(encoding="utf-8", errors="replace")[:max_chars]


def hard_checklist(paragraphs: list[str], terms: dict[str, str]) -> dict[str, Any]:
    source = "\n".join(paragraphs)
    currency_hits = re.findall(
        r"(?i)(?:US\$|\$|€|£)\s*\d[\d,]*(?:\.\d+)?\s*(?:million|billion|thousand|m|bn|k)?|"
        r"\d[\d,]*(?:\.\d+)?\s*(?:million|billion|thousand|m|bn|k)?\s*"
        r"(?:US\s*dollars?|U\.S\.\s*dollars?|dollars?|USD|euros?|EUR|pounds?|GBP|yen|JPY)",
        source,
    )
    return {
        "must_use_dictionary_terms": terms,
        "foreign_currency_mentions_in_source": currency_hits[:30],
        "currency_rule": "Every foreign-currency amount must be rendered as foreign amount plus CNY conversion, e.g. 2.5亿美元(约合人民币18亿元).",
        "opus_summary_length_rule": "opus_summary must be a concise Chinese summary of 70-80 non-space characters.",
        "paragraph_count": len(paragraphs),
        "do_not_translate_or_include_web_noise": [
            "navigation menus",
            "privacy policy",
            "terms of use",
            "contact us",
            "IGN YouTube/TikTok/X links",
            "HowLongToBeat/MapGenie/Eurogamer/VG247 footer links",
        ],
    }


def build_messages(article: dict[str, Any], paragraphs: list[str], terms: dict[str, str]) -> list[dict[str, str]]:
    user = fulltext_user_payload(article=article, paragraphs=paragraphs, terms=terms)
    memory = translation_memory_prompt(find_memory_hits(paragraphs))
    if memory:
        user["translation_memory"] = memory
    return [
        {"role": "system", "content": translation_system_prompt()},
        {"role": "user", "content": stable_json(user)},
    ]


def build_repair_messages(
    article: dict[str, Any],
    paragraphs_en: list[str],
    data: dict[str, Any],
    terms: dict[str, str],
    issues: list[dict[str, str]],
) -> list[dict[str, str]]:
    payload = with_translation_style({
        "task": {
            "name": "repair_translation",
            "instructions": [
                "保持原译文整体不变，只修复审计列出的问题。",
                "必须保留 paragraphs 数量和顺序。",
                "必须使用词库译名，所有外币金额必须补人民币换算。",
                "必须删除导航、页脚和广告噪音。",
                "只输出严格 JSON，不要 Markdown。",
            ],
        },
        "article": {
            "id": article.get("id"),
            "url": article.get("url"),
            "en_title": article.get("en_title"),
        },
        "hard_checklist": hard_checklist(paragraphs_en, terms),
        "audit_issues": issues,
        "current_translation_json": data,
        "required_json_schema": {
            "id": article.get("id"),
            "url": article.get("url"),
            "en_title": article.get("en_title"),
            "cn_title": "中文标题",
            "subtitle": "2-15字中文短副标题",
            "opus_summary": "70-80个中文字符左右的极简总结",
            "publish_time_cn": article.get("publish_time_cn") or article.get("pub_date") or "",
            "paragraphs": [{"en": "原文段落", "cn": "修复后的中文译文"}],
            "pending_dict": [],
            "translated_terms": {},
            "cover": "",
            "images": [],
        },
    })
    memory = translation_memory_prompt(find_memory_hits(paragraphs_en))
    if memory:
        payload["translation_memory"] = memory
    return [
        {"role": "system", "content": translation_system_prompt()},
        {"role": "user", "content": stable_json(payload)},
    ]


def build_summary_repair_messages(
    article: dict[str, Any],
    paragraphs_en: list[str],
    data: dict[str, Any],
) -> list[dict[str, str]]:
    payload = with_translation_style({
        "task": {
            "name": "repair_summary_only",
            "instructions": [
                "只改写 opus_summary，不得改动标题、正文或其他字段。",
                "摘要必须忠实概括文章核心事实。",
                "长度为70-80个非空白中文字符。",
                "只输出严格 JSON，不要 Markdown。",
            ],
        },
        "article": {
            "en_title": article.get("en_title"),
            "cn_title": data.get("cn_title") or article.get("cn_title"),
        },
        "current_opus_summary": data.get("opus_summary", ""),
        "source_paragraphs_en": paragraphs_en,
        "translated_paragraphs_cn": [
            str(item.get("cn") or "")
            for item in data.get("paragraphs", [])
            if isinstance(item, dict)
        ],
        "required_json_schema": {
            "opus_summary": "忠实、自然的70-80个非空白中文字符摘要",
        },
    })
    return [
        {"role": "system", "content": translation_system_prompt()},
        {"role": "user", "content": stable_json(payload)},
    ]


def extract_paragraph_items(result: dict[str, Any]) -> list[Any]:
    for key in ("paragraphs", "translated_paragraphs", "translations", "body_paragraphs"):
        value = result.get(key)
        if isinstance(value, list) and value:
            return value
    body = result.get("body") or result.get("content") or result.get("cn_body")
    if isinstance(body, str) and body.strip():
        return [p.strip() for p in re.split(r"\n{2,}", body) if p.strip()]
    return []


_ANCHOR_TRANS_TABLE = str.maketrans({
    "\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'",
    "\u2013": "-", "\u2014": "-", "\u00a0": " ",
})


def _normalize_anchor_for_cmp(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").translate(_ANCHOR_TRANS_TABLE)).strip()


def normalize_paragraphs(result: dict[str, Any], paragraphs_en: list[str]) -> list[dict[str, str]]:
    items = extract_paragraph_items(result)
    if len(items) != len(paragraphs_en):
        raise ValueError(f"paragraph count mismatch: {len(items)} != {len(paragraphs_en)}")

    # Support 1-based indexed output ({"index": 1, "cn": "..."}) without requiring English echo.
    if items and all(isinstance(x, dict) and isinstance(x.get("index"), int) for x in items):
        expected_indices = list(range(1, len(paragraphs_en) + 1))
        indexed_map: dict[int, dict[str, Any]] = {}
        for x in items:
            idx_val = int(x["index"])
            if idx_val < 1 or idx_val > len(paragraphs_en) or idx_val in indexed_map:
                raise ValueError(f"paragraph index invalid or duplicated: {idx_val}")
            indexed_map[idx_val] = x
        items = [indexed_map[i] for i in expected_indices]

    normalized = []
    for i, en in enumerate(paragraphs_en):
        item = items[i] if i < len(items) else None
        if isinstance(item, dict):
            if item.get("en") is not None and _normalize_anchor_for_cmp(item["en"]) != _normalize_anchor_for_cmp(en):
                raise ValueError(f"paragraph {i + 1} source anchor changed")
            cn = str(item.get("cn") or item.get("zh") or item.get("translation") or item.get("text") or "").strip()
        elif isinstance(item, str):
            cn = item.strip()
        else:
            cn = ""
        if not cn:
            raise ValueError(f"paragraph {i + 1} missing cn")
        # Always attach authoritative source English anchor from local cache.
        normalized.append({"en": en, "cn": cn})
    return normalized


def build_chunk_messages(article: dict[str, Any], chunk: list[tuple[int, str]], terms: dict[str, str]) -> list[dict[str, str]]:
    user = chunk_user_payload(article=article, chunk=chunk, terms=terms)
    hits = find_memory_hits(en for _, en in chunk)
    for hit in hits:
        local_index = int(hit["paragraph_index"]) - 1
        hit["paragraph_index"] = chunk[local_index][0]
    memory = translation_memory_prompt(hits)
    if memory:
        user["translation_memory"] = memory
    return [
        {"role": "system", "content": translation_system_prompt()},
        {"role": "user", "content": stable_json(user)},
    ]


def translate_paragraph_chunks(
    api_key: str,
    model: str,
    base_url: str,
    article: dict[str, Any],
    paragraphs_en: list[str],
    terms: dict[str, str],
    article_date: str | None = None,
) -> list[dict[str, str]]:
    translated: dict[int, str] = {}
    chunk_size = int(os.environ.get("TRANSLATOR_FULLTEXT_CHUNK_SIZE", "6"))
    indexed = list(enumerate(paragraphs_en, start=1))

    def translate_chunk(chunk: list[tuple[int, str]]) -> None:
        raw, usage = call_deepseek_response(
            api_key,
            model,
            base_url,
            build_chunk_messages(article, chunk, terms),
            max_tokens=int(os.environ.get("TRANSLATOR_FULLTEXT_CHUNK_MAX_TOKENS", "4000")),
        )
        record_deepseek_usage_safe(
            task="fulltext_chunk",
            model=model,
            usage=usage,
            article_id=article.get("id"),
            article_title=article.get("cn_title") or article.get("en_title"),
            article_url=article.get("url"),
            article_date=article_date,
            detail=f"paragraphs {chunk[0][0]}-{chunk[-1][0]}",
        )
        result = extract_json(raw)
        items = extract_paragraph_items(result)
        if len(items) < len(chunk):
            raise ValueError(f"chunk returned {len(items)} paragraphs, expected {len(chunk)}")
        for fallback, item in zip(chunk, items):
            fallback_idx = fallback[0]
            if isinstance(item, dict):
                idx = int(item.get("index") or fallback_idx)
                cn = str(item.get("cn") or item.get("zh") or item.get("translation") or item.get("text") or "").strip()
            else:
                idx = fallback_idx
                cn = str(item).strip()
            if not cn:
                raise ValueError(f"chunk paragraph {idx} missing cn")
            translated[idx] = cn

    for start in range(0, len(indexed), chunk_size):
        chunk = indexed[start:start + chunk_size]
        try:
            translate_chunk(chunk)
        except Exception as exc:
            if len(chunk) == 1:
                idx, en = chunk[0]
                translated[idx] = f"[MANUAL_TRANSLATION_REQUIRED] {en}"
                print(f"[REVIEW] fulltext #{article.get('id')} paragraph {idx} still failed after single retry: {exc}; keeping a review draft")
                return
            print(f"[RETRY] fulltext #{article.get('id')} chunk {chunk[0][0]}-{chunk[-1][0]} failed: {exc}; retrying one paragraph at a time")
            for single in chunk:
                try:
                    translate_chunk([single])
                except Exception as single_exc:
                    idx, en = single
                    translated[idx] = f"[MANUAL_TRANSLATION_REQUIRED] {en}"
                    print(f"[REVIEW] fulltext #{article.get('id')} paragraph {idx} failed after single retry: {single_exc}; keeping a review draft")
    return [{"en": en, "cn": translated[i]} for i, en in indexed]


def normalize_translation(article: dict[str, Any], result: dict[str, Any], paragraphs_en: list[str]) -> dict[str, Any]:
    normalized = normalize_paragraphs(result, paragraphs_en)
    return postprocess_translation_payload(normalize_translation_quotes(restore_dictionary_spacing_in_data({
        "id": article["id"],
        "url": article["url"],
        "en_title": article["en_title"],
        "cn_title": str(result.get("cn_title") or "").strip(),
        "subtitle": "",
        # Homepage summary remains separate from the faithful article body.
        "opus_summary": str(article.get("summary") or "").strip(),
        "publish_time_cn": article.get("publish_time_cn") or article.get("pub_date") or "",
        "paragraphs": normalized,
        "pending_dict": normalize_pending_dict(result.get("pending_dict")),
        "translated_terms": result.get("translated_terms") if isinstance(result.get("translated_terms"), dict) else {},
        "cover": str(article.get("cover_image") or "").strip(),
        "images": [],
        "translation_mode": "faithful",
    })))


def enforce_translation_memory(data: dict[str, Any], paragraphs_en: list[str]) -> list[str]:
    """Apply safe full-paragraph locks and validate all exact approved hits."""
    hits = find_memory_hits(paragraphs_en)
    apply_paragraph_locks(data, hits)
    if hits:
        data["translation_memory"] = {
            "schema_version": 1,
            "locked": [
                {
                    "paragraph_index": hit["paragraph_index"],
                    "kind": hit["kind"],
                    "key": hit["key"],
                }
                for hit in hits
            ],
        }
    return validate_memory_locks(data, hits)


def trim_summary_to_limit(summary: str, target_max: int = SUMMARY_TARGET_MAX) -> str:
    """Shorten an overlong summary without spending another API call."""
    text = re.sub(r"\s+", " ", str(summary or "")).strip()
    if compact_char_len(text) <= SUMMARY_HARD_MAX:
        return text

    clauses = re.findall(r".+?(?:[\u3002\uff01\uff1f\uff1b\uff0c]|$)", text)
    kept: list[str] = []
    for clause in clauses:
        candidate = "".join(kept) + clause
        if compact_char_len(candidate) > target_max:
            break
        kept.append(clause)

    shortened = "".join(kept).rstrip("\uff0c\u3001\uff1b\uff1a:,. ")
    if compact_char_len(shortened) < 60:
        # A single long clause is unusual; retain a readable prefix and avoid
        # ending in the middle of an ASCII word or number.
        shortened = text[: target_max - 1].rstrip()
        shortened = re.sub(r"[A-Za-z0-9]+$", "", shortened).rstrip("\uff0c\u3001\uff1b\uff1a:,. ")
    if shortened and shortened[-1] not in "。！？":
        shortened += "。"
    return shortened


def enforce_literal_dictionary_terms(
    data: dict[str, Any],
    paragraphs_en: list[str],
    required_terms: dict[str, str],
) -> dict[str, Any]:
    """Replace an English term when the matching translated field kept it verbatim."""
    repaired = dict(data)
    repaired["paragraphs"] = [
        dict(item) if isinstance(item, dict) else item
        for item in data.get("paragraphs", [])
    ]
    fields = ("cn_title", "subtitle", "opus_summary")
    for en, cn in required_terms.items():
        visible_text = "\n".join(
            [str(repaired.get(key) or "") for key in fields]
            + [
                str(item.get("cn") or "")
                for item in repaired["paragraphs"]
                if isinstance(item, dict)
            ]
        )
        if not en or not cn or en == cn:
            continue
        pattern = re.compile(r"(?<![A-Za-z0-9])" + re.escape(en) + r"(?![A-Za-z0-9])", re.I)
        for key in fields:
            value = repaired.get(key)
            if isinstance(value, str) and pattern.search(value):
                repaired[key] = pattern.sub(cn, value)
        for source, item in zip(paragraphs_en, repaired["paragraphs"]):
            if not isinstance(item, dict) or not term_in_text(en, source):
                continue
            value = item.get("cn")
            if isinstance(value, str) and pattern.search(value):
                item["cn"] = pattern.sub(cn, value)
    return restore_dictionary_spacing_in_data(repaired)


def repair_translation_once(
    api_key: str,
    model: str,
    base_url: str,
    article: dict[str, Any],
    paragraphs_en: list[str],
    terms: dict[str, str],
    data: dict[str, Any],
    issues: list[dict[str, str]],
    article_date: str,
) -> dict[str, Any]:
    raw, usage = call_deepseek_response(
        api_key,
        model,
        base_url,
        build_repair_messages(article, paragraphs_en, data, terms, issues),
        max_tokens=int(os.environ.get("TRANSLATOR_FULLTEXT_REPAIR_MAX_TOKENS", "12000")),
    )
    record_deepseek_usage_safe(
        task="fulltext_repair",
        model=model,
        usage=usage,
        article_id=article.get("id"),
        article_title=article.get("cn_title") or article.get("en_title"),
        article_url=article.get("url"),
        article_date=article_date,
        detail=f"{len(issues)} audit issue(s)",
    )
    repaired = normalize_translation(article, extract_json(raw), paragraphs_en)
    repaired["repair_source"] = "api_audit"
    repaired["repair_issue_count"] = len(issues)
    return repaired


def repair_summary_once(
    api_key: str,
    model: str,
    base_url: str,
    article: dict[str, Any],
    paragraphs_en: list[str],
    data: dict[str, Any],
    article_date: str,
) -> dict[str, Any]:
    summary = trim_summary_to_limit(str(data.get("opus_summary") or ""))
    if not summary:
        raise ValueError("summary repair returned empty opus_summary")
    repaired = dict(data)
    repaired["opus_summary"] = summary
    repaired["repair_source"] = "deterministic_summary_audit"
    repaired["repair_issue_count"] = 1
    return normalize_platform_names_in_translation(restore_dictionary_spacing_in_data(normalize_translation_currency(repaired)))


def resolve_requests(date: str) -> tuple[Path, dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    day_dir = DATA_DIR / date
    index = load_json(day_dir / "index.json")
    req_path = day_dir / "requests.json"
    if not req_path.exists():
        return req_path, index, {"date": date, "requested_ids": [], "requested_articles": []}, []
    req = load_json(req_path)
    by_url = {a.get("url"): a for a in index.get("articles", []) if a.get("url")}
    by_id = {a.get("id"): a for a in index.get("articles", [])}
    requested = []
    seen = set()
    for item in req.get("requested_articles", []):
        art = by_url.get(item.get("url")) if item.get("url") else by_id.get(item.get("id"))
        if art and art.get("translation_status") != "done" and art.get("url") not in seen:
            requested.append(art)
            seen.add(art.get("url"))
    mapped_ids = {item.get("id") for item in req.get("requested_articles", []) if item.get("url")}
    for aid in req.get("requested_ids", []):
        if aid in mapped_ids:
            continue
        art = by_id.get(aid)
        if art and art.get("translation_status") != "done" and art.get("url") not in seen:
            requested.append(art)
            seen.add(art.get("url"))
    return req_path, index, req, requested


def remove_completed_request(req: dict[str, Any], article: dict[str, Any]) -> dict[str, Any]:
    url = article.get("url")
    aid = article.get("id")
    req["requested_ids"] = [x for x in req.get("requested_ids", []) if x != aid]
    req["requested_articles"] = [x for x in req.get("requested_articles", []) if x.get("url") != url and x.get("id") != aid]
    return req


def _translate_one_article(
    *,
    date: str,
    article: dict[str, Any],
    req_path: Path,
    api_key: str,
    model: str,
    base_url: str,
    provider_label: str,
) -> bool:
    local_article = copy.deepcopy(article)
    local_index: dict[str, Any] = {}
    local_req: dict[str, Any] = {}
    article_id = int(local_article["id"])
    local_article, source = ensure_cached_source(date, local_article)
    with write_lock():
        source = load_cached_source(date, local_article)
        if not authoritative_source_paragraphs(source):
            raise RuntimeConflict("Source changed before translation started")
        expected_snapshot = article_snapshot(DATA_DIR, date, local_article)
    text = ""
    data: dict[str, Any] | None = None
    audit_issues: list[dict[str, str]] = []
    try:
        set_article_step(article_id, date=date, step="source", progress=12, message="抓取正文与缓存")
        cached_paragraphs = authoritative_source_paragraphs(source)
        text = "\n\n".join(cached_paragraphs)
        set_article_step(article_id, date=date, step="extract", progress=24, message="解析正文段落")
        paragraphs_en = cached_paragraphs or split_paragraphs(text)
        if not paragraphs_en:
            raise RuntimeError(f"no paragraphs extracted for #{local_article['id']}")
        terms = matched_terms(local_article.get("en_title", "") + "\n" + text, article=local_article)
        max_tokens = int(os.environ.get("TRANSLATOR_FULLTEXT_MAX_TOKENS", "12000"))
        set_article_step(article_id, date=date, step="model", progress=38, message=f"调用模型 {model}")
        raw, usage = call_deepseek_response(api_key, model, base_url, build_messages(local_article, paragraphs_en, terms), max_tokens=max_tokens)
        record_deepseek_usage_safe(
            task="fulltext",
            model=model,
            usage=usage,
            article_id=local_article.get("id"),
            article_title=local_article.get("cn_title") or local_article.get("en_title"),
            article_url=local_article.get("url"),
            article_date=date,
        )
        set_article_step(article_id, date=date, step="parse", progress=62, message="解析模型输出")
        result = extract_json(raw)
        data = normalize_translation(local_article, result, paragraphs_en)
        extra_pending = pending_for_translation(
            text, "\n".join(p["cn"] for p in data["paragraphs"])
        )
        if extra_pending:
            data["pending_dict"].extend(extra_pending)
        if data.get("pending_dict"):
            try:
                append_dict_candidates(
                    data["pending_dict"],
                    source="fulltext_api",
                    submitted_by=model,
                )
            except Exception:
                pass
        data = enforce_literal_dictionary_terms(data, paragraphs_en, terms)
        memory_errors = enforce_translation_memory(data, paragraphs_en)
        data["translator"] = "api"
        data["translator_provider"] = provider_label
        data["translator_model"] = model
        if source:
            if not data.get("cover") and source.get("cover_image"):
                data["cover"] = source["cover_image"]
            data["images"] = merge_images(data.get("images"), source.get("images"))
        if memory_errors:
            raise ValueError("; ".join(memory_errors))
        # Local observations are advisory; no repair, retry or API audit is performed.
        audit_issues = check_translation(article=local_article, paragraphs_en=paragraphs_en, data=data, required_terms=terms)
        data["reasoning_effort"] = (
            os.environ.get("TRANSLATOR_FULLTEXT_REASONING_EFFORT")
            or os.environ.get("TRANSLATOR_REASONING_EFFORT") or "provider_default"
        )
        data["prompt_version"] = PROMPT_VERSION
        data["quality_gate_version"] = QUALITY_GATE_VERSION
        data["quality_status"] = "pending_human_review"
        data["quality_review"] = {
            "mode": "human",
            "status": "pending",
            "checks": {"source_coverage": True},
            "warnings": audit_issues,
        }
        quality_errors = validate_translation_quality(data)
        if quality_errors:
            details = "; ".join(quality_errors)
            set_article_step(
                article_id,
                date=date,
                step="failed",
                progress=100,
                status="failed",
                message=f"质量门禁拒绝: {details}",
            )
            save_manual_review_failure(
                expected_snapshot=expected_snapshot,
                date=date,
                index=local_index,
                req_path=req_path,
                req=local_req,
                article=local_article,
                model=model,
                text=text,
                issues=[{"type": "quality_gate", "detail": error} for error in quality_errors],
                details=f"质量门禁拒绝: {details}",
                draft=data,
            )
            return False

        set_article_step(article_id, date=date, step="write", progress=92, message="写入译文文件")
        with article_transaction(DATA_DIR, date, local_article, local_index, local_req, expected_snapshot):
            trans_path = DATA_DIR / date / "translations" / f"{local_article['id']:02d}.json"
            write_json(trans_path, data)
            subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "translate_pipeline.py"), date, str(local_article["id"]), "--post"],
                cwd=REPO_ROOT,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                **subprocess_lock_kwargs(),
            )
            updated_index = load_json(DATA_DIR / date / "index.json")
            local_article.update(next(a for a in updated_index["articles"] if a["id"] == local_article["id"]))
            local_article["translation_status"] = "done"
            local_article["translation_path"] = f"translations/{local_article['id']:02d}.json"
            local_article["translator"] = "api"
            local_article["translator_provider"] = provider_label
            local_article["translator_model"] = model
            local_article.pop("translation_error", None)
            local_article.pop("translation_failed_at", None)
            write_json(DATA_DIR / date / "index.json", local_index)
            local_req = remove_completed_request(local_req, local_article)
            write_json(req_path, local_req)
            clear_manual_review_failure(date, int(local_article["id"]))
        set_article_step(article_id, date=date, step="done", progress=100, status="done", message="翻译完成")
        print(f"[OK] fulltext #{local_article['id']} {data['cn_title']}")
        return True
    except RuntimeConflict:
        # Never turn a concurrency conflict into a stale failure draft.
        raise
    except subprocess.CalledProcessError as exc:
        details = readable_subprocess_failure(exc)
        set_article_step(article_id, date=date, step="failed", progress=100, status="failed", message=details)
        save_manual_review_failure(
            expected_snapshot=expected_snapshot,
            date=date,
            index=local_index,
            req_path=req_path,
            req=local_req,
            article=local_article,
            model=model,
            text=text,
            issues=audit_issues,
            details=details,
            draft=data,
        )
        return False
    except Exception as exc:
        details = str(exc)
        set_article_step(article_id, date=date, step="failed", progress=100, status="failed", message=details)
        save_manual_review_failure(
            expected_snapshot=expected_snapshot,
            date=date,
            index=local_index,
            req_path=req_path,
            req=local_req,
            article=local_article,
            model=model,
            text=text,
            issues=audit_issues,
            details=details,
            draft=data,
        )
        return False


def translate_date(date: str, limit: int = 2, quiet_empty: bool = False) -> int:
    load_env_file()
    base_url = (os.environ.get("TRANSLATOR_BASE_URL") or os.environ.get("DEEPSEEK_BASE_URL") or "").strip() or DEFAULT_BASE_URL
    model = (os.environ.get("TRANSLATOR_MODEL") or os.environ.get("DEEPSEEK_MODEL") or "").strip() or DEFAULT_MODEL
    api_key = resolve_api_key(base_url, model=model)
    if not api_key:
        print(f"API_FULLTEXT_SKIP: {api_key_help(base_url, model=model)}")
        return 0
    provider_label = "anthropic" if is_claude_model(model) else "openai-compatible"
    with write_lock():
        req_path, _index, _req, requested = resolve_requests(date)
    if not requested:
        if not quiet_empty:
            print(f"API_FULLTEXT_SKIP: no requested articles for {date}")
        return 0
    work_items = list(requested[:limit])
    try:
        concurrency = int(os.environ.get("TRANSLATOR_FULLTEXT_CONCURRENCY") or "3")
    except ValueError:
        concurrency = 3
    concurrency = max(1, min(6, concurrency))
    translated = 0
    started = time.monotonic()
    budget_seconds = int(os.environ.get("TRANSLATOR_FULLTEXT_TIME_BUDGET_SECONDS", "1200"))

    if concurrency <= 1 or len(work_items) <= 1:
        for article in work_items:
            if time.monotonic() - started > budget_seconds:
                print(f"API_FULLTEXT_PAUSE: time budget reached after {translated} article(s)")
                break
            if _translate_one_article(
                date=date,
                article=article,
                req_path=req_path,
                api_key=api_key,
                model=model,
                base_url=base_url,
                provider_label=provider_label,
            ):
                translated += 1
    else:
        print(f"API_FULLTEXT_CONCURRENCY: date={date}, count={len(work_items)}, workers={min(concurrency, len(work_items))}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(concurrency, len(work_items))) as pool:
            futures = [
                pool.submit(
                    _translate_one_article,
                    date=date,
                    article=article,
                    req_path=req_path,
                    api_key=api_key,
                    model=model,
                    base_url=base_url,
                    provider_label=provider_label,
                )
                for article in work_items
            ]
            for fut in concurrent.futures.as_completed(futures):
                if fut.result():
                    translated += 1
    print(f"API_FULLTEXT_TRANSLATE_DONE: date={date}, translated={translated}")
    return translated


def _has_queued_requests(req_path: Path) -> bool:
    try:
        data = load_json(req_path)
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    return bool(data.get("requested_articles") or data.get("requested_ids"))


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else default_date()
    limit = int(os.environ.get("TRANSLATOR_FULLTEXT_LIMIT", "5"))
    if target == "--all":
        total = 0
        for req_path in sorted(DATA_DIR.glob("20??-??-??/requests.json")):
            if not _has_queued_requests(req_path):
                continue
            total += translate_date(req_path.parent.name, limit=limit, quiet_empty=True)
        print(f"API_FULLTEXT_TRANSLATE_ALL_DONE: translated={total}")
    else:
        translate_date(target, limit=limit)
    # Individual articles saved to needs_review are handled terminal states and
    # must not abort downstream cost logging or agent_doctor checks.
    if FAILED_ARTICLES:
        print(f"API_FULLTEXT_REVIEW_COUNT: {FAILED_ARTICLES}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
