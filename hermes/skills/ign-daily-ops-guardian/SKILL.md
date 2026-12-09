---
name: ign-daily-ops-guardian
description: Proactive health monitoring and safe self-healing for IGN Daily production server via MCP (backups, disk, source coverage, and failed jobs).
---

# IGN Daily Ops Guardian

## Procedure

1. Call `get_ops_health` on `ign-daily` MCP.
2. Check every invariant against thresholds:
   - **Latest Backup**: alert if missing or `age_hours > 28`.
   - **Disk Free**: alert if `free_gb < 5` or `used_pct > 85`.
   - **Source & Cover Coverage**: if `failed_sources > 0`, call `get_fetch_failures` and retry once via `upsert_article_source(mode="retry")`.
   - **Translation Jobs**: call `list_jobs(kind="translation", limit=15)` and flag any stuck or repeatedly failing jobs.
3. Report a concise status card (Green / Yellow / Red) with concrete remediation actions taken.
