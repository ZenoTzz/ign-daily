---
name: ign-daily-style-learner
description: Analyze user-finalized web polish edits on IGN Daily, extract candidate terminology and recurring style preferences, and prepare actionable weekly review digests without silently mutating STYLE_PROFILE.md.
---

# IGN Daily Style Learner

## Procedure

1. Read `ign-daily://guides/STYLE_PROFILE.md` to know currently confirmed personal rules.
2. Inspect recent articles with polish drafts using `list_daily_articles` and `get_article_detail`.
3. Compare AI drafts against user-finalized polish drafts:
   - Identify recurring lexical replacements (e.g., preferred game/studio/slang renditions).
   - Identify phrasing/tone adjustments (e.g., tighter leads, natural Chinese idiom choices, punctuation).
4. For newly discovered proper nouns/terms not in `data/dict.json` (verified via `lookup_dictionary`), submit candidates with `propose_dict_candidate`.
5. Never silently rewrite `STYLE_PROFILE.md` from a single article; present recurring patterns (>=2 samples) in a clear weekly digest for explicit user approval.
