# scripts/ — Production Script Index

本文件只回答“哪个脚本做什么、怎样调用”。业务步骤见 `AGENTS.md` 和对应任务手册，数据字段见 `data/README.md`。

## 首选入口

| 脚本 | 用途 | 常用命令 |
|---|---|---|
| `agent_doctor.py` | 仓库、文档链接、JSON、Python 和关键不变量检查 | `python scripts/agent_doctor.py` |
| `pre_push_check.py` | 翻译发布总校验（含 source alignment） | `python scripts/pre_push_check.py DATE` |
| `codex_job_client.py` | 查询、认领、更新服务器 Codex job | `python scripts/codex_job_client.py --help` |
| `git_push.py` | 使用环境中的 PAT 安全 pull/rebase/push | `python scripts/git_push.py` |
| `snapshot_runtime_to_github.py` | 服务器运行时白名单数据 → GitHub 数据快照 | `python scripts/snapshot_runtime_to_github.py --app-dir /srv/ign-daily` |

`git_push.py` 通过进程环境中的 HTTP header 传递 PAT，不把 token 放进远程 URL。PAT 来自未跟踪的 `.env` 或进程环境。

`snapshot_runtime_to_github.py` 使用一次性 clone，只复制日期目录、词库、日期索引和站点合规信息；不会复制翻译记忆、学习、用量、自动化、Google/Tencent 或部署配置，也不会删除 GitHub 中已有的历史文章。纯数据提交不会触发静态部署。

## RSS 与 source cache

| 脚本 | 输入 → 输出 |
|---|---|
| `ign_rss_incremental.py` | RSS → `index.json`、`need_titles.json`、`filtered_rss.json` |
| `article_cache.py` | 文章 URL → `sources/NN.json` 正文与图片缓存 |
| `rss_queue_check.py` | 检查 RSS/index/title queue 形状和新闻日窗口 |
| `fetch_exchange_rates.py` | 多源汇率 → `exchange_rates.json` |

生产定时 owner 是服务器 cron。GitHub workflow 是否定时必须直接查看 `.github/workflows/`；当前相关 workflow 主要作为手动入口。

生产 RSS worker 检查最近两个新闻日的原文和配图缓存缺口，不受翻译队列限制。每轮限制请求量和耗时，失败延迟重试，不覆盖有效缓存和译文。
IGN 文章页读取失败时，只从 IGN 公开 RSS 的同 URL 条目回退读取其发布的正文和配图；仅有描述或错误页时继续等待。
标题摘要必须从有效原文缓存生成，IGN 错误页不会送往模型。补抓会清除近期未成稿文章中明确描述错误页的摘要，按 URL 加回标题队列。
如需指定一个新闻日，可用 `python scripts/article_cache.py YYYY-MM-DD --repair-summaries --missing --limit 20`。
生产网络无法读取公开 RSS 时，可手动运行 Recover IGN source cache from public RSS workflow；
它传入同一公开 RSS 的临时快照，只匹配指定新闻日和 URL，不翻译正文，也不覆盖有效缓存。

## 翻译与校验

| 脚本 | 用途 |
|---|---|
| `translate_pipeline.py` | `--prep` 准备，`--post` 完整性检查和索引同步 |
| `prepare_codex_translation_batches.py` | 只读解析生产队列快照；按正文字符量分批，仅输出当前文章命中的词库/翻译记忆与高风险段落 |
| `translate_titles_deepseek.py` | API 标题/摘要 owner 处理 `need_titles.json` |
| `translate_fulltext_api.py` | API 忠实逐段翻译；一次生成后待人工质检，无模型修复或复核 |
| `translate_compare_api.py` | 手动多模型对比，只写 `comparisons/` |
| `api_translation_audit.py` | 正文词库、金额、段落、噪音审计 |
| `audit_doctor.py` | 对疑似审计误报作受控诊断 |
| `ensure_translation_media.py` | 从 source cache 补回译文封面和图片 |
| `normalize_currency_files.py` | 统一当天 index/translation/comparison 金额格式 |
| `post_translate_check.py` | 译文结构、媒体、标点和摘要检查 |
| `check_source_alignment.py` | 阻断正文段落遗漏、合并或英文锚点改写 |
| `check_currency.py` | 外币与人民币换算检查 |
| `enforce_dict_titles.py` | 首页标题词库检查 |
| `check_dict_fulltext.py` | 全文词库检查 |
| `douban_terms.py` | 影视新闻中仍保留英文的专名按需查询豆瓣公开页面，只生成待确认词条，不写正式词库；可用 `python scripts/douban_terms.py "Dave Bautista" --url https://movie.douban.com/celebrity/1014003/` 手动查询 |
| `translation_memory.py` | 管理用户明确确认的精确段落/引语译文；翻译时只检索当前文章命中 |
| `check_translation_memory.py` | 阻止已批准的相同英文出现不同中文 |
| `check_translation_quality.py` | 校验新译文的模型元数据、独立复核声明、数字与高置信度漏译风险 |

统一校验入口：

```bash
python scripts/pre_push_check.py YYYY-MM-DD
```

服务器 job 只包含当天部分文章时，使用隔离校验视图，避免其他历史稿件的既有问题阻断当前 job：

```bash
python scripts/pre_push_check.py YYYY-MM-DD --ids 10 38
```

`--ids` 仍会运行完整七项检查，但临时数据视图中只包含指定文章；它不会修改或隐藏真实日期目录。整日审计仍使用不带 `--ids` 的命令。

明确批准整段现有译文：

```bash
python scripts/translation_memory.py approve --date YYYY-MM-DD --article-id ID --paragraph N
```

批准一条直接引语时显式提供完整英文和标准中文，并使用 `--kind quote`。不要将模型候选或未经用户确认的普通润色直接批准。

不要单独跑其中一项后声称整批通过。

豆瓣补词是标题/正文生成后的旁路，不增加模型调用、不改写译文，也不把未经确认的结果注入提示词。
生产 worker 默认启用，`IGN_DAILY_DOUBAN_LOOKUP=0` 可关闭；本地/CI 运行默认关闭，显式设为 `1` 才联网。
每篇最多尝试一个英文词组，启发式识别并不保证发现全部专名；现有词库已收录的英文不查询。
所有 worker 共用 `data/douban-lookup-cache.json`：全局至少间隔 10 分钟，一次最多 3 个请求、每请求超时 3 秒，
无结果或访问受限后暂停 6 小时，成功结果缓存 30 天，最多保留 500 条缓存。
不携带登录 Cookie、不使用私有 API、不跟随登录/安全验证重定向、不轮换代理绕过限制。
候选沿用 `pending_dict`，`source=ai_guess` 表示尚未确认（不是声称名称由模型生成）；
`reference_source=douban`、`source_url`、`note` 保留出处，用户确认后才进入唯一正式词库并在后续文章命中注入。

## Google Docs 与学习

| 脚本 | 用途 |
|---|---|
| `sync_google_ign_doc.py` | 完成译文 → Google Docs；正常使用 `--incremental` |
| `import_google_docs_polish.py` | Google Docs 用户润色 → `polished/`，并刷新精确句段记忆 |
| `import_tencent_polish.py` | 历史腾讯文档 fallback |
| `rebuild_translation_memory.py` | 从已导入润色稿高置信对齐英文锚点；唯一译法批准、冲突译法隔离 |
| `nightly_polish_diff.py` | 原译/润色差异 → `diff_analysis.json` |
| `learning_quality.py` | 夜间学习 v2 的段落对齐、词库质量门禁与晋级状态机 |
| `prepare_codex_learning_review.py` | 把机械证据整理为 Codex 必须语义复核的队列 |
| `apply_codex_learning_review.py` | 校验并应用 Codex 的语义结论，不允许脚本直接晋级 |
| `migrate_learning_v2.py` | 可逆隔离旧版未经审核的低质量候选 |
| `test_miniprogram.py` | 微信小程序页面注册、WXML 结构和 tabBar 导航回归检查 |
| `nightly_style_api.py` | API 学习模式的证据池与周报 |
| `publish_weekly_learning_report.py` | 生成/刷新学习周报 |
| `generate_annotation_response.py` | 为学习页批注生成回复 |

Google OAuth 路径来自 `data/google-polish-config.json`，也可用：

- `IGN_DAILY_GOOGLE_CREDENTIALS_PATH`
- `IGN_DAILY_GOOGLE_TOKEN_PATH`

credentials 和 token 不得提交到 Git。`sync_google_ign_doc.py --replace-month` 是破坏性整月重建，仅在用户明确要求时使用。

## 自动化、用量与维护

| 脚本 | 用途 |
|---|---|
| `automation_guard.py` | OpenClaw 在写队列前检查实时 owner |
| `job_progress.py` | 翻译脚本写文章级进度文件 |
| `usage_logger.py` | 记录模型 token 和估算成本 |
| `deepseek_balance.py` | DeepSeek 端点才查询余额；其他 OpenAI-compatible 提供商安全跳过 |
| `record_deepseek_run_cost.py` | 余额快照完整时汇总一次运行的估算/实际扣费 |
| `rebuild_index_list.py` | 数据修复时重建日期索引 |
| `sync_translation_to_index.py` | 从译文回填 index 状态的维护工具 |
| `sync_dict_excel.py` | JSON 词库导出到 Excel |
| `check_encoding_health.py` | 检查真实 mojibake/替换字符 |

`data/usage/` 是旁路观测数据，记录失败不应阻断 RSS 或翻译主流程。

## 路径与环境

生产脚本通过 `common_paths.py` 从仓库位置推导根目录、`data/`、词库和汇率文件。

环境文件查找顺序以 `common_paths.env_paths()` 为准。新脚本不得再新增个人机器绝对路径；历史路径只存在于兼容 fallback 或 `scripts/legacy/`。

## 状态分类

- 生产：本文件列出的日常入口和 `.github/workflows/` / 服务器 ops 调用脚本。
- 维护：`normalize_*`、`rebuild_*`、`sync_*` 等明确按需工具。
- 测试：`test_*.py`。
- 历史：`scripts/legacy/`，不得接入 cron、API 或日常翻译。

删除或合并脚本前先搜索调用方：

```bash
rg -n "script_name.py" .github server_api scripts *.md docs data/README.md
```
