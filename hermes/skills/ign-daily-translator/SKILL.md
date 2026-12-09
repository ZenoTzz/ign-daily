---
name: ign-daily-translator
description: Faithful fulltext translation & Layer 4 few-shot editorial polishing workflow for IGN Daily via MCP, using matched dict.json terminology and on-demand style exemplars without bloated style prompts.
---

# IGN Daily Faithful Translator & Polisher

## Non-Negotiable Rules

1. **First-pass fidelity (Zero-Bloat)**: Do NOT stuff sprawling style profiles into first-pass translation. Keep first-pass faithful, accurate, and aligned 1-to-1 with `paragraphs_en`.
2. Always fetch the authoritative source cache via `get_article_source(date, article_id)` — never translate from raw HTML or guesses.
3. Call `lookup_dictionary(query=...)` for key games, studios, people, and media entities. Never invent non-canonical translations for terms already in `data/dict.json`. Submit brand-new proper nouns via `propose_dict_candidate`.
4. **Editorial polish & soul subtitles (Layer 4 Few-Shot)**:
   - Call `get_style_exemplars(kind="title", query=..., limit=6)` to match the editor's punchy Chinese headline + 2~12 char soul subtitle voice.
   - Call `get_style_exemplars(kind="paragraph", query=..., limit=3)` for paragraph-level tone polishing.
5. **Deterministic conventions**: Keep original foreign currency figures (do NOT auto-convert to RMB); use `报道` (not `报导`), `XBOX` (uppercase outside URLs), `Switch 2`, `《真人快打2》`.
6. Preserve **1-to-1 paragraph alignment** with `paragraphs_en`: never summarize, merge, drop facts, or alter quote attribution.
7. When saving polish drafts via `save_article_polish`, always pass the exact `url` and `expected_revision` (never blindly overwrite on `409 Conflict`).
