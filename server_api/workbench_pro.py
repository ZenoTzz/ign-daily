"""High-leverage workbench extensions for IGN Daily FastAPI server.

Provides:
- SSRF-safe media cache proxy (/media/proxy) + zero-CORS ZIP download (/articles/{date}/{article_id}/media.zip)
- Real-time SSE job stream (/jobs/stream)
- One-click source rescue & manual paste (/articles/{date}/{article_id}/source)
- Style-aware AI paragraph rewrite assistant (/articles/{date}/{article_id}/rewrite-paragraph)
- One-click finalize & real-time learning flywheel (/articles/{date}/{article_id}/finalize)
- Editorial triage metadata update (/articles/{date}/{article_id}/triage)
- Ops health summary (/ops/health)
"""
from __future__ import annotations

import asyncio
import difflib
import hashlib
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import fastapi as _fastapi
from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

Query = getattr(_fastapi, "Query", lambda default=None, **_kwargs: default)
Response = getattr(_fastapi, "Response", object)
try:
    from fastapi.responses import FileResponse, StreamingResponse
except Exception:  # Dependency-free unit test stub compatibility
    FileResponse = Response  # type: ignore[assignment]
    StreamingResponse = Response  # type: ignore[assignment]

CST = timezone(timedelta(hours=8))
MEDIA_CACHE_TTL_DAYS = 45
MAX_MEDIA_BYTES = 15 * 1024 * 1024
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}
_LAST_PRUNE_AT = 0.0


class SourceRescueRequest(BaseModel):
    mode: str = Field(default="retry", pattern="^(retry|manual)$")
    body_en: str = Field(default="", max_length=250_000)
    title_en: str = Field(default="", max_length=1000)
    cover_image: str = Field(default="", max_length=2000)
    images: list[str] = Field(default_factory=list)


class ParagraphRewriteRequest(BaseModel):
    paragraph_index: int = Field(ge=0, le=500)
    en: str = Field(min_length=1, max_length=20_000)
    cn: str = Field(default="", max_length=20_000)
    style: str = Field(default="natural", max_length=64)
    instruction: str = Field(default="", max_length=1000)


class FinalizeLearningRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2000)
    expected_revision: str | None = None
    title: str = Field(default="", max_length=1000)
    subtitle: str = Field(default="", max_length=2000)
    summary: str = Field(default="", max_length=5000)
    body: str = Field(default="", max_length=300_000)


class TriageUpdateRequest(BaseModel):
    priority: str | None = Field(default=None, pattern="^(S|A|B|C)?$")
    topic_cluster: str | None = Field(default=None, max_length=80)
    angle: str | None = Field(default=None, max_length=300)
    tags: list[str] | None = None


class DictTermDeleteRequest(BaseModel):
    category: str = Field(min_length=1, max_length=32)
    en: str = Field(min_length=1, max_length=200)


class DictCandidateBatchRequest(BaseModel):
    action: str = Field(pattern="^(approve|reject)$")
    ids: list[str] = Field(min_length=1, max_length=200)


class LearningDecisionRequest(BaseModel):
    rule_id: str = Field(min_length=1, max_length=120)
    decision: str = Field(pattern="^(accept|limit|reject|observe|archive)$")
    note: str = Field(default="", max_length=500)
    week_id: str = Field(default="", max_length=32)


class SuggestTitleRequest(BaseModel):
    en_title: str = Field(default="", max_length=1000)
    cn_title: str = Field(default="", max_length=1000)
    summary: str = Field(default="", max_length=3000)
    category: str = Field(default="游戏新闻", max_length=64)


class ModelTestRequest(BaseModel):
    preset_id: str = Field(default="", max_length=160)
    model: str = Field(default="", max_length=160)
    base_url: str = Field(default="", max_length=400)
    api_key_env: str = Field(default="", max_length=80)
    thinking: str = Field(default="", max_length=32)


def is_allowed_media_url(raw_url: str) -> bool:
    try:
        parsed = urlsplit(str(raw_url or "").strip())
    except Exception:
        return False
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    if not (host == "ignimgs.com" or host.endswith(".ignimgs.com")):
        return False
    path_lower = parsed.path.lower()
    return any(path_lower.endswith(ext) for ext in ALLOWED_IMAGE_EXTS)


def _media_cache_dir(app_dir: Path) -> Path:
    d = app_dir / "data" / "media_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _prune_media_cache_if_due(cache_dir: Path) -> None:
    global _LAST_PRUNE_AT
    now = time.time()
    if now - _LAST_PRUNE_AT < 3600:
        return
    _LAST_PRUNE_AT = now
    cutoff = now - MEDIA_CACHE_TTL_DAYS * 86400
    try:
        for item in cache_dir.iterdir():
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink(missing_ok=True)
    except OSError:
        pass


def fetch_and_cache_media(app_dir: Path, url: str) -> tuple[Path, str]:
    if not is_allowed_media_url(url):
        raise HTTPException(status_code=400, detail="Only https://*.ignimgs.com image URLs are allowed")
    cache_dir = _media_cache_dir(app_dir)
    _prune_media_cache_if_due(cache_dir)

    parsed = urlsplit(url)
    suffix = Path(parsed.path).suffix.lower()
    if suffix not in ALLOWED_IMAGE_EXTS:
        suffix = ".jpg"
    key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]
    target = cache_dir / f"{key}{suffix}"
    meta_path = cache_dir / f"{key}.ctype"

    if target.is_file() and target.stat().st_size > 0:
        ctype = meta_path.read_text(encoding="utf-8").strip() if meta_path.is_file() else (mimetypes.guess_type(target.name)[0] or "image/jpeg")
        return target, ctype

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if not ctype.startswith("image/"):
                raise HTTPException(status_code=502, detail=f"Upstream returned non-image content-type: {ctype or 'unknown'}")
            raw = resp.read(MAX_MEDIA_BYTES + 1)
            if len(raw) > MAX_MEDIA_BYTES:
                raise HTTPException(status_code=413, detail="Image exceeds 15MB limit")
            if not raw:
                raise HTTPException(status_code=502, detail="Upstream image was empty")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch upstream image: {type(exc).__name__}") from exc

    tmp = cache_dir / f".{key}.{os.getpid()}.tmp"
    try:
        tmp.write_bytes(raw)
        tmp.replace(target)
        meta_path.write_text(ctype, encoding="utf-8")
    finally:
        tmp.unlink(missing_ok=True)
    return target, ctype


def _load_env_map(app_dir: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for p in (app_dir / ".env",):
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def _load_merged_env(app_dir: Path) -> dict[str, str]:
    merged = _load_env_map(app_dir)
    for k, v in os.environ.items():
        if v:
            merged[k] = v
    return merged


def _resolve_translator_config(
    app_dir: Path,
    role: str = "fulltext",
    override: dict[str, str] | None = None,
) -> tuple[str, str, str, str]:
    import api_provider as ap

    cfg_path = app_dir / "data" / "automation-config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.is_file() else {}
    resolved = ap.resolve_role_config(cfg, role=role)
    if override:
        preset_id = str(override.get("preset_id") or "").strip()
        if preset_id:
            fake_cfg = dict(cfg) if isinstance(cfg, dict) else {}
            fake_cfg[f"api_{role}_preset"] = preset_id
            fake_cfg.pop(f"api_{role}_model", None)
            fake_cfg.pop(f"api_{role}_base_url", None)
            fake_cfg.pop(f"api_{role}_key_env", None)
            resolved = ap.resolve_role_config(fake_cfg, role=role)
        for field in ("model", "base_url", "api_key_env", "thinking"):
            val = str(override.get(field) or "").strip()
            if val:
                resolved[field] = val.rstrip("/") if field == "base_url" else val
    base_url = resolved["base_url"]
    model = resolved["model"]
    key_env = resolved["api_key_env"]
    thinking = resolved["thinking"]
    env_map = _load_merged_env(app_dir)
    api_key = ap.resolve_api_key(base_url, model=model, key_env=key_env, env_map=env_map)
    if not api_key:
        raise HTTPException(status_code=503, detail=ap.api_key_help(base_url, model=model, key_env=key_env))
    return base_url, model, api_key, thinking


def _match_dict_terms_for_text(app_dir: Path, text: str, limit: int = 25) -> list[tuple[str, str]]:
    dict_path = app_dir / "data" / "dict.json"
    if not dict_path.is_file():
        return []
    try:
        data = json.loads(dict_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []
    low = text.lower()
    hits: list[tuple[str, str]] = []
    for cat, entries in data.items():
        if cat == "_meta" or not isinstance(entries, dict):
            continue
        for en, cn in entries.items():
            if len(en) >= 3 and en.lower() in low and isinstance(cn, str) and cn.strip():
                hits.append((en, cn.strip()))
                if len(hits) >= limit:
                    return hits
    return hits


def _call_chat_completions_with_meta(
    base_url: str,
    model: str,
    api_key: str,
    messages: list[dict[str, str]],
    timeout: float = 60.0,
    thinking: str | None = None,
    max_tokens: int | None = None,
) -> tuple[str, dict[str, Any]]:
    import api_provider as ap

    effort = ap.normalize_reasoning_effort(thinking) if thinking is not None else None
    claude_model = ap.is_claude_model(model)
    openai_reasoning = ap.provider_from_base_url(base_url) == "generic" and ap.is_openai_reasoning_model(model)
    gemini_model = ap.provider_from_base_url(base_url) == "gemini" or ap.is_gemini_model(model)
    deepseek_model = ap.provider_from_base_url(base_url) == "deepseek" or ap.is_deepseek_model(model)
    if claude_model:
        endpoint = ap.anthropic_messages_endpoint(base_url)
        req_payload = ap.build_anthropic_payload(
            model=model,
            messages=messages,
            max_tokens=max_tokens or 1600,
            effort=effort,
            temperature=0.4,
        )
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "User-Agent": "ign-daily-workbench/2.0",
        }
    else:
        endpoint = ap.chat_completions_endpoint(base_url)
        req_payload = {
            "model": model,
            "messages": messages,
        }
        if openai_reasoning:
            req_payload["max_completion_tokens"] = max_tokens or 2400
            if effort is not None:
                req_payload["reasoning_effort"] = effort
        elif gemini_model:
            req_payload["temperature"] = 0.4
            req_payload["max_tokens"] = max_tokens or 4096
            if effort is not None:
                req_payload["reasoning_effort"] = effort
        else:
            req_payload["temperature"] = 0.4
            req_payload["max_tokens"] = max_tokens or 1600
            if deepseek_model:
                if effort in (None, "none"):
                    req_payload["thinking"] = {"type": "disabled"}
                else:
                    ds_effort = "max" if effort in ("xhigh", "max") else "high"
                    req_payload["thinking"] = {"type": "enabled"}
                    req_payload["reasoning_effort"] = ds_effort
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "ign-daily-workbench/2.0",
        }
    body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:240]
        raise HTTPException(status_code=502, detail=f"LLM upstream HTTP {exc.code}: {detail}") from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LLM upstream failed: {type(exc).__name__}") from exc
    if claude_model:
        text, usage = ap.parse_anthropic_response(payload)
        return text.strip(), usage
    choices = payload.get("choices") or []
    if not choices:
        raise HTTPException(status_code=502, detail="LLM returned no choices")
    ch = choices[0]
    msg = ch.get("message") or {}
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    usage = dict(usage)
    usage["_finish_reason"] = str(ch.get("finish_reason") or "")
    return str(msg.get("content") or "").strip(), usage


def _call_chat_completions(
    base_url: str,
    model: str,
    api_key: str,
    messages: list[dict[str, str]],
    timeout: float = 60.0,
    thinking: str | None = None,
) -> str:
    text, _usage = _call_chat_completions_with_meta(
        base_url, model, api_key, messages, timeout=timeout, thinking=thinking
    )
    return text


def _parse_rewrite_candidates(raw: str) -> list[dict[str, str]]:
    text = raw.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", text, re.S)
    if m:
        text = m.group(1)
    try:
        parsed = json.loads(text)
        items = parsed.get("candidates") if isinstance(parsed, dict) else parsed
        if isinstance(items, list):
            out = []
            for item in items:
                if isinstance(item, dict) and str(item.get("cn") or "").strip():
                    out.append({
                        "label": str(item.get("label") or "建议版本").strip(),
                        "cn": str(item.get("cn") or "").strip(),
                        "note": str(item.get("note") or "").strip(),
                    })
            if out:
                return out[:3]
    except Exception:
        pass
    return [{"label": "润色建议", "cn": raw.strip(), "note": ""}] if raw.strip() else []


def _bigrams(text: str) -> set[str]:
    clean = re.sub(r"[\s《》「」“”\"'，。！？：；、,.!?:;\-—()（）]+", "", (text or "").lower())
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i:i + 2] for i in range(len(clean) - 1)}


def _retrieve_exemplars(app_dir: Path, *, kind: str = "paragraph", query: str = "", limit: int = 3) -> list[dict[str, Any]]:
    ex_path = app_dir / "data" / "learning" / "style-exemplars.json"
    if not ex_path.is_file():
        return []
    try:
        data = json.loads(ex_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []
    pool = data.get("title_exemplars" if kind == "title" else "paragraph_exemplars") or []
    if not isinstance(pool, list) or not pool:
        return []
    if not query.strip():
        return pool[:limit]
    q_bg = _bigrams(query)
    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, item in enumerate(pool):
        if not isinstance(item, dict):
            continue
        hay = f"{item.get('en_title', '')} {item.get('ai_title', '')} {item.get('user_title', '')} {item.get('en', '')} {item.get('before', '')} {item.get('category', '')}"
        h_bg = _bigrams(hay)
        sim = (len(q_bg & h_bg) / len(q_bg | h_bg)) if (q_bg and h_bg) else 0.0
        scored.append((sim, -idx, item))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [row[2] for row in scored[:limit]]


def _record_polish_learning_diff(app_dir: Path, date: str, article_id: int, url: str, orig_trans: dict[str, Any], polish_draft: dict[str, Any], username: str) -> dict[str, Any]:
    now_cn = datetime.now(CST)
    iso_week = f"{now_cn.isocalendar().year}-W{now_cn.isocalendar().week:02d}"
    orig_paras = [str(p.get("cn") or "").strip() for p in (orig_trans.get("paragraphs") or []) if isinstance(p, dict)]
    en_paras = [str(p.get("en") or "").strip() for p in (orig_trans.get("paragraphs") or []) if isinstance(p, dict)]
    final_paras = [line.strip() for line in str(polish_draft.get("body") or "").replace("\r\n", "\n").split("\n") if line.strip()]

    diffs: list[dict[str, Any]] = []
    orig_title = str(orig_trans.get("cn_title") or "").strip()
    final_title = str(polish_draft.get("title") or "").strip()
    final_subtitle = str(polish_draft.get("subtitle") or "").strip()
    if final_title and orig_title and final_title != orig_title:
        diffs.append({"field": "title", "before": orig_title, "after": final_title})

    for idx in range(min(len(orig_paras), len(final_paras))):
        if orig_paras[idx] != final_paras[idx]:
            ratio = difflib.SequenceMatcher(None, orig_paras[idx], final_paras[idx]).ratio()
            diffs.append({
                "field": f"paragraph_{idx + 1}",
                "en": en_paras[idx][:600] if idx < len(en_paras) else "",
                "before": orig_paras[idx],
                "after": final_paras[idx],
                "similarity": round(ratio, 3),
            })

    daily_dir = app_dir / "data" / "learning" / "daily"
    daily_dir.mkdir(parents=True, exist_ok=True)
    daily_path = daily_dir / f"{date}.json"
    daily_records: list[dict[str, Any]] = []
    if daily_path.is_file():
        try:
            loaded = json.loads(daily_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, list):
                daily_records = loaded
            elif isinstance(loaded, dict) and isinstance(loaded.get("entries"), list):
                daily_records = loaded["entries"]
        except Exception:
            daily_records = []

    entry = {
        "date": date,
        "article_id": article_id,
        "url": url,
        "title": final_title or orig_title,
        "subtitle": final_subtitle,
        "finalized_by": username,
        "finalized_at": now_cn.isoformat(timespec="seconds"),
        "changed_count": len(diffs),
        "diffs": diffs[:40],
    }
    daily_records = [r for r in daily_records if not (r.get("url") == url and r.get("article_id") == article_id)]
    daily_records.append(entry)
    daily_path.write_text(json.dumps(daily_records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 1. Update Layer 4 Style Exemplar Bank live
    ex_path = app_dir / "data" / "learning" / "style-exemplars.json"
    ex_path.parent.mkdir(parents=True, exist_ok=True)
    ex_data: dict[str, Any] = {}
    if ex_path.is_file():
        try:
            ex_data = json.loads(ex_path.read_text(encoding="utf-8-sig"))
        except Exception:
            ex_data = {}
    t_exs = [x for x in (ex_data.get("title_exemplars") or []) if not (x.get("date") == date and x.get("article_id") == article_id)]
    if final_title and (final_subtitle or (orig_title and final_title != orig_title)):
        t_exs.insert(0, {
            "date": date,
            "article_id": article_id,
            "category": str(orig_trans.get("category") or "游戏新闻"),
            "en_title": str(orig_trans.get("en_title") or ""),
            "ai_title": orig_title,
            "user_title": final_title,
            "user_subtitle": final_subtitle,
        })
    p_exs = [x for x in (ex_data.get("paragraph_exemplars") or []) if not (x.get("date") == date and x.get("article_id") == article_id)]
    for d in diffs:
        if str(d.get("field", "")).startswith("paragraph_") and 0.42 <= float(d.get("similarity", 0)) <= 0.90:
            p_exs.insert(0, {
                "date": date,
                "article_id": article_id,
                "category": str(orig_trans.get("category") or "游戏新闻"),
                "en": d.get("en", ""),
                "before": d.get("before", ""),
                "after": d.get("after", ""),
                "similarity": d.get("similarity", 0),
            })
    ex_data = {
        "schema_version": 1,
        "updated_at": now_cn.isoformat(timespec="seconds"),
        "source": "google_docs_and_web_polish",
        "stats": {
            "title_exemplars": len(t_exs[:250]),
            "paragraph_exemplars": len(p_exs[:400]),
        },
        "title_exemplars": t_exs[:250],
        "paragraph_exemplars": p_exs[:400],
    }
    ex_path.write_text(json.dumps(ex_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 2. Update data/learning/observations.json so learning.html "观察中" tab reflects immediately
    obs_path = app_dir / "data" / "learning" / "observations.json"
    obs_store: dict[str, Any] = {"active": [], "archived": []}
    if obs_path.is_file():
        try:
            loaded_obs = json.loads(obs_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded_obs, dict):
                obs_store = {
                    "active": list(loaded_obs.get("active") or []),
                    "archived": list(loaded_obs.get("archived") or []),
                }
        except Exception:
            pass
    if diffs:
        sample = diffs[0]
        obs_id = f"web-polish-{date}-{article_id}"
        obs_store["active"] = [o for o in obs_store["active"] if o.get("id") != obs_id]
        obs_store["active"].insert(0, {
            "id": obs_id,
            "title": f"润色样本：{final_title or orig_title}",
            "rule": f"共修改 {len(diffs)} 处（例：{sample.get('before', '')[:45]} → {sample.get('after', '')[:45]}）",
            "category": "polish_exemplar",
            "scope": "all",
            "days_seen": 1,
            "articles_seen": 1,
            "last_seen": date,
            "status": "observing",
        })
        obs_store["active"] = obs_store["active"][:60]
        obs_path.write_text(json.dumps(obs_store, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 3. Update weekly/latest.json
    weekly_dir = app_dir / "data" / "learning" / "weekly"
    weekly_dir.mkdir(parents=True, exist_ok=True)
    latest_path = weekly_dir / "latest.json"
    weekly: dict[str, Any] = {}
    if latest_path.is_file():
        try:
            weekly = json.loads(latest_path.read_text(encoding="utf-8-sig"))
        except Exception:
            weekly = {}
    if weekly.get("week_id") != iso_week:
        monday = (now_cn - timedelta(days=now_cn.weekday())).strftime("%Y-%m-%d")
        sunday = (now_cn + timedelta(days=6 - now_cn.weekday())).strftime("%Y-%m-%d")
        weekly = {
            "schema_version": 3,
            "week_id": iso_week,
            "generated_at": now_cn.isoformat(timespec="seconds"),
            "range": {"start": monday, "end": sunday},
            "summary": {
                "ready_for_review": 0,
                "conflicts": 0,
                "dictionary_candidates": 0,
                "observing": 0,
                "confirmed_this_week": 0,
                "archived_this_week": 0,
                "web_finalized_articles": 0,
            },
            "decisions": [],
            "conflicts": [],
            "observations": [],
            "confirmed_changes": [],
            "dictionary_candidates": [],
        }
    weekly["generated_at"] = now_cn.isoformat(timespec="seconds")
    obs = [o for o in (weekly.get("observations") or []) if o.get("source_key") != f"{date}:{article_id}"]
    if diffs:
        sample = diffs[0]
        obs.insert(0, {
            "id": f"web-polish-{date}-{article_id}",
            "source_key": f"{date}:{article_id}",
            "title": f"润色样本：{final_title or orig_title}",
            "summary": f"共修改 {len(diffs)} 处（首处变更：{sample.get('before', '')[:45]} → {sample.get('after', '')[:45]}）",
            "date": date,
            "article_id": article_id,
            "changed_count": len(diffs),
            "recorded_at": now_cn.isoformat(timespec="seconds"),
        })
    weekly["observations"] = obs[:50]
    summary = weekly.setdefault("summary", {})
    summary["observing"] = len(obs_store["active"])
    summary["web_finalized_articles"] = sum(1 for o in weekly["observations"] if str(o.get("id", "")).startswith("web-polish-"))
    latest_path.write_text(json.dumps(weekly, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "recorded": True,
        "week_id": iso_week,
        "changed_count": len(diffs),
        "daily_path": f"data/learning/daily/{date}.json",
    }


def _validate_article_id(article_id: int) -> int:
    if not isinstance(article_id, int) or article_id < 1 or article_id > 9999:
        raise HTTPException(status_code=400, detail="Invalid article_id")
    return article_id


def _write_json_atomic(path: Path, data: Any, core: Any) -> None:
    content = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    core.write_local_file(path, content)


def _rescue_source_impl(date: str, article_id: int, payload: SourceRescueRequest, core: Any) -> dict[str, Any]:
    clean_date = core.validate_article_date(date)
    aid = _validate_article_id(article_id)
    day_dir = core.APP_DIR / "data" / clean_date
    idx_path = day_dir / "index.json"
    if not idx_path.is_file():
        raise HTTPException(status_code=404, detail="Date index not found")

    if payload.mode == "retry":
        py_bin = "/srv/ign-daily-venv/bin/python"
        if not Path(py_bin).exists():
            py_bin = sys.executable
        proc = subprocess.run(
            [py_bin, str(core.APP_DIR / "scripts" / "article_cache.py"), clean_date, "--id", str(aid), "--force", "--limit", "1"],
            cwd=str(core.APP_DIR),
            capture_output=True,
            text=True,
            timeout=45,
        )
        src_path = day_dir / "sources" / f"{aid:02d}.json"
        if not src_path.is_file():
            raise HTTPException(
                status_code=502,
                detail="自动重抓仍未获取到正文（可能已滚出 IGN FeedBurner 窗口），请切换到“手动粘贴原文”急救。",
            )
        src = core.read_json(src_path, {})
        return {"ok": True, "mode": "retry", "source": src, "stdout": proc.stdout[-400:]}

    raw_body = payload.body_en.replace("\r\n", "\n").strip()
    if len(raw_body) < 80:
        raise HTTPException(status_code=400, detail="请粘贴完整的英文正文（至少 80 个字符）")
    paragraphs = [p.strip() for p in re.split(r"\n{1,}", raw_body) if len(p.strip()) >= 15]
    if not paragraphs:
        paragraphs = [raw_body]

    with core.runtime_write_lock():
        index = core.read_json(idx_path, {"articles": []})
        art = next((a for a in index.get("articles", []) if int(a.get("id", 0) or 0) == aid), None)
        if not art:
            raise HTTPException(status_code=404, detail="Article not found in date index")
        cover = payload.cover_image.strip()
        if cover and not cover.startswith("https://"):
            raise HTTPException(status_code=400, detail="Cover image must be an https:// URL")
        images = [u.strip() for u in payload.images if isinstance(u, str) and u.strip().startswith("https://")]
        if cover and cover not in images:
            images.insert(0, cover)
        source_obj = {
            "id": aid,
            "url": art.get("url", ""),
            "title_en": payload.title_en.strip() or art.get("en_title", ""),
            "summary_en": "",
            "body_en": "\n\n".join(paragraphs),
            "paragraphs_en": paragraphs,
            "cover_image": cover or art.get("cover_image") or "",
            "images": images or art.get("images") or ([cover] if cover else []),
            "publish_time_cn": art.get("publish_time_cn") or art.get("pub_date") or "",
            "fetched_at": datetime.now(CST).isoformat(timespec="seconds"),
            "extractor_version": "manual_rescue_v1",
        }
        src_path = day_dir / "sources" / f"{aid:02d}.json"
        src_path.parent.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(src_path, source_obj, core)
        if source_obj["cover_image"]:
            art["cover_image"] = source_obj["cover_image"]
        if source_obj["images"]:
            art["images"] = source_obj["images"]
        art["source_status"] = "cached"
        art["source_fetched_at"] = source_obj["fetched_at"]
        art.pop("source_error", None)
        art.pop("source_retry_after", None)
        _write_json_atomic(idx_path, index, core)

    return {"ok": True, "mode": "manual", "source": source_obj}


def _update_triage_impl(date: str, article_id: int, payload: TriageUpdateRequest, core: Any) -> dict[str, Any]:
    clean_date = core.validate_article_date(date)
    aid = _validate_article_id(article_id)
    idx_path = core.APP_DIR / "data" / clean_date / "index.json"
    if not idx_path.is_file():
        raise HTTPException(status_code=404, detail="Date index not found")
    with core.runtime_write_lock():
        index = core.read_json(idx_path, {"articles": []})
        art = next((a for a in index.get("articles", []) if int(a.get("id", 0) or 0) == aid), None)
        if not art:
            raise HTTPException(status_code=404, detail="Article not found")
        if payload.priority is not None:
            art["triage_priority"] = payload.priority
        if payload.topic_cluster is not None:
            art["topic_cluster"] = payload.topic_cluster.strip()
        if payload.angle is not None:
            art["editorial_angle"] = payload.angle.strip()
        if payload.tags is not None:
            art["triage_tags"] = [str(t).strip()[:32] for t in payload.tags if str(t).strip()][:8]
        art["triage_updated_at"] = datetime.now(CST).isoformat(timespec="seconds")
        _write_json_atomic(idx_path, index, core)
    return {"ok": True, "article": art}


def _ops_health_impl(core: Any) -> dict[str, Any]:
    now_cn = datetime.now(CST)
    today_0800 = now_cn.replace(hour=8, minute=0, second=0, microsecond=0)
    news_date = now_cn.strftime("%Y-%m-%d") if now_cn < today_0800 else (now_cn + timedelta(days=1)).strftime("%Y-%m-%d")
    day_dir = core.APP_DIR / "data" / news_date
    if not (day_dir / "index.json").is_file():
        dated = sorted(p.name for p in (core.APP_DIR / "data").glob("20??-??-??") if (p / "index.json").is_file())
        news_date = dated[-1] if dated else news_date
        day_dir = core.APP_DIR / "data" / news_date

    arts = core.read_json(day_dir / "index.json", {}).get("articles", []) if (day_dir / "index.json").is_file() else []
    total = len(arts)
    sources_ok = sum(1 for a in arts if str(a.get("id", "")).isdigit() and (day_dir / "sources" / f"{int(a['id']):02d}.json").is_file())
    covers_ok = sum(1 for a in arts if a.get("cover_image"))
    translated_ok = sum(1 for a in arts if a.get("translation_status") == "done")
    failed_sources = sum(1 for a in arts if a.get("source_status") == "failed")

    disk = shutil.disk_usage(str(core.APP_DIR))
    backup_dir = Path("/srv/ign-daily-backups")
    latest_backup = None
    if backup_dir.is_dir():
        archives = sorted(backup_dir.glob("ign-daily-*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
        if archives:
            st = archives[0].stat()
            latest_backup = {
                "name": archives[0].name,
                "size_mb": round(st.st_size / (1024 * 1024), 2),
                "mtime_cn": datetime.fromtimestamp(st.st_mtime, CST).strftime("%Y-%m-%d %H:%M:%S"),
                "age_hours": round((time.time() - st.st_mtime) / 3600, 1),
            }

    media_dir = core.APP_DIR / "data" / "media_cache"
    media_count = sum(1 for p in media_dir.iterdir() if p.is_file() and not p.name.endswith(".ctype")) if media_dir.is_dir() else 0

    with core.db() as conn:
        active_jobs = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]

    return {
        "ok": True,
        "time_cn": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
        "news_date": news_date,
        "today": {
            "total": total,
            "sources_cached": sources_ok,
            "covers_ready": covers_ok,
            "translated": translated_ok,
            "failed_sources": failed_sources,
        },
        "disk": {
            "total_gb": round(disk.total / (1024**3), 1),
            "free_gb": round(disk.free / (1024**3), 1),
            "used_pct": round((disk.used / disk.total) * 100, 1) if disk.total else 0.0,
        },
        "latest_backup": latest_backup,
        "media_cache_files": media_count,
        "active_jobs": int(active_jobs),
    }


def _learning_exemplars_impl(core: Any, *, kind: str = "all", query: str = "", limit: int = 20) -> dict[str, Any]:
    ex_path = core.APP_DIR / "data" / "learning" / "style-exemplars.json"
    data = core.read_json(ex_path, {}) if ex_path.is_file() else {}
    if not isinstance(data, dict):
        data = {}
    all_titles = data.get("title_exemplars") or []
    all_paras = data.get("paragraph_exemplars") or []
    lim = max(1, min(100, int(limit or 20)))
    q = str(query or "").strip()

    if q:
        titles = _retrieve_exemplars(core.APP_DIR, kind="title", query=q, limit=lim) if kind in ("all", "title") else []
        paras = _retrieve_exemplars(core.APP_DIR, kind="paragraph", query=q, limit=lim) if kind in ("all", "paragraph") else []
    else:
        titles = all_titles[:lim] if kind in ("all", "title") else []
        paras = all_paras[:lim] if kind in ("all", "paragraph") else []

    return {
        "ok": True,
        "updated_at": data.get("updated_at") or "",
        "counts": {
            "title": len(all_titles),
            "paragraph": len(all_paras),
        },
        "title_exemplars": titles,
        "paragraph_exemplars": paras,
    }


def _apply_learning_decision_impl(payload: LearningDecisionRequest, username: str, core: Any) -> dict[str, Any]:
    now_cn = datetime.now(CST)
    now_iso = now_cn.isoformat(timespec="seconds")
    learning_dir = core.APP_DIR / "data" / "learning"
    weekly_dir = learning_dir / "weekly"
    rules_path = learning_dir / "active-rules.json"
    obs_path = learning_dir / "observations.json"
    latest_path = weekly_dir / "latest.json"

    rule_id = str(payload.rule_id).strip()
    decision = str(payload.decision).strip()
    note = str(payload.note or "").strip()

    with core.runtime_write_lock():
        rules_data = core.read_json(rules_path, {"version": 2, "rules": [], "archived": []})
        if not isinstance(rules_data, dict):
            rules_data = {"version": 2, "rules": [], "archived": []}
        active_rules = list(rules_data.get("rules") or [])
        archived_rules = list(rules_data.get("archived") or [])

        obs_data = core.read_json(obs_path, {"active": [], "archived": []})
        if not isinstance(obs_data, dict):
            obs_data = {"active": [], "archived": []}
        obs_active = list(obs_data.get("active") or [])
        obs_archived = list(obs_data.get("archived") or [])

        weekly = core.read_json(latest_path, {})
        if not isinstance(weekly, dict):
            weekly = {}
        week_id = str(payload.week_id or weekly.get("week_id") or now_cn.strftime("%Y-W%W"))

        # Find source item across weekly decisions/conflicts, observations, or active rules
        decisions_list = list(weekly.get("decisions") or [])
        conflicts_list = list(weekly.get("conflicts") or [])
        weekly_obs = list(weekly.get("observations") or [])
        confirmed_list = list(weekly.get("confirmed_changes") or [])

        source_item: dict[str, Any] | None = None
        for bucket in (decisions_list, conflicts_list, obs_active, weekly_obs, active_rules):
            for item in bucket:
                if isinstance(item, dict) and str(item.get("id") or "") == rule_id:
                    source_item = dict(item)
                    break
            if source_item:
                break

        # Persist feedback log for compatibility
        fb_path = weekly_dir / f"{week_id}_feedback.json"
        fb_data = core.read_json(fb_path, {"week_id": week_id, "updated_at": now_iso, "decisions": {}})
        if not isinstance(fb_data, dict):
            fb_data = {"week_id": week_id, "updated_at": now_iso, "decisions": {}}
        fb_map = fb_data.setdefault("decisions", {})
        if isinstance(fb_map, dict):
            fb_map[rule_id] = {
                "decision": decision,
                "note": note,
                "updated_at": now_iso,
                "updated_by": username,
            }
        fb_data["updated_at"] = now_iso
        _write_json_atomic(fb_path, fb_data, core)

        # Apply state transition immediately
        if decision in ("accept", "limit"):
            rule_text = note if (decision == "limit" and note) else str(
                (source_item or {}).get("rule")
                or (source_item or {}).get("summary")
                or (source_item or {}).get("title")
                or rule_id
            )
            rule_title = str((source_item or {}).get("title") or rule_text[:48])
            updated_existing = False
            for r in active_rules:
                if isinstance(r, dict) and str(r.get("id") or "") == rule_id:
                    r["rule"] = rule_text
                    r["title"] = rule_title
                    r["status"] = "active"
                    if note:
                        r["scope_note"] = note
                    r["updated_at"] = now_iso
                    r["approved_by"] = username
                    updated_existing = True
                    break
            if not updated_existing:
                new_rule = {
                    "id": rule_id,
                    "title": rule_title,
                    "rule": rule_text,
                    "category": str((source_item or {}).get("category") or "style"),
                    "scope": str((source_item or {}).get("scope") or "all"),
                    "status": "active",
                    "approved_at": now_iso,
                    "approved_by": username,
                }
                if note:
                    new_rule["scope_note"] = note
                active_rules.insert(0, new_rule)
            decisions_list = [x for x in decisions_list if str(x.get("id") or "") != rule_id]
            conflicts_list = [x for x in conflicts_list if str(x.get("id") or "") != rule_id]
            obs_active = [x for x in obs_active if str(x.get("id") or "") != rule_id]
            confirmed_list.insert(0, {
                "id": rule_id,
                "title": rule_title,
                "rule": rule_text,
                "decision": decision,
                "note": note,
                "decided_by": username,
                "decided_at": now_iso,
            })
        elif decision in ("reject", "archive"):
            decisions_list = [x for x in decisions_list if str(x.get("id") or "") != rule_id]
            conflicts_list = [x for x in conflicts_list if str(x.get("id") or "") != rule_id]
            kept_obs = []
            for x in obs_active:
                if str(x.get("id") or "") == rule_id:
                    x = dict(x)
                    x["status"] = "archived"
                    x["archived_at"] = now_iso
                    obs_archived.insert(0, x)
                else:
                    kept_obs.append(x)
            obs_active = kept_obs
            kept_rules = []
            for r in active_rules:
                if str(r.get("id") or "") == rule_id:
                    r = dict(r)
                    r["status"] = "archived"
                    r["archived_at"] = now_iso
                    r["archived_by"] = username
                    if note:
                        r["archive_note"] = note
                    archived_rules.insert(0, r)
                else:
                    kept_rules.append(r)
            active_rules = kept_rules
        elif decision == "observe":
            decisions_list = [x for x in decisions_list if str(x.get("id") or "") != rule_id]
            if source_item and not any(str(x.get("id") or "") == rule_id for x in obs_active):
                obs_item = dict(source_item)
                obs_item["status"] = "observing"
                if note:
                    obs_item["note"] = note
                obs_active.insert(0, obs_item)

        rules_data["updated_at"] = now_iso
        rules_data["rules"] = active_rules
        rules_data["archived"] = archived_rules[:100]
        _write_json_atomic(rules_path, rules_data, core)

        obs_data["updated_at"] = now_iso
        obs_data["active"] = obs_active[:80]
        obs_data["archived"] = obs_archived[:120]
        _write_json_atomic(obs_path, obs_data, core)

        if weekly:
            weekly["generated_at"] = now_iso
            weekly["decisions"] = decisions_list
            weekly["conflicts"] = conflicts_list
            weekly["confirmed_changes"] = confirmed_list[:50]
            summary = weekly.setdefault("summary", {})
            summary["ready_for_review"] = len(decisions_list)
            summary["conflicts"] = len(conflicts_list)
            summary["observing"] = len(obs_active)
            summary["confirmed_this_week"] = len(confirmed_list)
            summary["archived_this_week"] = len(archived_rules)
            _write_json_atomic(latest_path, weekly, core)

    return {
        "ok": True,
        "week_id": week_id,
        "rule_id": rule_id,
        "decision": decision,
        "active_rules_count": len(active_rules),
        "observing_count": len(obs_active),
    }


def _run_learning_refresh_impl(core: Any) -> dict[str, Any]:
    """Deterministic zero-LLM refresh of style exemplars, pending dict sync, and weekly summary."""
    now_cn = datetime.now(CST)
    now_iso = now_cn.isoformat(timespec="seconds")
    iso_week = now_cn.strftime("%Y-W%W")
    app_dir = core.APP_DIR
    data_dir = app_dir / "data"
    learning_dir = data_dir / "learning"
    weekly_dir = learning_dir / "weekly"
    ex_path = learning_dir / "style-exemplars.json"
    rules_path = learning_dir / "active-rules.json"
    obs_path = learning_dir / "observations.json"
    cand_path = data_dir / "dict_candidates.json"
    latest_path = weekly_dir / "latest.json"

    scanned_polished = 0
    with core.runtime_write_lock():
        ex_data = core.read_json(ex_path, {}) if ex_path.is_file() else {}
        if not isinstance(ex_data, dict):
            ex_data = {}
        t_map: dict[tuple[str, int], dict[str, Any]] = {}
        for item in ex_data.get("title_exemplars") or []:
            if isinstance(item, dict) and item.get("date") and item.get("article_id"):
                t_map[(str(item["date"]), int(item["article_id"]))] = item
        p_map: dict[tuple[str, int, str], dict[str, Any]] = {}
        for item in ex_data.get("paragraph_exemplars") or []:
            if isinstance(item, dict) and item.get("date") and item.get("article_id"):
                p_map[(str(item["date"]), int(item["article_id"]), str(item.get("before") or "")[:40])] = item

        dated_dirs = sorted(
            (p for p in data_dir.glob("20??-??-??") if (p / "polished").is_dir()),
            key=lambda p: p.name,
            reverse=True,
        )[:60]

        for day_dir in dated_dirs:
            date_str = day_dir.name
            for pol_file in sorted((day_dir / "polished").glob("*.json")):
                stem = pol_file.stem
                if stem.startswith("_"):
                    continue
                m_aid = re.match(r"^(\d+)", stem)
                if not m_aid:
                    continue
                aid = int(m_aid.group(1))
                trans_file = day_dir / "translations" / f"{aid:02d}.json"
                if not trans_file.is_file():
                    continue
                pol = core.read_json(pol_file, {})
                trans = core.read_json(trans_file, {})
                if not isinstance(pol, dict) or not isinstance(trans, dict):
                    continue
                scanned_polished += 1
                orig_title = str(trans.get("cn_title") or "").strip()
                final_title = str(pol.get("title") or "").strip()
                final_sub = str(pol.get("subtitle") or "").strip()
                if final_title and (final_sub or (orig_title and final_title != orig_title)):
                    t_map.setdefault((date_str, aid), {
                        "date": date_str,
                        "article_id": aid,
                        "category": str(trans.get("category") or "游戏新闻"),
                        "en_title": str(trans.get("en_title") or ""),
                        "ai_title": orig_title,
                        "user_title": final_title,
                        "user_subtitle": final_sub,
                    })
                orig_paras = [str(p.get("cn") or "").strip() for p in (trans.get("paragraphs") or []) if isinstance(p, dict)]
                en_paras = [str(p.get("en") or "").strip() for p in (trans.get("paragraphs") or []) if isinstance(p, dict)]
                final_paras = [ln.strip() for ln in str(pol.get("body") or "").replace("\r\n", "\n").split("\n") if ln.strip()]
                for idx in range(min(len(orig_paras), len(final_paras))):
                    a_p, u_p = orig_paras[idx], final_paras[idx]
                    if a_p == u_p or len(a_p) < 25 or len(u_p) < 25:
                        continue
                    ratio = difflib.SequenceMatcher(None, a_p, u_p).ratio()
                    if 0.42 <= ratio <= 0.90:
                        key = (date_str, aid, a_p[:40])
                        p_map.setdefault(key, {
                            "date": date_str,
                            "article_id": aid,
                            "category": str(trans.get("category") or "游戏新闻"),
                            "en": en_paras[idx][:600] if idx < len(en_paras) else "",
                            "before": a_p,
                            "after": u_p,
                            "similarity": round(ratio, 3),
                        })

        t_list = sorted(t_map.values(), key=lambda x: (str(x.get("date") or ""), int(x.get("article_id") or 0)), reverse=True)[:250]
        p_list = sorted(p_map.values(), key=lambda x: (str(x.get("date") or ""), int(x.get("article_id") or 0)), reverse=True)[:400]
        ex_out = {
            "schema_version": 1,
            "updated_at": now_iso,
            "source": "google_docs_and_web_polish",
            "stats": {"title_exemplars": len(t_list), "paragraph_exemplars": len(p_list)},
            "title_exemplars": t_list,
            "paragraph_exemplars": p_list,
        }
        _write_json_atomic(ex_path, ex_out, core)

        rules_data = core.read_json(rules_path, {"rules": []}) if rules_path.is_file() else {"rules": []}
        obs_data = core.read_json(obs_path, {"active": []}) if obs_path.is_file() else {"active": []}
        cand_data = core.read_json(cand_path, {"candidates": []}) if cand_path.is_file() else {"candidates": []}
        pending_cands = [
            c for c in (cand_data.get("candidates") or [])
            if isinstance(c, dict) and c.get("status") == "pending"
        ]

        weekly = core.read_json(latest_path, {}) if latest_path.is_file() else {}
        if not isinstance(weekly, dict) or not weekly:
            monday = (now_cn - timedelta(days=now_cn.weekday())).strftime("%Y-%m-%d")
            sunday = (now_cn + timedelta(days=6 - now_cn.weekday())).strftime("%Y-%m-%d")
            weekly = {
                "schema_version": 3,
                "week_id": iso_week,
                "range": {"start": monday, "end": sunday},
                "decisions": [],
                "conflicts": [],
                "observations": [],
                "confirmed_changes": [],
            }
        weekly["week_id"] = weekly.get("week_id") or iso_week
        weekly["generated_at"] = now_iso
        weekly["dictionary_candidates"] = [
            {
                "id": c.get("id", ""),
                "en": c.get("en", ""),
                "cn": c.get("cn", ""),
                "category": c.get("category", "terms"),
                "note": c.get("note", ""),
                "submitted_by": c.get("submitted_by", ""),
                "created_at": c.get("created_at", ""),
            }
            for c in pending_cands[:40]
        ]
        summary = weekly.setdefault("summary", {})
        summary["ready_for_review"] = len(weekly.get("decisions") or [])
        summary["conflicts"] = len(weekly.get("conflicts") or [])
        summary["dictionary_candidates"] = len(pending_cands)
        summary["observing"] = len(obs_data.get("active") or [])
        summary["active_rules"] = len(rules_data.get("rules") or [])
        summary["title_exemplars"] = len(t_list)
        summary["paragraph_exemplars"] = len(p_list)
        _write_json_atomic(latest_path, weekly, core)

    return {
        "ok": True,
        "refreshed_at": now_iso,
        "scanned_polished": scanned_polished,
        "title_exemplars": len(t_list),
        "paragraph_exemplars": len(p_list),
        "pending_dict_candidates": len(pending_cands),
        "active_rules": len(rules_data.get("rules") or []),
    }


def _import_polished_article_impl(
    date: str,
    article_id: int,
    title: str,
    subtitle: str,
    body: str,
    source: str,
    username: str,
    core: Any,
) -> dict[str, Any]:
    """Import a finalized/polished article (e.g. from Hermes + Google Docs MCP) and feed learning loop."""
    clean_date = core.validate_article_date(date)
    aid = _validate_article_id(article_id)
    day_dir = core.APP_DIR / "data" / clean_date
    trans_path = day_dir / "translations" / f"{aid:02d}.json"
    idx_path = day_dir / "index.json"
    orig_trans = core.read_json(trans_path, {}) if trans_path.is_file() else {}
    url = str(orig_trans.get("url") or "")
    if not url and idx_path.is_file():
        idx = core.read_json(idx_path, {})
        for a in idx.get("articles") or []:
            if int(a.get("id", 0) or 0) == aid:
                url = str(a.get("url") or "")
                break
    if not url:
        raise HTTPException(status_code=404, detail=f"Article {clean_date} #{aid} not found")

    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    pol_path = day_dir / "polished" / f"{aid:02d}.json"
    draft = {
        "id": aid,
        "date": clean_date,
        "url": url,
        "title": title.strip() or str(orig_trans.get("cn_title") or ""),
        "subtitle": subtitle.strip(),
        "summary": str(orig_trans.get("summary") or ""),
        "body": body.replace("\r\n", "\n").strip(),
        "source": source.strip() or "hermes_import",
        "updated_at": now_iso,
        "updated_by": username,
        "revision": hashlib.sha1(f"{now_iso}:{title}:{body[:200]}".encode("utf-8")).hexdigest()[:12],
    }
    with core.runtime_write_lock():
        pol_path.parent.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(pol_path, draft, core)
        learning = _record_polish_learning_diff(
            core.APP_DIR,
            clean_date,
            aid,
            url,
            orig_trans,
            draft,
            username,
        )
    return {"ok": True, "date": clean_date, "article_id": aid, "draft": draft, "learning": learning}


def register_workbench_pro_routes(app: FastAPI, core: Any) -> None:
    """Attach pro workbench endpoints onto the main FastAPI application."""

    @app.get("/media/proxy")
    def media_proxy(url: str = Query(..., min_length=10, max_length=2000)) -> Response:
        target, ctype = fetch_and_cache_media(core.APP_DIR, url)
        return FileResponse(
            path=str(target),
            media_type=ctype,
            headers={
                "Cache-Control": "public, max-age=604800, immutable",
                "X-Media-Cache": "hit",
            },
        )

    @app.get("/articles/{date}/{article_id}/media.zip")
    def download_article_media_zip(
        date: str,
        article_id: int,
        user=Depends(core.current_user),
    ) -> Response:
        clean_date = core.validate_article_date(date)
        aid = _validate_article_id(article_id)
        day_dir = core.APP_DIR / "data" / clean_date
        trans_path = day_dir / "translations" / f"{aid:02d}.json"
        src_path = day_dir / "sources" / f"{aid:02d}.json"
        idx_path = day_dir / "index.json"

        raw_urls: list[str] = []
        title = f"article-{aid:02d}"
        if trans_path.is_file():
            t = core.read_json(trans_path, {})
            title = str(t.get("cn_title") or t.get("en_title") or title)
            if t.get("cover"):
                raw_urls.append(str(t["cover"]))
            if t.get("cover_image"):
                raw_urls.append(str(t["cover_image"]))
            for img in t.get("images") or []:
                u = img.get("url") if isinstance(img, dict) else img
                if isinstance(u, str):
                    raw_urls.append(u)
        if src_path.is_file():
            s = core.read_json(src_path, {})
            if s.get("cover_image"):
                raw_urls.append(str(s["cover_image"]))
            for u in s.get("images") or []:
                if isinstance(u, str):
                    raw_urls.append(u)
        if not raw_urls and idx_path.is_file():
            idx = core.read_json(idx_path, {})
            for a in idx.get("articles") or []:
                if int(a.get("id", 0) or 0) == aid:
                    if a.get("cover_image"):
                        raw_urls.append(str(a["cover_image"]))
                    for u in a.get("images") or []:
                        if isinstance(u, str):
                            raw_urls.append(u)
                    break

        deduped: list[str] = []
        seen_base: set[str] = set()
        for u in raw_urls:
            u = u.strip()
            if not is_allowed_media_url(u):
                continue
            base = u.split("?", 1)[0]
            if base in seen_base:
                continue
            seen_base.add(base)
            deduped.append(u)

        if not deduped:
            raise HTTPException(status_code=404, detail="No downloadable IGN images found for this article")

        buf = io.BytesIO()
        added = 0
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
            for i, img_url in enumerate(deduped[:20], 1):
                try:
                    cached_path, _ = fetch_and_cache_media(core.APP_DIR, img_url)
                    ext = cached_path.suffix or ".jpg"
                    zf.write(cached_path, arcname=f"{clean_date}_{aid:02d}_{i:02d}{ext}")
                    added += 1
                except HTTPException:
                    continue
        if added == 0:
            raise HTTPException(status_code=502, detail="Could not fetch any images from upstream")

        safe_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", title)[:36].strip("_") or f"article_{aid:02d}"
        filename = f"{clean_date}_{aid:02d}_{safe_slug}_images.zip"
        return Response(
            content=buf.getvalue(),
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/jobs/stream")
    async def stream_jobs(
        request: Request,
        kind: str | None = Query(default="translation"),
        limit: int = Query(default=10, ge=1, le=50),
        user=Depends(core.current_user),
    ) -> StreamingResponse:
        async def event_gen():
            last_sig = ""
            ticks = 0
            while True:
                if await request.is_disconnected():
                    break
                try:
                    with core.db() as conn:
                        if kind:
                            rows = conn.execute(
                                "SELECT * FROM jobs WHERE kind = ? ORDER BY created_at DESC LIMIT ?",
                                (kind, limit),
                            ).fetchall()
                        else:
                            rows = conn.execute(
                                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
                                (limit,),
                            ).fetchall()
                    jobs = [core.serialize_job(r) for r in rows]
                    payload = json.dumps({"ok": True, "jobs": jobs, "time_cn": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")}, ensure_ascii=False)
                    sig = hashlib.sha1(payload.encode("utf-8")).hexdigest()
                    if sig != last_sig:
                        last_sig = sig
                        yield f"event: jobs\ndata: {payload}\n\n"
                    elif ticks % 7 == 0:
                        yield f": heartbeat {int(time.time())}\n\n"
                except Exception as exc:
                    yield f"event: error\ndata: {json.dumps({'error': str(exc)})}\n\n"
                ticks += 1
                await asyncio.sleep(2.0)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/articles/{date}/{article_id}/source")
    def rescue_article_source(
        date: str,
        article_id: int,
        payload: SourceRescueRequest,
        user=Depends(core.current_user),
    ) -> dict[str, Any]:
        return _rescue_source_impl(date, article_id, payload, core)

    @app.post("/articles/{date}/{article_id}/triage")
    def update_article_triage(
        date: str,
        article_id: int,
        payload: TriageUpdateRequest,
        user=Depends(core.current_user),
    ) -> dict[str, Any]:
        return _update_triage_impl(date, article_id, payload, core)

    @app.post("/articles/{date}/{article_id}/rewrite-paragraph")
    def rewrite_paragraph(
        date: str,
        article_id: int,
        payload: ParagraphRewriteRequest,
        user=Depends(core.current_user),
    ) -> dict[str, Any]:
        core.validate_article_date(date)
        _validate_article_id(article_id)
        base_url, model, api_key, thinking = _resolve_translator_config(core.APP_DIR, role="fulltext")

        style_map = {
            "natural": "更符合中文游戏媒体阅读习惯、自然流畅、去翻译腔，同时严格保留全部事实与引语归属。",
            "concise": "信息密度更高、语句更紧凑利落，适合移动端和公众号快读，但不得删减任何关键事实、数字或限定条件。",
            "faithful": "逐句紧贴英文原意与逻辑结构，核对人名/作品名/数字/单位，确保零歧义、零漏译。",
            "headline": "更具资讯看点与可读性，像资深游戏编辑润色后的定稿语气。",
        }
        style_hint = style_map.get(payload.style, style_map["natural"])
        extra = f"\n编辑补充要求：{payload.instruction.strip()}" if payload.instruction.strip() else ""

        # Layer 4 zero-bloat few-shot retrieval: only top 3 similar real user rewrites
        exemplars = _retrieve_exemplars(core.APP_DIR, kind="paragraph", query=f"{payload.en} {payload.cn}", limit=3)
        exemplar_block = "\n".join(
            f"- 初译：{ex.get('before', '')}\n  编辑终稿：{ex.get('after', '')}"
            for ex in exemplars
        ) if exemplars else "（暂无历史示范，保持自然利落的中文游戏媒体口吻）"

        dict_hits = _match_dict_terms_for_text(core.APP_DIR, payload.en)
        dict_block = "\n".join(f"- {en} -> {cn}" for en, cn in dict_hits) if dict_hits else "（无特定命中）"

        system_prompt = (
            "你是 IGN Daily 的资深中文编辑润色助手。"
            "参考编辑本人的真实润色示范（语感、节奏、去翻译腔）与本段命中的正式词库。"
            "输出严格 JSON：{\"candidates\": [{\"label\": \"版本标签\", \"cn\": \"润色后的完整中文段落\", \"note\": \"简短改动说明\"}]}，"
            "提供 3 个不同侧重的候选改写，严禁遗漏原文事实、数字或引语。"
        )
        user_prompt = (
            f"### 编辑真实润色示范（Few-Shot）\n{exemplar_block}\n\n"
            f"### 本段命中的正式词库\n{dict_block}\n\n"
            f"### 润色目标\n{style_hint}{extra}\n\n"
            f"### 英文原文（第 {payload.paragraph_index + 1} 段）\n{payload.en}\n\n"
            f"### 当前中文译文\n{payload.cn or '（暂无）'}\n\n"
            "请返回 JSON 格式的 3 个润色候选。"
        )
        raw = _call_chat_completions(base_url, model, api_key, [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ], thinking=thinking)
        candidates = _parse_rewrite_candidates(raw)
        return {"ok": True, "model": model, "exemplars_used": len(exemplars), "candidates": candidates}

    @app.post("/articles/{date}/{article_id}/suggest-title")
    def suggest_title_and_subtitle(
        date: str,
        article_id: int,
        payload: SuggestTitleRequest,
        user=Depends(core.current_user),
    ) -> dict[str, Any]:
        core.validate_article_date(date)
        _validate_article_id(article_id)
        base_url, model, api_key, thinking = _resolve_translator_config(core.APP_DIR, role="title")
        exemplars = _retrieve_exemplars(
            core.APP_DIR,
            kind="title",
            query=f"{payload.en_title} {payload.cn_title} {payload.category}",
            limit=6,
        )
        ex_block = "\n".join(
            f"- 忠实首译：{ex.get('ai_title', '')}\n  编辑终稿标题：{ex.get('user_title', '')} | 副标题：{ex.get('user_subtitle', '')}"
            for ex in exemplars
        ) if exemplars else "（保持简洁有网感的中文游戏资讯标题 + 2~10字神来之笔副标题）"

        system_prompt = (
            "你是 IGN Daily 的资深中文编辑，擅长把直译标题改写得精炼有网感，并配一句 2~12 字的灵魂短副标题（钩子/吐槽/点睛，不复述标题、不捏造事实）。"
            "输出严格 JSON：{\"options\": [{\"title\": \"中文标题\", \"subtitle\": \"简短副标题\", \"note\": \"思路\"}]}，共给 3 组方案。"
        )
        user_prompt = (
            f"### 编辑本人近期标题与副标题真实示范\n{ex_block}\n\n"
            f"### 当前稿件\n英文标题：{payload.en_title}\n忠实首译：{payload.cn_title}\n摘要：{payload.summary[:600]}\n\n"
            "请按编辑风格给出 3 组标题+副标题方案（JSON）。"
        )
        raw = _call_chat_completions(base_url, model, api_key, [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ], thinking=thinking)
        text = raw.strip()
        m = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", text, re.S)
        if m:
            text = m.group(1)
        options: list[dict[str, str]] = []
        try:
            parsed = json.loads(text)
            rows = parsed.get("options") if isinstance(parsed, dict) else parsed
            if isinstance(rows, list):
                for row in rows[:3]:
                    if isinstance(row, dict) and str(row.get("title") or "").strip():
                        options.append({
                            "title": str(row.get("title") or "").strip(),
                            "subtitle": str(row.get("subtitle") or "").strip(),
                            "note": str(row.get("note") or "").strip(),
                        })
        except Exception:
            pass
        return {"ok": True, "model": model, "exemplars_used": len(exemplars), "options": options}

    @app.delete("/dict/terms")
    def delete_dict_term(
        payload: DictTermDeleteRequest,
        user=Depends(core.current_user),
    ) -> dict[str, Any]:
        dict_path = core.APP_DIR / "data" / "dict.json"
        with core.runtime_write_lock():
            d = core.read_json(dict_path, {})
            cat_map = d.get(payload.category)
            if not isinstance(cat_map, dict) or payload.en not in cat_map:
                raise HTTPException(status_code=404, detail="Term not found in dictionary")
            removed = cat_map.pop(payload.en)
            meta = d.setdefault("_meta", {})
            if isinstance(meta, dict):
                meta["last_updated"] = datetime.now(CST).strftime("%Y-%m-%d")
            _write_json_atomic(dict_path, d, core)
        return {"ok": True, "deleted": {"category": payload.category, "en": payload.en, "previous": removed}}

    @app.post("/dict/candidates/batch")
    def batch_review_dict_candidates(
        payload: DictCandidateBatchRequest,
        user=Depends(core.current_user),
    ) -> dict[str, Any]:
        cand_path = core.APP_DIR / "data" / "dict_candidates.json"
        dict_path = core.APP_DIR / "data" / "dict.json"
        id_set = set(payload.ids)
        now_iso = datetime.now(timezone.utc).isoformat()
        processed = 0
        with core.runtime_write_lock():
            store = core.read_json(cand_path, {"version": 1, "candidates": []})
            cands = store.get("candidates") if isinstance(store, dict) else []
            d = core.read_json(dict_path, {})
            for item in cands:
                if not isinstance(item, dict) or item.get("id") not in id_set or item.get("status") != "pending":
                    continue
                if payload.action == "approve":
                    cat = str(item.get("category") or "terms")
                    if cat not in ("games", "movies_tv", "companies", "people", "media", "terms"):
                        cat = "terms"
                    en = str(item.get("en") or "").strip()
                    cn = str(item.get("cn") or "").strip().strip("《》")
                    if en and cn:
                        d.setdefault(cat, {})[en] = {
                            "cn": cn,
                            "source": "user",
                            "note": str(item.get("note") or ""),
                        }
                    item["status"] = "approved"
                else:
                    item["status"] = "rejected"
                item["reviewed_at"] = now_iso
                item["reviewed_by"] = str(user["username"])
                processed += 1
            if processed:
                store["updated_at"] = now_iso
                _write_json_atomic(cand_path, store, core)
                if payload.action == "approve":
                    meta = d.setdefault("_meta", {})
                    if isinstance(meta, dict):
                        meta["last_updated"] = datetime.now(CST).strftime("%Y-%m-%d")
                    _write_json_atomic(dict_path, d, core)
        return {"ok": True, "action": payload.action, "processed": processed}

    @app.get("/learning/exemplars")
    def get_learning_exemplars(
        kind: str = Query(default="all"),
        q: str = Query(default=""),
        limit: int = Query(default=20, ge=1, le=100),
        user=Depends(core.current_user),
    ) -> dict[str, Any]:
        return _learning_exemplars_impl(core, kind=kind, query=q, limit=limit)

    @app.post("/learning/decisions")
    def apply_learning_decision(
        payload: LearningDecisionRequest,
        user=Depends(core.current_user),
    ) -> dict[str, Any]:
        return _apply_learning_decision_impl(payload, str(user["username"]), core)

    @app.post("/learning/run")
    def run_learning_refresh(user=Depends(core.current_user)) -> dict[str, Any]:
        return _run_learning_refresh_impl(core)

    @app.post("/articles/{date}/{article_id}/finalize")
    def finalize_article_learning(
        date: str,
        article_id: int,
        payload: FinalizeLearningRequest,
        user=Depends(core.current_user),
    ) -> dict[str, Any]:
        clean_date = core.validate_article_date(date)
        aid = _validate_article_id(article_id)
        polish_req = core.PolishWriteRequest(
            url=payload.url,
            expected_revision=payload.expected_revision,
            title=payload.title,
            subtitle=payload.subtitle,
            summary=payload.summary,
            body=payload.body,
        )
        saved = core.put_article_polish(clean_date, aid, polish_req, user)
        trans_path = core.APP_DIR / "data" / clean_date / "translations" / f"{aid:02d}.json"
        orig_trans = core.read_json(trans_path, {}) if trans_path.is_file() else {}
        with core.runtime_write_lock():
            learning = _record_polish_learning_diff(
                core.APP_DIR,
                clean_date,
                aid,
                payload.url,
                orig_trans,
                saved.get("draft") or {},
                str(user["username"]),
            )
        return {"ok": True, "polish": saved, "learning": learning}

    @app.get("/ops/health")
    def ops_health(user=Depends(core.current_user)) -> dict[str, Any]:
        return _ops_health_impl(core)

    @app.get("/models/status")
    def get_models_status(user=Depends(core.current_user)) -> dict[str, Any]:
        import api_provider as ap

        cfg_path = core.APP_DIR / "data" / "automation-config.json"
        cfg = core.read_json(cfg_path, {}) if cfg_path.is_file() else {}
        env_map = _load_merged_env(core.APP_DIR)
        key_slots = []
        for env_name, label in ap.KNOWN_KEY_SLOTS:
            val = str(env_map.get(env_name) or "").strip()
            key_slots.append({
                "env": env_name,
                "label": label,
                "configured": bool(val),
                "preview": ap.mask_api_key(val) if val else "",
            })
        active = {
            "title": ap.resolve_role_config(cfg, role="title"),
            "fulltext": ap.resolve_role_config(cfg, role="fulltext"),
            "nightly": ap.resolve_role_config(cfg, role="nightly"),
        }
        presets = []
        for item in (cfg.get("api_models") or []) if isinstance(cfg, dict) else []:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("model") or "").strip()
            if not model_id:
                continue
            base_url = str(item.get("base_url") or cfg.get("api_base_url") or "https://api.apikey.fan/v1").strip().rstrip("/")
            key_env = str(item.get("api_key_env") or "").strip()
            has_key = bool(ap.resolve_api_key(base_url, model=model_id, key_env=key_env, env_map=env_map))
            presets.append({
                "id": str(item.get("id") or model_id).strip(),
                "label": str(item.get("label") or model_id).strip(),
                "model": model_id,
                "base_url": base_url,
                "api_key_env": key_env,
                "default_thinking": str(item.get("default_thinking") or "disabled").strip(),
                "ready": has_key,
            })
        return {"ok": True, "key_slots": key_slots, "active": active, "presets": presets}

    @app.post("/models/test")
    def test_model_connection(
        payload: ModelTestRequest,
        user=Depends(core.current_user),
    ) -> dict[str, Any]:
        import api_provider as ap

        override = {
            "preset_id": payload.preset_id,
            "model": payload.model,
            "base_url": payload.base_url,
            "api_key_env": payload.api_key_env,
            "thinking": payload.thinking,
        }
        started = time.monotonic()
        cfg_path = core.APP_DIR / "data" / "automation-config.json"
        cfg = core.read_json(cfg_path, {}) if cfg_path.is_file() else {}
        resolved_preview = ap.resolve_role_config(cfg, role="fulltext")
        if payload.preset_id:
            fake_cfg = dict(cfg) if isinstance(cfg, dict) else {}
            fake_cfg["api_fulltext_preset"] = payload.preset_id
            fake_cfg.pop("api_fulltext_model", None)
            fake_cfg.pop("api_fulltext_base_url", None)
            fake_cfg.pop("api_fulltext_key_env", None)
            resolved_preview = ap.resolve_role_config(fake_cfg, role="fulltext")
        for field in ("model", "base_url", "api_key_env", "thinking"):
            val = str(override.get(field) or "").strip()
            if val:
                resolved_preview[field] = val.rstrip("/") if field == "base_url" else val
        try:
            base_url, model, api_key, thinking = _resolve_translator_config(core.APP_DIR, role="fulltext", override=override)
            text, usage = _call_chat_completions_with_meta(
                base_url,
                model,
                api_key,
                [
                    {"role": "system", "content": "Return strict JSON only."},
                    {"role": "user", "content": "Return {\"ok\": true}"},
                ],
                timeout=30.0,
                thinking=thinking,
                max_tokens=512 if ap.is_gemini_model(model) else 256,
            )
            return {
                "ok": True,
                "preset_id": resolved_preview["preset_id"],
                "model": model,
                "base_url": base_url,
                "api_key_env": resolved_preview["api_key_env"],
                "thinking": thinking,
                "latency_ms": int((time.monotonic() - started) * 1000),
                "finish_reason": str(usage.get("_finish_reason") or ""),
                "reply": text[:160],
                "usage": {k: v for k, v in usage.items() if not str(k).startswith("_")},
                "error": "",
            }
        except HTTPException as exc:
            return {
                "ok": False,
                "preset_id": resolved_preview["preset_id"],
                "model": resolved_preview["model"],
                "base_url": resolved_preview["base_url"],
                "api_key_env": resolved_preview["api_key_env"],
                "thinking": resolved_preview["thinking"],
                "latency_ms": int((time.monotonic() - started) * 1000),
                "finish_reason": "",
                "reply": "",
                "usage": {},
                "error": str(exc.detail),
            }
