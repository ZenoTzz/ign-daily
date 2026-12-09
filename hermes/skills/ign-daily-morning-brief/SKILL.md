---
name: ign-daily-morning-brief
description: Morning editorial triage for IGN Daily via MCP — inspect today's news pool, auto-heal missing sources/covers, cluster hot topics, assign S/A/B/C priorities, and deliver a concise Chinese editorial briefing.
---

# IGN Daily Morning Brief & Triage

## Procedure

1. Call `get_ops_health` on `ign-daily` MCP to determine the active `news_date` (Beijing 08:00 boundary) and current source/cover coverage.
2. Call `get_fetch_failures(date=news_date)`. For each missing article, call `upsert_article_source(date=news_date, article_id=id, mode="retry")` once to attempt recovery from official IGN FeedBurner feeds.
3. Call `list_daily_articles(date=news_date, limit=100)` to inspect all articles in the current news day.
4. Group related stories into clean Chinese/franchise `topic_cluster` names (e.g., `GTA 6`, `PlayStation`, `Nintendo`, `Xbox`, `漫威/DC`, `重磅评测`, `行业动态`) and score each article:
   - `S`: Major game announcements, GTA 6 / first-party showcase / platform policy changes / major studio news / 9–10 score reviews.
   - `A`: Strong trailers, notable release dates, high-interest rumors/leaks, popular movie/TV updates.
   - `B`: Niche updates, routine patches, opinion pieces.
   - `C`: Minor filler or low editorial priority.
5. For every `S` and `A` article (and clustered stories), call `update_article_triage(date, article_id, priority, topic_cluster, angle, tags)` so the web workbench renders priority badges and topic clusters immediately.
6. Produce a crisp Chinese Morning Brief listing:
   - Top 5 must-translate stories (with `#id`, title, and 1-line editorial angle)
   - Hot topic clusters with article counts
   - Any remaining unrecovered fetch failures needing manual paste rescue.
