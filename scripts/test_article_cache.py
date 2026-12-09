from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from unittest.mock import patch

import article_cache
import translate_titles_deepseek as titles
from translate_fulltext_api import authoritative_source_paragraphs
from translate_titles_deepseek import extract_article_text, html_to_text


ERROR_PAGE = """
<main><h1>A required part of this site couldn’t load.</h1>
<p>This may be due to a browser extension, network issues, or browser settings.
Please check your connection, disable any ad blockers, or try using a different browser.</p></main>
"""
BAD_SUMMARY = "PlayStation设定了截止日期。原文页面提示网站必要内容未能加载，可能与浏览器扩展、网络问题或浏览器设置有关。"
GOOD_SUMMARY = "PlayStation宣布将在12月推出新一代游戏主机。"
BODY = "The article has genuine reporting from the event. " * 8
EXAMPLE_URL = "https://www.ign.com/articles/example"
MEDIA_URL = "https://assets-prd.ignimgs.com/example-image.jpg"


def feed_xml(html):
    return f"""<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"
                    xmlns:media="http://search.yahoo.com/mrss/">
      <channel><item><title>Example</title><link>{EXAMPLE_URL}</link>
      <description>Short description</description>
      <content:encoded><![CDATA[{html}]]></content:encoded>
      <media:content url="{MEDIA_URL}"/><media:thumbnail>{MEDIA_URL}</media:thumbnail>
      </item></channel></rss>""".encode()


class ArticleCacheExtractionTests(unittest.TestCase):
    def test_article_links_keep_visible_anchor_text(self) -> None:
        html = """
        <article>
          <p data-cy="paragraph">According to a post on
            <a href="https://www.boardchannels.com.cn/thread-132900-1-1.html"
               class="link" data-cy="styled-link">Board Channels</a>, prices may rise.</p>
          <p data-cy="paragraph">A
            <a href="/articles/game-of-thrones-the-mad-king-cast-first-look"
               class="link" data-cy="styled-link">new stage play</a> is also planned.</p>
        </article>
        """
        text = extract_article_text(html, 2000)
        self.assertIn("Board Channels", text)
        self.assertIn("new stage play", text)

    def test_noise_container_is_still_removed(self) -> None:
        html = '<div class="recommended-content">Related story</div><p>Article text</p>'

        self.assertNotIn("Related story", html_to_text(html))

    def test_http_success_with_load_error_is_rejected_before_caching(self):
        with patch.object(article_cache, "fetch_html", return_value=ERROR_PAGE * 3):
            with self.assertRaisesRegex(titles.SourcePageError, "page-load error"):
                article_cache.fetch_source("2026-12-09", {"id": 1, "url": "https://www.ign.com/articles/example"})

    def test_cached_load_error_is_not_a_fulltext_source(self):
        self.assertEqual(authoritative_source_paragraphs({"paragraphs_en": [html_to_text(ERROR_PAGE)]}), [])

    def test_uses_full_public_feed_body_and_cover_when_article_html_fails(self):
        html = f"""<section class="article-page"><p>{BODY}</p><p>Short real paragraph.</p></section>"""
        feed = article_cache.PublicFeed()
        feed.items = article_cache.parse_feed_items(feed_xml(html))
        article = {"id": 1, "url": EXAMPLE_URL}
        with patch.object(article_cache, "fetch_html", side_effect=HTTPError(EXAMPLE_URL, 403, "Forbidden", None, None)):
            source = article_cache.fetch_source("2026-12-09", article, feed=feed)
        self.assertEqual(source["extractor_version"], "ign_public_rss_v1")
        self.assertEqual(source["cover_image"], MEDIA_URL)
        self.assertEqual(source["images"], [MEDIA_URL])
        self.assertEqual(source["paragraphs_en"], [BODY.strip(), "Short real paragraph."])
        self.assertEqual(source["url"], EXAMPLE_URL)

    def test_rss_rejects_description_only_error_shell_and_unrelated_url(self):
        for html in ("", ERROR_PAGE * 3, f'<section class="article-page"><p>{BODY}</p><p><a>Read the full article</a></p></section>'):
            with self.subTest(html=html[:35]), self.assertRaises(ValueError):
                item = article_cache.parse_feed_items(feed_xml(html))[EXAMPLE_URL]
                article_cache.rss_source({"id": 1, "url": EXAMPLE_URL}, item)
        html = f'<section class="article-page"><p>{BODY}</p></section>'
        item = article_cache.parse_feed_items(feed_xml(html))[EXAMPLE_URL]
        with self.assertRaisesRegex(ValueError, "URL does not match"):
            article_cache.rss_source({"id": 1, "url": EXAMPLE_URL + "-different"}, item)

    def test_known_summary_variants(self):
        for text in (
            BAD_SUMMARY,
            "本作即将上线。原文正文因网站必要组件未能加载而不可用。",
            "原文正文未能正常加载，页面提示问题可能与浏览器设置有关。",
            "原文页面未能加载，提示可能与浏览器扩展、网络问题或浏览器设置有关。",
            "所提供的正文内容仅显示网站必要组件加载失败的提示。",
            "当前页面正文未能加载，未提供更多剧情细节。原文正文未能加载。",
        ):
            with self.subTest(text=text):
                self.assertTrue(titles.broken_summary(text))
        self.assertFalse(titles.broken_summary(GOOD_SUMMARY))
        self.assertFalse(titles.broken_summary("更新修复了浏览器设置导致的游戏加载失败。"))


class SourceBackfillTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.date = "2026-12-09"
        self.day = self.base / self.date
        self.index = self.day / "index.json"
        self.queue = self.day / "need_titles.json"
        self.article = {
            "id": 1, "url": "https://www.ign.com/articles/example", "en_title": "Example",
            "summary": BAD_SUMMARY, "cn_title": "已有标题", "translation_status": "none",
        }
        for p in (
            patch.object(article_cache, "DATA_DIR", self.base),
            patch.object(titles, "DATA_DIR", self.base),
            patch.dict("os.environ", {"IGN_DAILY_WRITE_LOCK": str(self.base / "write.lock")}),
            patch.object(article_cache.time, "sleep"),
        ):
            p.start()
            self.addCleanup(p.stop)
        article_cache.write_json(self.index, {"articles": [self.article]})
        article_cache.write_json(self.queue, [])

    def source(self, article=None):
        article = article or self.article
        return {"url": article["url"], "title_en": "Example", "body_en": BODY, "paragraphs_en": [BODY],
                "images": ["https://assets-prd.ignimgs.com/example.jpg"], "fetched_at": "now"}

    def test_backfill_gets_missing_source_even_after_queue_drain_and_only_requeues_bad_summary(self):
        good = {**self.article, "id": 2, "url": self.article["url"] + "2", "summary": GOOD_SUMMARY}
        done = {**self.article, "id": 3, "url": self.article["url"] + "3", "translation_status": "done"}
        article_cache.write_json(self.index, {"articles": [self.article, good, done]})
        for a in (good, done):
            article_cache.write_json(article_cache.source_path(self.date, a), self.source(a))
        with patch.object(article_cache, "fetch_source", return_value=self.source()) as fetch:
            self.assertEqual(article_cache.cache_date(self.date, queued_only=True), 0)
            fetch.assert_not_called()
            self.assertEqual(article_cache.cache_date(self.date, backfill=True), 1)
            fetch.assert_called_once()
            self.assertEqual(article_cache.cache_date(self.date, backfill=True), 0)
        index = article_cache.load_json(self.index)["articles"]
        self.assertEqual(index[0]["summary"], "")
        self.assertEqual(index[0]["cn_title"], "已有标题")
        self.assertEqual(index[0]["images"], self.source()["images"])
        self.assertEqual(index[1:], [good, done])
        self.assertEqual([item["url"] for item in article_cache.load_json(self.queue)], [self.article["url"]])

    def test_failed_fetch_is_bounded_and_retries_later(self):
        second = {**self.article, "id": 2, "url": self.article["url"] + "2"}
        article_cache.write_json(self.index, {"articles": [self.article, second]})
        with patch.object(article_cache, "fetch_source", side_effect=titles.SourcePageError("upstream")) as fetch:
            self.assertEqual(article_cache.cache_date(self.date, backfill=True, limit=1), 0)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(article_cache.cache_date(self.date, backfill=True, limit=1), 0)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(fetch.call_args.args[1]["id"], 2)
            self.assertEqual(article_cache.cache_date(self.date, backfill=True), 0)
            self.assertEqual(fetch.call_count, 2)
        rows = article_cache.load_json(self.index)["articles"]
        self.assertTrue(all(a["source_error"] == "SourcePageError" for a in rows))
        self.assertTrue(all(datetime.fromisoformat(a["source_retry_after"]) > datetime.now(article_cache.CST) + timedelta(minutes=20) for a in rows))

    def test_title_generation_waits_without_calling_model_for_error_shell(self):
        queued = [{"id": 1, "url": self.article["url"]}]
        article_cache.write_json(self.queue, queued)
        article_cache.write_json(article_cache.source_path(self.date, self.article),
                                 {**self.source(), "body_en": html_to_text(ERROR_PAGE) * 3})
        with (patch.object(titles, "load_env_file"), patch.object(titles, "resolve_api_key", return_value="test"),
              patch.object(titles, "call_deepseek_response") as model, patch.object(titles, "fetch_article_text") as fetch):
            self.assertEqual(titles.translate_date(self.date), 0)
            model.assert_not_called()
            fetch.assert_not_called()
        self.assertEqual(article_cache.load_json(self.queue), queued)

    def test_manual_public_feed_recovers_matching_article_without_using_production_network(self):
        wrong = {**self.article, "id": 2, "url": EXAMPLE_URL + "-different"}
        article_cache.write_json(self.index, {"articles": [self.article, wrong]})
        article_cache.write_json(self.queue, [])
        feed_file = self.base / "public.xml"
        feed_file.write_bytes(feed_xml(f'<section class="article-page"><p>{BODY}</p></section>'))
        with (patch("sys.argv", ["article_cache.py", self.date, "--repair-summaries", "--public-feed-file", str(feed_file)]),
              patch.object(article_cache, "fetch_html") as fetch,
              patch.object(article_cache.urllib.request, "urlopen") as request):
            self.assertEqual(article_cache.main(), 0)
            fetch.assert_not_called()
            request.assert_not_called()
        cache = article_cache.load_json(article_cache.source_path(self.date, self.article))
        self.assertEqual(cache["cover_image"], MEDIA_URL)
        self.assertEqual([item["id"] for item in article_cache.load_json(self.queue)], [1])
        self.assertFalse(article_cache.source_path(self.date, wrong).exists())

    def test_valid_source_regenerates_summary_and_clears_retry_queue(self):
        article_cache.requeue_broken_summaries(self.index)
        article_cache.write_json(article_cache.source_path(self.date, self.article), self.source())
        result = {"cn_title": "修好的标题", "summary": GOOD_SUMMARY, "category": "游戏新闻", "emoji": "🎮", "pending_dict": []}
        with (patch.object(titles, "load_env_file"), patch.object(titles, "resolve_api_key", return_value="test"),
              patch.object(titles, "call_deepseek_response", return_value=("{}", {})) as model,
              patch.object(titles, "normalize_result", return_value=result),
              patch.object(titles, "record_deepseek_usage_safe"), patch.object(titles, "pending_for_translation", return_value=[])):
            self.assertEqual(titles.translate_date(self.date), 1)
            model.assert_called_once()
        self.assertEqual(article_cache.load_json(self.index)["articles"][0]["summary"], GOOD_SUMMARY)
        self.assertEqual(article_cache.load_json(self.queue), [])


if __name__ == "__main__":
    unittest.main()
