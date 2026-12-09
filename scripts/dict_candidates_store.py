"""Unified deduplicated store for data/dict_candidates.json.

Bridges automatic discovery (title/fulltext translation, Google Docs polish mining,
and Hermes MCP) with the dict.html review workbench so candidates never sit in silos.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from common_paths import DATA_DIR, dict_path
from dict_matcher import DICT_CATEGORIES
from runtime_write_lock import atomic_json, write_lock

CANDIDATES_PATH = DATA_DIR / "dict_candidates.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return default


def _existing_dict_keys(dpath: Path | None = None) -> dict[str, list[dict[str, str]]]:
    path = dpath or dict_path()
    data = _load_json(path, {})
    by_low: dict[str, list[dict[str, str]]] = {}
    if not isinstance(data, dict):
        return by_low
    for cat, entries in data.items():
        if cat == "_meta" or not isinstance(entries, dict):
            continue
        for en, val in entries.items():
            cn = val.get("cn", "") if isinstance(val, dict) else str(val or "")
            if en and cn:
                by_low.setdefault(en.strip().lower(), []).append({
                    "category": cat,
                    "en": en.strip(),
                    "cn": str(cn).strip(),
                })
    return by_low


def append_dict_candidates(
    items: list[dict[str, Any]],
    *,
    source: str = "api_discovery",
    submitted_by: str = "system",
    candidates_path: Path | None = None,
    dictionary_path: Path | None = None,
    use_lock: bool = True,
) -> dict[str, int]:
    """Append deduplicated new candidates to data/dict_candidates.json.

    Skips terms that already have an identical canonical mapping in dict.json
    or an existing pending candidate for the same (en_lower, cn).
    """
    if not items:
        return {"added": 0, "skipped": 0}

    cpath = candidates_path or CANDIDATES_PATH
    dpath = dictionary_path or dict_path()

    def _run() -> dict[str, int]:
        official = _existing_dict_keys(dpath)
        store = _load_json(cpath, {"version": 1, "candidates": [], "updated_at": _now_iso()})
        if not isinstance(store, dict):
            store = {"version": 1, "candidates": [], "updated_at": _now_iso()}
        candidates = store.get("candidates")
        if not isinstance(candidates, list):
            candidates = []
            store["candidates"] = candidates

        existing_pending = {
            (str(c.get("en") or "").strip().lower(), str(c.get("cn") or "").strip())
            for c in candidates
            if isinstance(c, dict) and c.get("status") == "pending"
        }
        existing_rejected = {
            (str(c.get("en") or "").strip().lower(), str(c.get("cn") or "").strip())
            for c in candidates
            if isinstance(c, dict) and c.get("status") == "rejected"
        }

        added = 0
        skipped = 0
        now_iso = _now_iso()
        for raw in items:
            if not isinstance(raw, dict):
                continue
            en = str(raw.get("en") or "").strip()
            cn = str(raw.get("cn") or "").strip().strip("《》")
            if not en or not cn or len(en) < 2 or len(en) > 100 or len(cn) > 80:
                skipped += 1
                continue
            if en.lower() == cn.lower():
                skipped += 1
                continue
            en_low = en.lower()
            # Skip if already identically present in canonical dict.json
            matches = official.get(en_low, [])
            if any(m["cn"].strip().lower() == cn.lower() for m in matches):
                skipped += 1
                continue
            key = (en_low, cn)
            if key in existing_pending or key in existing_rejected:
                skipped += 1
                continue

            cat = str(raw.get("category") or raw.get("cat") or "terms").strip()
            if cat not in DICT_CATEGORIES:
                cat = "terms"
            note = str(raw.get("note") or "").strip()[:240]
            cid = hashlib.sha1(f"{en_low}|{cn}|{now_iso}|{added}".encode("utf-8")).hexdigest()[:16]
            candidates.append({
                "id": cid,
                "en": en,
                "cn": cn,
                "category": cat,
                "note": note,
                "source": str(raw.get("source") or source),
                "status": "pending",
                "submitted_at": now_iso,
                "submitted_by": submitted_by,
            })
            existing_pending.add(key)
            added += 1

        if added:
            store["version"] = int(store.get("version") or 1)
            store["updated_at"] = now_iso
            # Keep store bounded: keep all pending + latest 300 resolved
            pending = [c for c in candidates if isinstance(c, dict) and c.get("status") == "pending"]
            resolved = [c for c in candidates if isinstance(c, dict) and c.get("status") != "pending"][-300:]
            store["candidates"] = resolved + pending
            atomic_json(cpath, store)
        return {"added": added, "skipped": skipped}

    if use_lock:
        with write_lock():
            return _run()
    return _run()
