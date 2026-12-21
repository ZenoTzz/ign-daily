#!/usr/bin/env python3
"""Translate need_titles.json queues with an OpenAI-compatible chat API.

This script only fills homepage metadata:
  - cn_title
  - summary
  - category
  - emoji

It does not translate full articles and does not write translations/NN.json.

Usage:
  TRANSLATOR_API_KEY=... python3 scripts/translate_titles_deepseek.py [YYYY-MM-DD|--all]
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from typing import Any

from runtime_write_lock import RuntimeConflict, write_lock, atomic_json
from common_paths import DATA_DIR, REPO_ROOT, configure_utf8_stdio, dict_path, env_paths
from api_provider import (
    anthropic_messages_endpoint,
    api_key_help,
    build_anthropic_payload,
    chat_completions_endpoint,
    is_claude_model,
    is_deepseek_model,
    is_gemini_model,
    is_openai_reasoning_model,
    normalize_reasoning_effort,
    parse_anthropic_response,
    provider_from_base_url,
    resolve_api_key,
)
from chinese_punctuation import normalize_chinese_quotes
from currency_utils import normalize_currency_text
from dict_matcher import (
    flatten_dict_terms as shared_flatten_dict_terms,
    iter_dict_terms,
    matched_terms_for_article,
    normalize_pending_dict,
    restore_dictionary_spacing,
    term_in_text,
)
from normalize_currency_files import normalize_date as normalize_currency_date
from platform_names import normalize_platform_names_in_translation
from prompt_blocks import stable_json, validate_style_check
from api_translation_prompt import title_user_payload, translation_system_prompt
from usage_logger import record_deepseek_usage_safe
from dict_candidates_store import append_dict_candidates
from douban_terms import pending_for_translation
from style_postprocess import apply_deterministic_style


configure_utf8_stdio()
CST = timezone(timedelta(hours=8))
DEFAULT_MODEL = "deepseek-v4-flash"
DEFAULT_BASE_URL = "https://api.deepseek.com"
CATEGORIES = ["游戏新闻", "评测评分", "影视资讯", "人物新闻", "行业动态", "科技新闻", "观点推荐"]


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


def flatten_dict_terms() -> dict[str, str]:
    return shared_flatten_dict_terms()


def matched_terms(text: str, limit: int | None = None, article: dict[str, Any] | None = None) -> dict[str, str]:
    return matched_terms_for_article(text, article=article, limit=limit, confirmed_only=True)


def apply_title_dictionary(en_title: str, cn_title: str) -> str:
    """Force only work-title dictionary names into a title.

    Do not prepend companies/platforms/people. The old behavior wrapped every
    dictionary hit in 《》, which produced titles such as 《PlayStation》前高管
    and 《Rockstar》《GTA6》开发者.
    """
    title = cn_title or ""
    work_terms = [
        (en, cn, cat)
        for en, cn, cat in iter_dict_terms()
        if cat in {"games", "movies_tv"}
        and cn
        and cn.casefold() != en.casefold()
        and re.search(r"[\u4e00-\u9fff]", cn)
    ]
    for en_term, cn_term, _cat in sorted(work_terms, key=lambda row: len(row[0]), reverse=True):
        if not term_in_text(en_term, en_title or "") or not cn_term or cn_term in title:
            continue
        prefix = cn_term.split("：", 1)[0].split(":", 1)[0]
        if prefix and prefix in title:
            title = re.sub(rf"《{re.escape(prefix)}[^》]*》", f"《{cn_term}》", title)
            if cn_term in title:
                continue
        title = f"《{cn_term}》{title}"
    title = re.sub(r"《([^》]*?(?:PlayStation|Nintendo Switch|Switch 2|PC|Steam|Epic|Rockstar|Bethesda|Microsoft|Sony)[^》]*?)》", r"\1", title)
    return title


NOISE_PHRASES = (
    "advertisement",
    "ign recommends",
    "continue reading",
    "sign up",
    "newsletter",
    "privacy policy",
    "terms of use",
    "contact us",
    "all rights reserved",
    "mapgenie",
    "howlongtobeat",
    "rock paper shotgun",
    "eurogamer",
    "maxroll",
    "vg247",
    "ign youtube",
    "ign tiktok",
    "ign's x",
    "is a freelance writer with ign",
    "contributed to ign",
    "be sure to give",
    "follow him on",
    "follow her on",
)

MIN_ARTICLE_BODY_CHARS = 300


class SourcePageError(ValueError):
    """Upstream returned a load-failure page, not an article."""


def is_source_error_page(text: str) -> bool:
    """A successful HTTP response can still be IGN's load-failure shell."""
    plain = re.sub(r"\s+", " ", text.casefold().replace("’", "'"))
    if re.search(
        r"\b(?:required|essential|necessary)\b.{0,40}\b(?:part|parts|component|components)\b"
        r".{0,60}(?:could(?: not|n't) load|failed to load|(?:did(?: not|n't)|would(?: not|n't)) load)",
        plain,
    ):
        return True
    return (
        ("browser extension" in plain and "browser settings" in plain)
        and bool(re.search(r"ad[ -]?block|try (?:using )?(?:a different|another) browser", plain))
    )


def validated_article_text(text: str) -> str:
    if is_source_error_page(text):
        raise SourcePageError("IGN returned a page-load error instead of article text")
    if len(text.strip()) < MIN_ARTICLE_BODY_CHARS:
        raise ValueError("extracted article text is too short")
    return text


def broken_summary(text: str) -> bool:
    """Identify a model paraphrase of the IGN load-failure page."""
    required_part_failed = re.search(
        r"(?:网站|页面)(?:的)?(?:必要|必需|所需).{0,18}(?:加载失败|未能加载|无法载入|无法加载)",
        text,
    )
    body_unavailable = re.search(r"(?:正文(?:内容)?|原文页面).{0,5}(?:未能(?:正常)?加载|无法加载|加载失败|不可用)", text)
    error_context = re.search(r"原文|提供的正文|页面(?:提示|显示)|浏览器(?:扩展|设置)", text)
    return bool(required_part_failed or (body_unavailable and error_context))


def remove_html_noise(html: str) -> str:
    html = re.sub(r"(?is)<script\b.*?</script>|<style\b.*?</style>|<noscript\b.*?</noscript>", " ", html)
    html = re.sub(r"(?is)<svg\b.*?</svg>|<picture\b.*?</picture>|<figure\b.*?</figure>", " ", html)
    html = re.sub(r"(?is)<(header|nav|footer|aside|form|button)\b.*?</\1>", " ", html)
    # Only treat structural containers as removable noise.  The previous
    # expression searched every byte of every opening tag, so ordinary article
    # links such as ``.../thread-132900...`` matched the substring ``ad-`` and
    # lost their visible anchor text (for example "Board Channels").
    html = re.sub(
        r"(?is)<(div|section)\b"
        r"(?=[^>]*(?:class|id|role|data-cy)=[\"'][^\"']*"
        r"(?:nav|footer|header|sidebar|menu|breadcrumb|social|share|newsletter|promo|advert|recommend|(?:^|[\s_-])ad(?:[\s_-]|$))"
        r"[^\"']*[\"'])[^>]*>.*?</\1>",
        " ",
        html,
    )
    return html


def html_to_text(html: str) -> str:
    html = remove_html_noise(html)
    html = re.sub(r"(?is)<(br|p|div|section|article|main|h[1-6]|li|blockquote)\b[^>]*>", "\n", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    text = unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def is_noise_line(line: str) -> bool:
    text = re.sub(r"\s+", " ", line).strip()
    if not text:
        return True
    lower = text.lower()
    if any(p in lower for p in NOISE_PHRASES):
        return True
    if text.count("•") >= 3 or text.count("|") >= 4:
        return True
    if len(text) < 35 and re.search(r"^(news|reviews|guides|videos|games|movies|tv|deals)\b", lower):
        return True
    return False


def clean_article_text(text: str, max_chars: int) -> str:
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if not is_noise_line(line)]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()[:max_chars]


def looks_article_subheading(text: str) -> bool:
    text = re.sub(r"\s+", " ", text).strip()
    if is_noise_line(text):
        return False
    if not (3 <= len(text) <= 140):
        return False
    return bool(re.match(r"^\d+[\.)]\s+\S", text)) or text.endswith(":")


def extract_article_text(html: str, max_chars: int) -> str:
    html = remove_html_noise(html)
    article_blocks: list[str] = []
    article_paragraph_count = 0
    inside_article_body = False
    for match in re.finditer(r"(?is)<(h[2-3]|p)\b([^>]*)>(.*?)</\1>", html):
        tag, attrs, body = match.group(1).lower(), match.group(2), match.group(3)
        if tag == "p":
            is_article_paragraph = (
                re.search(r'data-cy=["\']paragraph["\']', attrs, re.I)
                or re.search(r'class=["\'][^"\']*\bparagraph\b', attrs, re.I)
            )
            if not is_article_paragraph:
                continue
            line = clean_article_text(html_to_text(body), max_chars=max_chars)
            if line:
                article_blocks.append(line)
                article_paragraph_count += 1
                inside_article_body = True
            continue

        if not inside_article_body:
            continue
        line = clean_article_text(html_to_text(body), max_chars=max_chars)
        if line and looks_article_subheading(line):
            article_blocks.append(line)

    if article_paragraph_count >= 2:
        return clean_article_text("\n\n".join(article_blocks), max_chars=max_chars)

    candidates = []
    for pattern in (
        r"(?is)<article\b[^>]*>(.*?)</article>",
        r"(?is)<main\b[^>]*>(.*?)</main>",
        r"(?is)<div\b[^>]*(?:article|content|page-content|post-content|article-content)[^>]*>(.*?)</div>",
    ):
        candidates.extend(match.group(1) for match in re.finditer(pattern, html))
    candidates.append(html)
    best = ""
    best_score = -1
    for candidate in candidates:
        text = clean_article_text(html_to_text(candidate), max_chars=max_chars * 2)
        score = len(text) - 600 * sum(1 for p in NOISE_PHRASES if p in text.lower()) - 120 * text.count("•")
        if score > best_score:
            best = text
            best_score = score
    return best[:max_chars]


def fetch_article_text(url: str, max_chars: int = 9000) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        html = resp.read().decode("utf-8", errors="replace")
    return validated_article_text(extract_article_text(html, max_chars))


def cached_source_path(date: str, article: dict[str, Any]) -> Path:
    return DATA_DIR / date / "sources" / f"{int(article['id']):02d}.json"


def cached_article_text(date: str, article: dict[str, Any], max_chars: int = 9000) -> str:
    path = cached_source_path(date, article)
    if not path.exists():
        return ""
    try:
        source = load_json(path)
    except Exception:
        return ""
    if not isinstance(source, dict) or source.get("url") != article.get("url"):
        return ""
    body = str(source.get("body_en") or "").strip()
    if not body and isinstance(source.get("paragraphs_en"), list):
        body = "\n\n".join(str(p).strip() for p in source["paragraphs_en"] if str(p).strip())
    try:
        return validated_article_text(body)[:max_chars]
    except ValueError:
        return ""


def read_optional(path: str, max_chars: int = 10000) -> str:
    p = REPO_ROOT / path
    if not p.exists():
        return ""
    return p.read_text(encoding="utf-8", errors="replace")[:max_chars]


def extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            raise
        return json.loads(match.group(0))


def normalize_thinking_mode(value: str | None = None) -> str:
    mode = (value or os.environ.get("TRANSLATOR_THINKING_MODE") or os.environ.get("DEEPSEEK_THINKING_MODE") or "disabled").strip().lower()
    aliases = {
        "off": "disabled",
        "false": "disabled",
        "none": "disabled",
        "no": "disabled",
        "low": "high",
        "medium": "high",
        "xhigh": "max",
    }
    mode = aliases.get(mode, mode)
    return mode if mode in {"disabled", "high", "max"} else "disabled"


def apply_thinking_mode(payload: dict[str, Any]) -> None:
    mode = normalize_thinking_mode()
    if mode == "disabled":
        payload["thinking"] = {"type": "disabled"}
        return
    payload["thinking"] = {"type": "enabled"}
    payload["reasoning_effort"] = mode


def call_deepseek_response(api_key: str, model: str, base_url: str, messages: list[dict[str, str]], max_tokens: int | None = None) -> tuple[str, dict[str, Any]]:
    provider = provider_from_base_url(base_url)
    claude_model = is_claude_model(model)
    openai_reasoning = provider == "generic" and is_openai_reasoning_model(model)
    gemini_model = provider == "gemini" or is_gemini_model(model)
    deepseek_model = provider == "deepseek" or is_deepseek_model(model)
    if claude_model:
        endpoint = anthropic_messages_endpoint(base_url)
        effort = normalize_reasoning_effort()
        payload = build_anthropic_payload(
            model=model,
            messages=messages,
            max_tokens=max_tokens or 1200,
            effort=effort,
            temperature=0.2,
        )
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        }
    else:
        endpoint = chat_completions_endpoint(base_url)
        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
            "response_format": {"type": "json_object"},
        }
        if openai_reasoning:
            # GPT-5.6/GPT-6 reasoning requests use max_completion_tokens and
            # omit temperature and DeepSeek's proprietary thinking field.
            payload["max_completion_tokens"] = max_tokens or 1200
            effort = normalize_reasoning_effort()
            if effort is not None:
                payload["reasoning_effort"] = effort
        elif gemini_model:
            # Gemini models on OpenAI-compatible relays accept standard
            # reasoning_effort and must not receive DeepSeek's thinking field.
            payload["temperature"] = 0.2
            payload["max_tokens"] = max_tokens or 1200
            effort = normalize_reasoning_effort()
            if effort is not None:
                payload["reasoning_effort"] = effort
        else:
            payload["temperature"] = 0.2
            payload["max_tokens"] = max_tokens or 1200
        if deepseek_model or (provider not in {"gemini", "generic"} and not openai_reasoning):
            apply_thinking_mode(payload)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        api_timeout = int(os.environ.get("TRANSLATOR_API_TIMEOUT_SECONDS") or "180")
    except ValueError:
        api_timeout = 180
    api_timeout = max(30, min(1800, api_timeout))
    try:
        api_attempts = int(os.environ.get("TRANSLATOR_API_MAX_ATTEMPTS") or "3")
    except ValueError:
        api_attempts = 3
    api_attempts = max(1, min(5, api_attempts))
    transient_codes = {408, 409, 425, 429, 500, 502, 503, 504}
    for attempt in range(1, api_attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=api_timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            if exc.code not in transient_codes or attempt >= api_attempts:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt >= api_attempts:
                raise
        delay = min(15, 2 ** attempt)
        print(f"[RETRY] transient API failure; attempt {attempt + 1}/{api_attempts} in {delay}s")
        time.sleep(delay)
    if claude_model:
        return parse_anthropic_response(data)
    choice = data["choices"][0]
    usage = data.get("usage") or {}
    usage["_finish_reason"] = choice.get("finish_reason") or ""
    return choice["message"]["content"], usage


def call_deepseek(api_key: str, model: str, base_url: str, messages: list[dict[str, str]], max_tokens: int | None = None) -> str:
    content, _usage = call_deepseek_response(api_key, model, base_url, messages, max_tokens=max_tokens)
    return content


def build_messages(article: dict[str, Any], article_text: str, terms: dict[str, str]) -> list[dict[str, str]]:
    user = title_user_payload(article=article, article_text=article_text, terms=terms, allowed_categories=CATEGORIES)
    return [
        {"role": "system", "content": translation_system_prompt()},
        {"role": "user", "content": stable_json(user)},
    ]


def normalize_result(result: dict[str, Any]) -> dict[str, Any]:
    category = str(result.get("category") or "游戏新闻")
    if category not in CATEGORIES:
        category = "游戏新闻"
    emoji = str(result.get("emoji") or "📰").strip()[:4]
    pending = normalize_pending_dict(result.get("pending_dict"))
    return normalize_platform_names_in_translation({
        "cn_title": normalize_chinese_quotes(
            restore_dictionary_spacing(normalize_currency_text(str(result.get("cn_title") or "").strip()))
        ),
        "summary": normalize_chinese_quotes(
            restore_dictionary_spacing(normalize_currency_text(str(result.get("summary") or "").strip()))
        ),
        "category": category,
        "emoji": emoji,
        "pending_dict": pending,
        "style_self_check": result.get("style_self_check"),
    })


def translate_date(date: str, limit: int = 8) -> int:
    load_env_file()
    base_url = (os.environ.get("TRANSLATOR_BASE_URL") or os.environ.get("DEEPSEEK_BASE_URL") or "").strip() or DEFAULT_BASE_URL
    model = (os.environ.get("TRANSLATOR_MODEL") or os.environ.get("DEEPSEEK_MODEL") or "").strip() or DEFAULT_MODEL
    api_key = resolve_api_key(base_url, model=model)
    if not api_key:
        print(f"API_TITLE_SKIP: {api_key_help(base_url, model=model)}")
        return 0
    title_max_tokens = int(os.environ.get("TRANSLATOR_TITLE_MAX_TOKENS") or "4000")

    day_dir = DATA_DIR / date
    index_path = day_dir / "index.json"
    queue_path = day_dir / "need_titles.json"
    if not index_path.exists():
        print(f"API_TITLE_SKIP: no index.json for {date}")
        return 0
    if not queue_path.exists():
        print(f"API_TITLE_SKIP: no need_titles.json for {date}")
        return 0

    with write_lock():
        index = load_json(index_path)
        queue = load_json(queue_path)
    if not queue:
        print(f"API_TITLE_SKIP: empty need_titles.json for {date}")
        return 0

    by_url = {a.get("url"): a for a in index.get("articles", []) if a.get("url")}
    remaining = []
    translated = 0
    for item in queue:
        if translated >= limit:
            remaining.append(item)
            continue
        url = item.get("url")
        article = by_url.get(url)
        if not article:
            print(f"[KEEP] queue URL not found in index: {url}")
            remaining.append(item)
            continue
        baseline = copy.deepcopy(article)
        try:
            article_text = cached_article_text(date, article)
            if not article_text:
                print(f"[WAIT] #{article.get('id')}: valid source not cached; title/summary kept queued")
                continue
            terms = matched_terms((article.get("en_title") or "") + "\n" + article_text, article=article)
            messages = build_messages(article, article_text, terms)
            result = None
            for attempt, max_tokens in enumerate(
                (title_max_tokens, min(max(title_max_tokens * 2, 6000), 12000)),
                start=1,
            ):
                raw, usage = call_deepseek_response(
                    api_key,
                    model,
                    base_url,
                    messages,
                    max_tokens=max_tokens,
                )
                finish_reason = str(usage.get("_finish_reason") or "")
                record_deepseek_usage_safe(
                    task="title",
                    model=model,
                    usage=usage,
                    article_id=article.get("id"),
                    article_title=article.get("cn_title") or article.get("en_title"),
                    article_url=article.get("url"),
                    article_date=date,
                    detail=f"attempt={attempt}; max_tokens={max_tokens}; finish_reason={finish_reason or 'unknown'}",
                )
                completion_tokens = int(usage.get("completion_tokens") or 0)
                truncated = finish_reason == "length" or completion_tokens >= max_tokens
                if truncated:
                    if attempt == 1:
                        print(f"[RETRY] #{article.get('id')} output truncated at {max_tokens} tokens")
                        continue
                    raise ValueError(f"model output remained truncated at {max_tokens} tokens")
                result = normalize_result(extract_json(raw))
                validation_errors = []  # Editorial review is performed by the user, not model declarations.
                if validation_errors:
                    raise ValueError(f"style check failed: {'; '.join(validation_errors)}")
                break
            if result is None:
                raise ValueError("model output remained truncated after retry")
            if not result["cn_title"] or not result["summary"]:
                raise ValueError("model returned empty cn_title or summary")
            if broken_summary(result["summary"]):
                raise ValueError("model summary describes an IGN page-load error; kept queued")
            result["cn_title"] = apply_deterministic_style(result["cn_title"], is_title=True)
            result["summary"] = apply_deterministic_style(result["summary"])
            result["pending_dict"].extend(pending_for_translation(
                article_text, result["cn_title"] + "\n" + result["summary"]
            ))
            if result["pending_dict"]:
                try:
                    append_dict_candidates(
                        result["pending_dict"],
                        source="title_api",
                        submitted_by=model,
                    )
                except Exception:
                    pass
            with write_lock():
                latest = load_json(index_path)
                current = next((a for a in latest.get("articles", []) if a.get("url") == url), None)
                if current != baseline:
                    raise RuntimeConflict("Title inputs changed during translation; kept newer article")
                article = current
                article["cn_title"] = result["cn_title"]
                article["summary"] = result["summary"]
                article["category"] = result["category"]
                article["emoji"] = result["emoji"]
                if result["pending_dict"]:
                    article["pending_dict"] = result["pending_dict"]
                translated += 1
                write_json(index_path, latest)
                latest_queue = load_json(queue_path)
                write_json(queue_path, [q for q in latest_queue if q != item])
            print(f"[OK] #{article.get('id')} {result['cn_title']}")
            time.sleep(0.5)
        except Exception as exc:
            print(f"[KEEP] failed to translate {url}: {exc}")
            remaining.append(item)

    remaining = load_json(queue_path)
    print(f"API_TITLE_TRANSLATE_DONE: date={date}, translated={translated}, remaining={len(remaining)}")
    return translated


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else default_date()
    limit = int(os.environ.get("TRANSLATOR_TITLE_LIMIT") or os.environ.get("DEEPSEEK_TITLE_LIMIT") or "30")
    if target == "--all":
        total = 0
        for queue_path in sorted(DATA_DIR.glob("20??-??-??/need_titles.json")):
            try:
                if load_json(queue_path):
                    total += translate_date(queue_path.parent.name, limit=limit)
            except Exception as exc:
                print(f"[KEEP] failed date {queue_path.parent.name}: {exc}")
        print(f"API_TITLE_TRANSLATE_ALL_DONE: translated={total}")
    else:
        translate_date(target, limit=limit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
