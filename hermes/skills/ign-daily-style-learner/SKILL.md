---
name: ign-daily-style-learner
description: Bridge Google Docs finalized articles and IGN Daily web polish edits via MCP, extract clean terminology candidates, refresh Layer 4 style exemplars, and apply approved learning decisions without bloating prompts.
---

# IGN Daily Style Learner (Zero-Bloat 4-Layer Architecture)

## Procedure

1. **Sync finalized articles from Google Docs (or web polish)**:
   - Read recent finalized Chinese articles (e.g., from the editor's Google Doc `每日新闻（IGN）02`).
   - Match each article to its `date` + `article_id` via `list_daily_articles`, then call `import_polished_article(date, article_id, title, subtitle, body, source="google_docs_hermes")`. This immediately updates `polished/` and Layer 4 `style-exemplars.json`.
2. **Extract high-precision terminology candidates (Layer 1)**:
   - Compare AI translations (`get_article_detail`) against user finalized drafts.
   - Verify each candidate proper noun via `lookup_dictionary(query=...)` so duplicates are skipped.
   - Submit clean English -> Chinese entity pairs via `propose_dict_candidate` (never silently write `data/dict.json`).
3. **Inspect exemplars & manage rules (Layers 3 & 4)**:
   - Use `get_style_exemplars(kind="all", query=...)` to inspect real title/subtitle & paragraph rewrites.
   - Only promote genuinely recurring, non-mechanical editorial patterns (not one-off edits and not deterministic fixes like `报导→报道` / `Xbox→XBOX`).
   - When the editor explicitly approves/rejects/archives a rule, apply it immediately via `apply_learning_decision(rule_id, decision, note)`.
4. **Never bloat first-pass prompts**:
   - Do NOT inject long rule lists or full `STYLE_PROFILE.md` into first-pass translation prompts; rely on Layer 1 matched dictionary terms + Layer 2 deterministic post-processing + on-demand Layer 4 few-shot exemplars.
