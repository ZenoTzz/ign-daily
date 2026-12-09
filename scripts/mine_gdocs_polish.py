#!/usr/bin/env python3
"""Mine human-polished Google Doc tabs into:
1. data/{date}/polished/{NN}_{slug}.json + _index.json
2. Unified Layer 1 dictionary candidates -> data/dict_candidates.json
3. Layer 4 style & title/subtitle exemplar bank -> data/learning/style-exemplars.json

Usage:
  python3 scripts/mine_gdocs_polish.py --input tab1.txt --input tab2.txt [--app-dir /srv/ign-daily] [--dry-run]
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from common_paths import DATA_DIR, configure_utf8_stdio
from dict_candidates_store import append_dict_candidates
from runtime_write_lock import atomic_json, write_lock

configure_utf8_stdio()
CST = timezone(timedelta(hours=8))

HEADER_RE = re.compile(r"^(?:#{1,3}\s*)?(2[4-9])/(\d{2})/(\d{2})\s+(.+?)\s*$")
MD_HEADING_RE = re.compile(r"^#{1,6}\s+")
BOOK_TITLE_RE = re.compile(r"《([^《》]{2,60})》")
PAREN_ENTITY_RE = re.compile(r"([\u4e00-\u9fff·]{2,14})[（(]([A-Z][A-Za-z0-9'’:&.\- ]{2,45})[）)]")
ASCII_PROPER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9'’:&.\-!? ]{1,55}$")
LEADING_NOISE_RE = re.compile(
    r"^(?:.*?(?:的|和|与|由|将|在|是|为|向|对|于|了|曾|把|被|给|让|饰|演|称|名|叫|叫作|名为|叫做|扮演|饰演|担任|负责人|总监|导演|主演|编剧|制片人|创始人|演员|目前有|你需要|曾向|再次|确认|以及|包括|旗下|那么|还要留意|自己合法购买))"
)
GENERIC_EN_SKIP = {"steam", "pc", "dlc", "rpg", "fps", "mmorpg", "ai", "vr", "ar", "ceo", "cfo", "ip", "gta6"}


def parse_gdoc_articles(text: str) -> list[dict[str, Any]]:
    """Parse YY/MM/DD articles from a Google Doc plain-text export."""
    articles: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    for raw_line in text.replace("\r\n", "\n").splitlines():
        line = raw_line.strip()
        if line.startswith("[gdocs]"):
            continue
        m = HEADER_RE.match(line)
        if m:
            if cur and cur["lines"]:
                articles.append(_finalize_parsed(cur))
            yy, mm, dd, title = m.groups()
            cur = {
                "date": f"20{yy}-{mm}-{dd}",
                "title": title.strip(),
                "lines": [],
            }
            continue
        if cur is not None and line:
            cur["lines"].append(line)

    if cur and cur["lines"]:
        articles.append(_finalize_parsed(cur))
    return articles


def _finalize_parsed(cur: dict[str, Any]) -> dict[str, Any]:
    lines = cur["lines"]
    subtitle = ""
    body_lines = lines
    # User's convention: line 1 after title is a punchy soul subtitle (often ### heading in Markdown export, or 2-32 char line)
    if len(lines) >= 2:
        first = lines[0]
        if MD_HEADING_RE.match(first):
            subtitle = MD_HEADING_RE.sub("", first).strip()
            body_lines = lines[1:]
        elif 2 <= len(first) <= 32 and not first.endswith("。"):
            subtitle = first
            body_lines = lines[1:]
    body_lines = [MD_HEADING_RE.sub("", ln).strip() for ln in body_lines if ln.strip()]
    return {
        "date": cur["date"],
        "title": cur["title"],
        "subtitle": subtitle,
        "paragraphs": body_lines,
        "body": "\n\n".join(body_lines),
    }


def _bigrams(s: str) -> set[str]:
    clean = re.sub(r"[\s《》「」“”\"'，。！？：；、,.!?:;\-—()（）]+", "", (s or "").lower())
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i:i + 2] for i in range(len(clean) - 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / len(a | b)


def _match_translation(parsed: dict[str, Any], data_dir: Path) -> tuple[str, Path, dict[str, Any], float] | None:
    base_dt = datetime.strptime(parsed["date"], "%Y-%m-%d").date()
    candidate_dates = [
        (base_dt + timedelta(days=offset)).isoformat()
        for offset in (0, -1, 1, -2, 2)
    ]
    p_title_bg = _bigrams(parsed["title"])
    p_body_bg = _bigrams("".join(parsed["paragraphs"][:4]))

    best: tuple[float, str, Path, dict[str, Any]] | None = None
    for dstr in candidate_dates:
        tdir = data_dir / dstr / "translations"
        if not tdir.is_dir():
            continue
        for tf in sorted(tdir.glob("*.json")):
            try:
                trans = json.loads(tf.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            t_title_bg = _bigrams(str(trans.get("cn_title") or ""))
            t_paras = [str(p.get("cn") or "") for p in (trans.get("paragraphs") or []) if isinstance(p, dict)]
            t_body_bg = _bigrams("".join(t_paras[:4]))
            score = 0.65 * _jaccard(p_body_bg, t_body_bg) + 0.35 * _jaccard(p_title_bg, t_title_bg)
            if best is None or score > best[0]:
                best = (score, dstr, tf, trans)

    if best and best[0] >= 0.24:
        return best[1], best[2], best[3], round(best[0], 3)
    return None


def _extract_dict_candidates(
    parsed: dict[str, Any],
    trans: dict[str, Any],
    date: str,
    existing_en_lower: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract high-precision Layer 1 dictionary candidates from AI draft vs user polish."""
    found: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    known = existing_en_lower or set()

    def add(en: str, cn: str, cat: str, note: str) -> None:
        en_c = re.sub(r"\s+", " ", en).strip()
        cn_c = cn.strip().strip("《》")
        if not en_c or not cn_c or len(en_c) < 3 or not re.search(r"[\u4e00-\u9fff]", cn_c):
            return
        if en_c.lower() in known or en_c.lower() in GENERIC_EN_SKIP:
            return
        if cn_c.startswith("·") or cn_c.endswith("·"):
            return
        if len(en_c.split()) > 7 or len(cn_c) > 16 or len(cn_c) < 2 or any(ch in cn_c for ch in "，。！？；、"):
            return
        k = (en_c.lower(), cn_c)
        if k in seen:
            return
        seen.add(k)
        found.append({"en": en_c, "cn": cn_c, "category": cat, "note": note, "source": "gdocs_polish"})

    # Pattern 1: User wrote `中文名（English Name）` in polished text (people/games/terms)
    full_polished = parsed["title"] + "\n" + parsed["body"]
    for raw_cn, en in PAREN_ENTITY_RE.findall(full_polished):
        cn = LEADING_NOISE_RE.sub("", raw_cn).strip()
        if not cn or len(cn) < 2 or len(cn) > 10:
            continue
        cat = "people" if ("·" in cn or (len(en.split()) == 2 and all(w[0].isupper() for w in en.split()))) else "terms"
        add(en, cn, cat, f"来自 {date} Google Doc 润色稿括号标注")

    # Pattern 2: AI title/paragraphs had 《English Title》 (not already in dict),
    # and user polished it into a brand-new 《Chinese Title》 not already in AI text.
    ai_title = str(trans.get("cn_title") or "")
    ai_title_books = [b for b in BOOK_TITLE_RE.findall(ai_title) if ASCII_PROPER_RE.match(b) and b.lower() not in known]
    user_title_books = [b for b in BOOK_TITLE_RE.findall(parsed["title"]) if re.search(r"[\u4e00-\u9fff]", b) and b not in ai_title]
    if len(ai_title_books) == 1 and len(user_title_books) == 1:
        add(ai_title_books[0], user_title_books[0], "games", f"来自 {date} 标题润色对比")

    ai_paras = [p for p in (trans.get("paragraphs") or []) if isinstance(p, dict)]
    user_paras = parsed["paragraphs"]
    if len(ai_paras) == len(user_paras):
        for ap, up in zip(ai_paras, user_paras):
            ai_cn = str(ap.get("cn") or "")
            ai_b = [b for b in BOOK_TITLE_RE.findall(ai_cn) if ASCII_PROPER_RE.match(b) and b.lower() not in known]
            user_b = [b for b in BOOK_TITLE_RE.findall(up) if re.search(r"[\u4e00-\u9fff]", b) and b not in ai_cn]
            if len(ai_b) == 1 and len(user_b) == 1:
                add(ai_b[0], user_b[0], "games", f"来自 {date} 正文润色对比")

    return found


def _extract_exemplars(parsed: dict[str, Any], trans: dict[str, Any], date: str, aid: int) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Extract Layer 4 title/subtitle exemplar and paragraph rewrite exemplars."""
    ai_title = str(trans.get("cn_title") or "").strip()
    en_title = str(trans.get("en_title") or "").strip()
    title_ex = None
    if parsed["title"] and (parsed["subtitle"] or (ai_title and parsed["title"] != ai_title)):
        title_ex = {
            "date": date,
            "article_id": aid,
            "category": str(trans.get("category") or "游戏新闻"),
            "en_title": en_title,
            "ai_title": ai_title,
            "user_title": parsed["title"],
            "user_subtitle": parsed["subtitle"],
        }

    para_exs: list[dict[str, Any]] = []
    ai_paras = [p for p in (trans.get("paragraphs") or []) if isinstance(p, dict)]
    user_paras = parsed["paragraphs"]
    if len(ai_paras) == len(user_paras):
        for idx, (ap, up) in enumerate(zip(ai_paras, user_paras)):
            en = str(ap.get("en") or "").strip()
            before = str(ap.get("cn") or "").strip()
            after = up.strip()
            if not en or not before or not after or before == after:
                continue
            if len(after) < 30 or len(after) > 450:
                continue
            sim = difflib.SequenceMatcher(None, before, after).ratio()
            # Keep meaningful stylistic rewrites (neither identical nor completely unrelated)
            if 0.42 <= sim <= 0.90:
                para_exs.append({
                    "date": date,
                    "article_id": aid,
                    "paragraph_index": idx,
                    "category": str(trans.get("category") or "游戏新闻"),
                    "en": en[:600],
                    "before": before,
                    "after": after,
                    "similarity": round(sim, 3),
                })
    return title_ex, para_exs[:4]


def mine_files(input_files: list[Path], data_dir: Path, *, dry_run: bool = False) -> dict[str, Any]:
    parsed_all: list[dict[str, Any]] = []
    for f in input_files:
        parsed_all.extend(parse_gdoc_articles(f.read_text(encoding="utf-8-sig")))

    matched = 0
    unmatched = 0
    written_polished = 0
    all_candidates: list[dict[str, Any]] = []
    title_exemplars: list[dict[str, Any]] = []
    para_exemplars: list[dict[str, Any]] = []
    polished_by_date: dict[str, list[tuple[int, dict[str, Any], dict[str, Any]]]] = {}

    existing_en_lower: set[str] = set()
    dict_file = data_dir / "dict.json"
    if dict_file.is_file():
        try:
            ddata = json.loads(dict_file.read_text(encoding="utf-8-sig"))
            for cat, entries in ddata.items():
                if cat != "_meta" and isinstance(entries, dict):
                    existing_en_lower.update(k.strip().lower() for k in entries)
        except Exception:
            pass

    for item in parsed_all:
        hit = _match_translation(item, data_dir)
        if not hit:
            unmatched += 1
            continue
        date, trans_path, trans, score = hit
        matched += 1
        aid = int(trans.get("id") or int(trans_path.stem))
        polished_by_date.setdefault(date, []).append((aid, item, trans))
        all_candidates.extend(_extract_dict_candidates(item, trans, date, existing_en_lower))
        t_ex, p_exs = _extract_exemplars(item, trans, date, aid)
        if t_ex:
            title_exemplars.append(t_ex)
        para_exemplars.extend(p_exs)

    if not dry_run:
        with write_lock():
            for date, rows in polished_by_date.items():
                pdir = data_dir / date / "polished"
                pdir.mkdir(parents=True, exist_ok=True)
                p_idx_path = pdir / "_index.json"
                p_idx = json.loads(p_idx_path.read_text(encoding="utf-8-sig")) if p_idx_path.is_file() else {}
                if not isinstance(p_idx, dict):
                    p_idx = {}
                for aid, item, trans in rows:
                    safe_slug = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", "_", item["title"]).strip("_")[:50] or "article"
                    fname = f"{aid:02d}_{safe_slug}.json"
                    payload = {
                        "id": aid,
                        "url": trans.get("url") or "",
                        "en_title": trans.get("en_title") or "",
                        "title": item["title"],
                        "subtitle": item["subtitle"],
                        "body": item["body"],
                        "paragraphs": item["paragraphs"],
                        "source": "google_docs",
                        "updated_at": datetime.now(CST).isoformat(timespec="seconds"),
                    }
                    atomic_json(pdir / fname, payload)
                    p_idx[str(aid)] = fname
                    written_polished += 1
                atomic_json(p_idx_path, p_idx)

            # Merge into Layer 4 Style Exemplar Bank (preserving existing exemplars, newest first)
            ex_path = data_dir / "learning" / "style-exemplars.json"
            ex_path.parent.mkdir(parents=True, exist_ok=True)
            prev_ex = json.loads(ex_path.read_text(encoding="utf-8-sig")) if ex_path.is_file() else {}
            if not isinstance(prev_ex, dict):
                prev_ex = {}

            t_merged: dict[tuple[str, int], dict[str, Any]] = {}
            for item in prev_ex.get("title_exemplars") or []:
                if isinstance(item, dict) and item.get("date") and item.get("article_id"):
                    t_merged[(str(item["date"]), int(item["article_id"]))] = item
            for item in title_exemplars:
                t_merged[(str(item["date"]), int(item["article_id"]))] = item

            p_merged: dict[tuple[str, int, str], dict[str, Any]] = {}
            for item in prev_ex.get("paragraph_exemplars") or []:
                if isinstance(item, dict) and item.get("date") and item.get("article_id"):
                    p_merged[(str(item["date"]), int(item["article_id"]), str(item.get("before") or "")[:40])] = item
            for item in para_exemplars:
                p_merged[(str(item["date"]), int(item["article_id"]), str(item.get("before") or "")[:40])] = item

            t_final = sorted(t_merged.values(), key=lambda x: (str(x["date"]), int(x["article_id"])), reverse=True)[:250]
            p_final = sorted(p_merged.values(), key=lambda x: (str(x["date"]), int(x["article_id"])), reverse=True)[:400]
            atomic_json(ex_path, {
                "schema_version": 1,
                "updated_at": datetime.now(CST).isoformat(timespec="seconds"),
                "source": "google_docs_and_web_polish",
                "stats": {
                    "matched_articles": matched,
                    "title_exemplars": len(t_final),
                    "paragraph_exemplars": len(p_final),
                },
                "title_exemplars": t_final,
                "paragraph_exemplars": p_final,
            })

        cand_result = append_dict_candidates(
            all_candidates,
            source="gdocs_polish",
            submitted_by="gdocs-miner",
            candidates_path=data_dir / "dict_candidates.json",
            dictionary_path=data_dir / "dict.json",
        )
    else:
        cand_result = {"added": len(all_candidates), "skipped": 0}

    return {
        "parsed": len(parsed_all),
        "matched": matched,
        "unmatched": unmatched,
        "written_polished": written_polished,
        "candidates_raw": len(all_candidates),
        "candidates_store": cand_result,
        "title_exemplars": len(title_exemplars),
        "paragraph_exemplars": len(para_exemplars),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, action="append", required=True)
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    summary = mine_files(args.input, args.data_dir, dry_run=args.dry_run)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
