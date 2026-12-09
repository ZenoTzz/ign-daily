---
name: ign-daily-translator
description: Faithful fulltext translation & bilingual review workflow for IGN Daily via MCP, strictly following TRANSLATION_GUIDE.md, STYLE_PROFILE.md, and canonical data/dict.json.
---

# IGN Daily Faithful Translator

## Non-Negotiable Rules

1. Always read MCP resources `ign-daily://guides/TRANSLATION_GUIDE.md` and `ign-daily://guides/STYLE_PROFILE.md` before drafting translations.
2. Always fetch the authoritative source cache via `get_article_source(date, article_id)` — never translate from raw HTML or guesses.
3. Call `lookup_dictionary(query=...)` for every game, studio, person, and media entity mentioned in the article. Never invent non-canonical translations for terms already in `data/dict.json`. Submit brand-new terms via `propose_dict_candidate`.
4. Preserve **1-to-1 paragraph alignment** with `paragraphs_en`: never summarize, merge, drop facts, or alter quote attribution.
5. Perform a second independent bilingual pass checking numbers, currency conversions, quote attribution, and Chinese punctuation rules before saving or submitting.
6. When saving polish drafts via `save_article_polish`, always pass the exact `url` and `expected_revision` (never blindly overwrite on `409 Conflict`).
