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


def _resolve_translator_config(app_dir: Path) -> tuple[str, str, str]:
    cfg_path = app_dir / "data" / "automation-config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.is_file() else {}
    env_map = _load_env_map(app_dir)
    base_url = (cfg.get("api_base_url") or os.environ.get("TRANSLATOR_BASE_URL") or env_map.get("TRANSLATOR_BASE_URL") or "https://api.deepseek.com").rstrip("/")
    model = cfg.get("api_fulltext_model") or cfg.get("api_model") or env_map.get("TRANSLATOR_MODEL") or "deepseek-v4-pro"
    low = base_url.lower()
    if "deepseek" in low:
        candidates = ("TRANSLATOR_API_KEY", "DEEPSEEK_API_KEY")
    elif "googleapis.com" in low:
        candidates = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "TRANSLATOR_API_KEY")
    else:
        candidates = ("TRANSLATOR_API_KEY", "DEEPSEEK_API_KEY")
    api_key = ""
    for k in candidates:
        api_key = os.environ.get(k) or env_map.get(k) or ""
        if api_key:
            break
    if not api_key:
        raise HTTPException(status_code=503, detail="Translator API key is not configured on server")
    return base_url, model, api_key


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


def _call_chat_completions(base_url: str, model: str, api_key: str, messages: list[dict[str, str]], timeout: float = 60.0) -> str:
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    body = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.4,
        "max_tokens": 1600,
    }).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "ign-daily-workbench/2.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:200]
        raise HTTPException(status_code=502, detail=f"LLM upstream HTTP {exc.code}: {detail}") from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LLM upstream failed: {type(exc).__name__}") from exc
    choices = payload.get("choices") or []
    if not choices:
        raise HTTPException(status_code=502, detail="LLM returned no choices")
    msg = choices[0].get("message") or {}
    return str(msg.get("content") or "").strip()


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


def _record_polish_learning_diff(app_dir: Path, date: str, article_id: int, url: str, orig_trans: dict[str, Any], polish_draft: dict[str, Any], username: str) -> dict[str, Any]:
    now_cn = datetime.now(CST)
    iso_week = f"{now_cn.isocalendar().year}-W{now_cn.isocalendar().week:02d}"
    orig_paras = [str(p.get("cn") or "").strip() for p in (orig_trans.get("paragraphs") or []) if isinstance(p, dict)]
    en_paras = [str(p.get("en") or "").strip() for p in (orig_trans.get("paragraphs") or []) if isinstance(p, dict)]
    final_paras = [line.strip() for line in str(polish_draft.get("body") or "").replace("\r\n", "\n").split("\n") if line.strip()]

    diffs: list[dict[str, Any]] = []
    orig_title = str(orig_trans.get("cn_title") or "").strip()
    final_title = str(polish_draft.get("title") or "").strip()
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
        "finalized_by": username,
        "finalized_at": now_cn.isoformat(timespec="seconds"),
        "changed_count": len(diffs),
        "diffs": diffs[:40],
    }
    daily_records = [r for r in daily_records if not (r.get("url") == url and r.get("article_id") == article_id)]
    daily_records.append(entry)
    daily_path.write_text(json.dumps(daily_records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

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
    obs = weekly.setdefault("observations", [])
    obs = [o for o in obs if o.get("source_key") != f"{date}:{article_id}"]
    if diffs:
        sample = diffs[0]
        obs.insert(0, {
            "id": f"web-polish-{date}-{article_id}",
            "source_key": f"{date}:{article_id}",
            "title": f"网页润色样本：{final_title or orig_title}",
            "summary": f"共修改 {len(diffs)} 处（首处变更：{sample.get('before', '')[:45]} → {sample.get('after', '')[:45]}）",
            "date": date,
            "article_id": article_id,
            "changed_count": len(diffs),
            "recorded_at": now_cn.isoformat(timespec="seconds"),
        })
    weekly["observations"] = obs[:50]
    summary = weekly.setdefault("summary", {})
    summary["observing"] = len(weekly["observations"])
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
        base_url, model, api_key = _resolve_translator_config(core.APP_DIR)

        style_map = {
            "natural": "更符合中文游戏媒体阅读习惯、自然流畅、去翻译腔，同时严格保留全部事实与引语归属。",
            "concise": "信息密度更高、语句更紧凑利落，适合移动端和公众号快读，但不得删减任何关键事实、数字或限定条件。",
            "faithful": "逐句紧贴英文原意与逻辑结构，核对人名/作品名/数字/单位，确保零歧义、零漏译。",
            "headline": "更具资讯看点与可读性，像资深游戏编辑润色后的定稿语气。",
        }
        style_hint = style_map.get(payload.style, style_map["natural"])
        extra = f"\n编辑补充要求：{payload.instruction.strip()}" if payload.instruction.strip() else ""

        style_profile_path = core.APP_DIR / "STYLE_PROFILE.md"
        style_excerpt = style_profile_path.read_text(encoding="utf-8-sig")[:2400] if style_profile_path.is_file() else ""
        dict_hits = _match_dict_terms_for_text(core.APP_DIR, payload.en)
        dict_block = "\n".join(f"- {en} -> {cn}" for en, cn in dict_hits) if dict_hits else "（无特定命中）"

        system_prompt = (
            "你是 IGN Daily 的资深游戏/影视中文编辑润色助手。"
            "严格遵守用户的中文风格偏好、中文标点规范（如全角标点、仅在必要时使用弯引号）和词库标准译名。"
            "输出严格 JSON：{\"candidates\": [{\"label\": \"版本标签\", \"cn\": \"润色后的完整中文段落\", \"note\": \"简短改动说明\"}]}，"
            "提供 3 个不同侧重的候选改写，严禁遗漏原文事实、数字或引语。"
        )
        user_prompt = (
            f"### 个人风格参考（节选）\n{style_excerpt}\n\n"
            f"### 本段命中的正式词库\n{dict_block}\n\n"
            f"### 润色目标\n{style_hint}{extra}\n\n"
            f"### 英文原文（第 {payload.paragraph_index + 1} 段）\n{payload.en}\n\n"
            f"### 当前中文译文\n{payload.cn or '（暂无）'}\n\n"
            "请返回 JSON 格式的 3 个润色候选。"
        )
        raw = _call_chat_completions(base_url, model, api_key, [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ])
        candidates = _parse_rewrite_candidates(raw)
        return {"ok": True, "model": model, "candidates": candidates}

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
