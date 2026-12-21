#!/usr/bin/env python3
"""Fetch and cache clean IGN article sources.

The cache is the single source used by API title summaries and fulltext
translation, so the page is fetched once and later translation jobs reuse the
same cleaned English body and images.

Usage:
  python3 scripts/article_cache.py YYYY-MM-DD [--missing] [--limit N] [--id ID ...] (repeat --id)
  python3 scripts/article_cache.py --all [--missing]
  python3 scripts/article_cache.py --recent 2 --missing --limit 20 --max-seconds 115
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from runtime_write_lock import RuntimeConflict, write_lock, atomic_json, file_revision
from common_paths import DATA_DIR, configure_utf8_stdio
from translate_titles_deepseek import (
    broken_summary, clean_article_text, extract_article_text, html_to_text, validated_article_text,
)


configure_utf8_stdio()
CST = timezone(timedelta(hours=8))
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
RETRY_DELAY = timedelta(minutes=30)
IGN_PUBLIC_FEED = "https://feeds.feedburner.com/ign/all"
IGN_PUBLIC_FEEDS = (
    "https://feeds.feedburner.com/ign/all",
    "https://feeds.feedburner.com/ign/news",
    "https://feeds.feedburner.com/ign/games-articles",
    "https://feeds.feedburner.com/ign/movies-articles",
    "https://feeds.feedburner.com/ign/tv-articles",
    "https://feeds.feedburner.com/ign/reviews",
    "https://feeds.feedburner.com/ign/tech-articles",
)
RSS_CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"
RSS_MEDIA = "{http://search.yahoo.com/mrss/}"
MAX_FEED_BYTES = 8 * 1024 * 1024


def default_date() -> str:
    now = datetime.now(CST)
    today_0800 = now.replace(hour=8, minute=0, second=0, microsecond=0)
    return now.strftime("%Y-%m-%d") if now < today_0800 else (now + timedelta(days=1)).strftime("%Y-%m-%d")


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8-sig") as f:
        return json.load(f)


def write_json(path: Path, data: Any) -> None:
    atomic_json(path, data)


def source_path(date: str, article: dict[str, Any]) -> Path:
    return DATA_DIR / date / "sources" / f"{int(article['id']):02d}.json"


def fetch_html(url: str, timeout: float = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def strip_tags(text: str) -> str:
    text = re.sub(r"(?is)<script\b.*?</script>|<style\b.*?</style>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", unescape(text)).strip()


def meta_content(html: str, key: str) -> str:
    patterns = [
        rf'<meta[^>]+property=["\']{re.escape(key)}["\'][^>]+content=["\']([^"\']+)["\']',
        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']{re.escape(key)}["\']',
        rf'<meta[^>]+name=["\']{re.escape(key)}["\'][^>]+content=["\']([^"\']+)["\']',
        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']{re.escape(key)}["\']',
    ]
    for pattern in patterns:
        match = re.search(pattern, html, flags=re.I)
        if match:
            return unescape(match.group(1)).strip()
    return ""


def find_jsonld_images(html: str) -> list[str]:
    images: list[str] = []
    for match in re.finditer(r"(?is)<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", html):
        raw = unescape(match.group(1)).strip()
        try:
            data = json.loads(raw)
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                img = item.get("image") or item.get("thumbnailUrl")
                if isinstance(img, str):
                    images.append(img)
                elif isinstance(img, list):
                    images.extend(x for x in img if isinstance(x, str))
                elif isinstance(img, dict) and isinstance(img.get("url"), str):
                    images.append(img["url"])
                stack.extend(v for v in item.values() if isinstance(v, (dict, list)))
            elif isinstance(item, list):
                stack.extend(item)
    return images


def extract_images(html: str) -> tuple[str, list[str]]:
    found: list[str] = []
    for key in ("og:image", "twitter:image", "twitter:image:src"):
        value = meta_content(html, key)
        if value:
            found.append(value)
    found.extend(find_jsonld_images(html))
    found.extend(re.findall(r"https?://(?:[a-z0-9-]+\.)?ignimgs\.com/[A-Za-z0-9/_\-.%]+?\.(?:jpg|jpeg|png|webp)(?=[?\"'\s<])", html, re.I))

    seen = set()
    images: list[str] = []
    for url in found:
        clean = unescape(url).split("&quot;")[0].strip()
        if not clean or clean in seen:
            continue
        lower = clean.lower()
        if any(bad in lower for bad in ("logo", "avatar", "/icons/", "placeholder", "sprite", "favicon")):
            continue
        if re.search(r"[_/-](40|60|80|100|120)\.(?:jpg|jpeg|png|webp)", lower):
            continue
        seen.add(clean)
        images.append(clean)
    cover = images[0] if images else ""
    return cover, images[:12]


def split_paragraphs(text: str) -> list[str]:
    paragraphs = [p.strip() for p in re.split(r"\n{1,}", text) if p.strip()]
    def keep(p: str) -> bool:
        if len(p) >= 35:
            return True
        return bool(re.match(r"^\d+[\.)]\s+\S", p))

    return [p for p in paragraphs if keep(p)][:45]


def parse_feed_items(xml: bytes) -> dict[str, ET.Element]:
    """Index actual IGN RSS items by exact article URL, never by title."""
    if b"<!DOCTYPE" in xml.upper() or b"<!ENTITY" in xml.upper():
        raise ValueError("Unexpected XML data in IGN feed")
    items = {}
    for item in ET.fromstring(xml).findall("./channel/item"):
        url = (item.findtext("link") or "").strip()
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.netloc == "www.ign.com" and parts.path.startswith("/articles/"):
            items[url] = item
    return items


class PublicFeed:
    """Fetch official IGN syndicated article feeds at most once per cache run."""
    items: dict[str, ET.Element] | None = None

    def get(self, url: str, timeout: float = 8) -> ET.Element | None:
        if self.items is None:
            merged: dict[str, ET.Element] = {}
            failed = 0
            feeds = list(IGN_PUBLIC_FEEDS)
            if IGN_PUBLIC_FEED not in feeds:
                feeds.insert(0, IGN_PUBLIC_FEED)
            for feed_url in feeds:
                try:
                    req = urllib.request.Request(feed_url, headers={"User-Agent": USER_AGENT})
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        raw = resp.read(MAX_FEED_BYTES + 1)
                    if len(raw) > MAX_FEED_BYTES:
                        raise ValueError("IGN feed exceeds size limit")
                    for item_url, item_el in parse_feed_items(raw).items():
                        merged.setdefault(item_url, item_el)
                except (OSError, ValueError, ET.ParseError) as exc:
                    failed += 1
                    if failed == len(feeds):
                        print(f"[KEEP] IGN public RSS unavailable: {type(exc).__name__}")
            self.items = merged
        return self.items.get(url)


def media_image(value: str) -> bool:
    url = urlsplit(value)
    return (url.scheme == "https" and url.netloc.endswith(".ignimgs.com")
            and bool(re.search(r"\.(?:png|jpe?g|webp|gif|avif)$", url.path, re.I)))


def rss_source(article: dict[str, Any], item: ET.Element) -> dict[str, Any]:
    # A short RSS description isn't an article and must never be a source cache.
    if (item.findtext("link") or "").strip() != article["url"]:
        raise ValueError("IGN RSS article URL does not match")
    html = item.findtext(RSS_CONTENT) or ""
    if not re.search(r"""(?i)<section\b[^>]*\bclass=["'][^"']*\barticle-page\b""", html):
        raise ValueError("IGN RSS item does not contain a syndicated article")
    if re.search(r"(?i)(?:continue reading|read the full (?:article|story)).{0,90}</(?:a|p)>\s*</section>\s*$", html, re.S):
        raise ValueError("IGN RSS item is explicitly truncated")
    if not re.search(r"(?i)<p\b", html):
        raise ValueError("IGN RSS item has no article paragraphs")
    body = validated_article_text(clean_article_text(html_to_text(html), max_chars=len(html)))
    paragraphs = [p.strip() for p in body.splitlines() if p.strip()]
    _, inline = extract_images(html)
    media = [
        (node.get("url") or node.text or "").strip()
        for tag in ("content", "thumbnail") for node in item.iter(RSS_MEDIA + tag)
    ]
    # Same-image src variants don't need multiple slots in the gallery.
    by_image: dict[str, str] = {}
    for url in [*media, *inline]:
        if media_image(url):
            by_image.setdefault(url.split("?", 1)[0], url)
    images = list(by_image.values())[:12]
    return {
        **source_record(article, item.findtext("title") or article.get("en_title") or "",
                        item.findtext("description") or "", body, images[0] if images else "", images),
        "paragraphs_en": paragraphs,
        "extractor_version": "ign_public_rss_v1",
    }


def source_record(
    article: dict[str, Any], title: str, description: str, body: str,
    cover: str, images: list[str],
) -> dict[str, Any]:
    return {
        "id": article.get("id"),
        "url": article.get("url"),
        "title_en": strip_tags(title),
        "summary_en": strip_tags(description),
        "body_en": body,
        "paragraphs_en": split_paragraphs(body),
        "cover_image": cover,
        "images": images,
        "publish_time_cn": article.get("publish_time_cn") or article.get("pub_date") or "",
        "fetched_at": datetime.now(CST).isoformat(timespec="seconds"),
        "extractor_version": "article_cache_v1",
    }


def fetch_source(date: str, article: dict[str, Any], *, timeout: float = 30,
                 feed: PublicFeed | None = None, fallback_timeout: float | None = None) -> dict[str, Any]:
    if feed is not None:
        item = feed.get(article["url"], timeout=min(10, fallback_timeout or timeout))
        if item is not None:
            try:
                result = rss_source(article, item)
            except ValueError:
                pass
            else:
                print(f"[RSS_PRIMARY] {date} #{article['id']} syndicated feed source")
                return result
    html = fetch_html(article["url"], timeout=timeout)
    body = validated_article_text(extract_article_text(html, 22000))
    cover, images = extract_images(html)
    title = meta_content(html, "og:title") or article.get("en_title") or ""
    description = meta_content(html, "og:description") or meta_content(html, "description")
    return source_record(article, title, description, body, cover, images)


def requeue_broken_summaries(index_path: Path, target_ids: set[int] | None = None) -> int:
    """Undo only identifiable placeholder summaries, without touching full translations."""
    day_dir = index_path.parent
    queue_path = day_dir / "need_titles.json"
    with write_lock():
        index = load_json(index_path)
        queue = load_json(queue_path) if queue_path.exists() else []
        if not isinstance(queue, list):
            raise ValueError("need_titles.json is not a list")
        queued = {row.get("url") for row in queue if isinstance(row, dict)}
        repaired = 0
        for article in index.get("articles", []):
            if (
                article.get("translation_status") not in ("none", "requested")
                or not article.get("url")
                or not article.get("id")
                or (target_ids and int(article["id"]) not in target_ids)
                or not broken_summary(str(article.get("summary") or ""))
                or (day_dir / "translations" / f"{int(article['id']):02d}.json").exists()
            ):
                continue
            if article["url"] not in queued:
                queue.append({
                    "id": article["id"], "url": article["url"],
                    "en_title": article.get("en_title", ""),
                    "pub_date": article.get("publish_time_cn") or article.get("pub_date", ""),
                    "category": article.get("category", ""),
                })
                queued.add(article["url"])
            article["summary"] = ""
            repaired += 1
        if repaired:
            # Save the queue first: an interrupted write never loses the retry.
            write_json(queue_path, queue)
            write_json(index_path, index)
            print(f"SUMMARY_REQUEUED: date={day_dir.name}, count={repaired}")
    return repaired


def recent_dates(count: int) -> list[str]:
    current = datetime.strptime(default_date(), "%Y-%m-%d").date()
    return [(current - timedelta(days=i)).isoformat() for i in range(count)]


def retry_is_due(article: dict[str, Any]) -> bool:
    try:
        return datetime.now(CST) >= datetime.fromisoformat(article.get("source_retry_after") or "")
    except (ValueError, TypeError):
        return True


def queued_keys(day_dir: Path) -> tuple[set[int], set[str]]:
    ids: set[int] = set()
    urls: set[str] = set()
    for name in ("need_titles.json", "requests.json"):
        path = day_dir / name
        if not path.exists():
            continue
        try:
            data = load_json(path)
        except Exception:
            continue
        items = data if isinstance(data, list) else data.get("requested_articles", [])
        if isinstance(data, dict):
            ids.update(int(x) for x in data.get("requested_ids", []) if str(x).isdigit())
        for item in items or []:
            if isinstance(item, dict):
                if item.get("id"):
                    ids.add(int(item["id"]))
                if item.get("url"):
                    urls.add(item["url"])
    return ids, urls


def cache_date(
    date: str,
    missing_only: bool = True,
    limit: int = 20,
    queued_only: bool = False,
    target_ids: set[int] | None = None,
    *,
    backfill: bool = False,
    deadline: float | None = None,
    feed: PublicFeed | None = None,
    feed_snapshot: bool = False,
    ignore_backoff: bool = False,
) -> int:
    day_dir = DATA_DIR / date
    index_path = day_dir / "index.json"
    if not index_path.exists():
        print(f"CACHE_SKIP: no index.json for {date}")
        return 0

    if backfill:
        requeue_broken_summaries(index_path, target_ids)
    index = load_json(index_path)
    keep_ids, keep_urls = queued_keys(day_dir) if queued_only else (set(), set())
    cached = 0
    attempts = 0
    articles = index.get("articles", [])
    if backfill:
        # Unattempted articles go first so earlier failures don't starve them.
        articles = sorted(articles, key=lambda a: a.get("source_retry_after") or "")
        feed = feed or PublicFeed()
    for article in articles:
        if (attempts if backfill else cached) >= limit or (deadline is not None and time.monotonic() >= deadline):
            break
        if not article.get("url") or not article.get("id"):
            continue
        if target_ids and int(article["id"]) not in target_ids:
            continue
        if queued_only and int(article["id"]) not in keep_ids and article["url"] not in keep_urls:
            continue
        if backfill and not feed_snapshot and not ignore_backoff and not retry_is_due(article):
            continue
        path = source_path(date, article)
        if missing_only and path.exists():
            try:
                previous = load_json(path)
                if previous.get("url") == article.get("url"):
                    if not backfill:
                        continue
                    if (day_dir / "translations" / path.name).exists():
                        continue  # Do not change the source anchors of an existing translation.
                    body = str(previous.get("body_en") or "")
                    if not body.strip():
                        body = "\n".join(str(p) for p in previous.get("paragraphs_en") or [])
                    try:
                        validated_article_text(body)
                    except ValueError:
                        pass  # Existing error-shell or truncated cache is not a valid source.
                    else:
                        continue
            except (ValueError, AttributeError):
                pass
        revision = file_revision(path)
        attempts += 1
        try:
            if feed_snapshot:
                item = feed.get(article["url"]) if feed else None
                if item is None:
                    continue
                source = rss_source(article, item)
            elif deadline is None:
                source = fetch_source(date, article) if feed is None else fetch_source(date, article, feed=feed)
            else:
                remaining = deadline - time.monotonic()
                if remaining < 1:
                    break
                source = fetch_source(date, article, timeout=min(10, remaining / 2),
                                      feed=feed, fallback_timeout=remaining / 2)
            with write_lock():
                latest = load_json(index_path)
                current = next((a for a in latest.get("articles", []) if a.get("id") == article.get("id")), None)
                if current != article or current.get("url") != source.get("url") or file_revision(path) != revision:
                    raise RuntimeConflict("Source inputs changed during fetch; kept newer data")
                if backfill and revision is not None and (day_dir / "translations" / path.name).exists():
                    raise RuntimeConflict("Translation appeared during fetch; kept its source anchors")
                article = current
                write_json(path, source)
                if source.get("cover_image") and not article.get("cover_image"):
                    article["cover_image"] = source["cover_image"]
                if source.get("images"):
                    article["images"] = source["images"]
                article["source_status"] = "cached"
                article["source_fetched_at"] = source["fetched_at"]
                article.pop("source_error", None)
                article.pop("source_retry_after", None)
                write_json(index_path, latest)
            cached += 1
            print(f"[CACHE] {date} #{article.get('id')} {source['title_en'][:70]}")
            time.sleep(0.4)
        except RuntimeConflict as exc:
            print(f"[KEEP] source inputs changed #{article.get('id')}: {exc}")
        except Exception as exc:
            print(f"[KEEP] source fetch failed #{article.get('id')}: {exc}")
            if backfill:
                with write_lock():
                    latest = load_json(index_path)
                    current = next((a for a in latest.get("articles", []) if a.get("id") == article["id"]), None)
                    if current == article and file_revision(path) == revision:
                        # Don't persist URLs, network details or upstream page text in the public index.
                        current["source_status"] = "failed"
                        current["source_error"] = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
                        current["source_retry_after"] = (datetime.now(CST) + RETRY_DELAY).isoformat(timespec="seconds")
                        write_json(index_path, latest)

    if not (queued_only and cached == 0 and attempts == 0):
        print(f"ARTICLE_CACHE_DONE: date={date}, cached={cached}, attempted={attempts}")
    return cached


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("date", nargs="?")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--recent", type=int, choices=range(1, 8))
    parser.add_argument("--repair-summaries", action="store_true", help="Also repair the known placeholder summaries for one date")
    parser.add_argument("--public-feed-file", type=Path, help="Use a trusted IGN public RSS snapshot for one explicit date")
    parser.add_argument("--queued", action="store_true")
    parser.add_argument("--missing", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--ignore-backoff", action="store_true", help="Ignore source_retry_after cooldown during backfill")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--max-seconds", type=int)
    parser.add_argument("--id", type=int, action="append")
    args = parser.parse_args()
    if sum(bool(arg) for arg in (args.date, args.all, args.recent)) > 1:
        parser.error("choose one date, --all, or --recent")
    if args.date:
        try:
            if datetime.strptime(args.date, "%Y-%m-%d").date().isoformat() != args.date:
                raise ValueError()
        except ValueError:
            parser.error("date must be YYYY-MM-DD")
    if args.public_feed_file and (not args.date or not args.repair_summaries or args.id):
        parser.error("--public-feed-file requires one explicit date and --repair-summaries")
    backfill = bool(args.recent or args.repair_summaries)
    if backfill and (args.force or args.queued or args.all or (args.repair_summaries and not args.date)):
        parser.error("backfill requires recent dates or one explicit date, without --queued/--force/--all")
    if args.limit < 1 or (args.max_seconds is not None and args.max_seconds < 1):
        parser.error("limits must be positive")
    if args.recent:
        dates = recent_dates(args.recent)
    elif args.all:
        dates = [p.parent.name for p in sorted(DATA_DIR.glob("20??-??-??/index.json"))]
    else:
        dates = [args.date or default_date()]
    deadline = time.monotonic() + (args.max_seconds or 115) if backfill else None
    feed = PublicFeed()
    target_ids = set(args.id or ())
    if args.public_feed_file:
        with args.public_feed_file.open("rb") as stream:
            raw = stream.read(MAX_FEED_BYTES + 1)
        if len(raw) > MAX_FEED_BYTES:
            parser.error("IGN feed snapshot exceeds size limit")
        feed.items = parse_feed_items(raw)
        index_path = DATA_DIR / args.date / "index.json"
        if not index_path.exists():
            parser.error("selected news day has no index")
        target_ids = {
            int(a["id"]) for a in load_json(index_path).get("articles", [])
            if a.get("url") in feed.items and a.get("id") and a.get("translation_status") in ("none", "requested")
        }
        if not target_ids:
            print("CACHE_SKIP: no published feed items match missing candidates")
            return 0
    total = 0
    for date in dates:
        total += cache_date(date, missing_only=not args.force, limit=args.limit, queued_only=args.queued,
                            target_ids=target_ids, backfill=backfill, deadline=deadline, feed=feed,
                            feed_snapshot=bool(args.public_feed_file), ignore_backoff=bool(args.ignore_backoff))
    if args.all or args.recent:
        print(f"ARTICLE_CACHE_ALL_DONE: cached={total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
