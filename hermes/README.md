# Hermes Agent Integration Guide for IGN Daily

IGN Daily 原生内置了面向 **Nous Research Hermes Agent** 的 **MCP v2 服务端**（Streamable HTTP JSON-RPC 2.0，挂载在 `https://igndaily.zenohy.uk/api/mcp`）以及 4 套标准 Procedural Skills 剧本。

## 1. 在服务器生成 Hermes 专用 MCP Token

在 Lightlayer 新加坡服务器（`/srv/ign-daily-api/.env`）中配置独立令牌（与网页登录密码隔离，支持读写分离）：

```bash
# 读写令牌（允许选题打分、补抓原文、提交翻译任务、提词库候选、保存润色稿）
IGN_DAILY_MCP_TOKEN=<32+ bytes random hex>

# 可选：只读令牌（仅允许查看文章、词库、任务与运维健康）
IGN_DAILY_MCP_READONLY_TOKEN=<32+ bytes random hex>
```

每次写入型 MCP 工具调用都会自动写入审计日志：`/srv/ign-daily/data/mcp-audit.jsonl`。

## 2. 在 `~/.hermes/config.yaml` 中一键接入

将以下配置添加到 Hermes Agent 的 `~/.hermes/config.yaml`：

```yaml
mcp_servers:
  ign-daily:
    url: https://igndaily.zenohy.uk/api/mcp
    transport: http
    headers:
      Authorization: "Bearer ${IGN_DAILY_MCP_TOKEN}"
```

然后在 Hermes 中执行 `/reload-mcp` 即可看到全部工具与规范资源（`ign-daily://guides/AGENTS.md`、`TRANSLATION_GUIDE.md`、`STYLE_PROFILE.md`）。

## 3. 随仓附带的 4 套 Hermes Skills（`hermes/skills/`）

将 `hermes/skills/` 下的目录链接或复制到 Hermes 的 skills 目录即可使用：

| Skill | 用途 | 推荐调度 |
|---|---|---|
| [ign-daily-morning-brief](skills/ign-daily-morning-brief/SKILL.md) | 每日早间巡检新入库新闻、补抓缺源项、按热点聚类与 S/A/B 分级并写回 `index.json` | 每日 08:15（北京时间） |
| [ign-daily-translator](skills/ign-daily-translator/SKILL.md) | 读取待译任务、词库与个人风格，执行忠实全文翻译与双语复核 | 按需或轮询 |
| [ign-daily-style-learner](skills/ign-daily-style-learner/SKILL.md) | 聚合每日网页定稿润色差异，提炼词库候选与风格观察周报 | 每日 23:00 / 每周日 |
| [ign-daily-ops-guardian](skills/ign-daily-ops-guardian/SKILL.md) | 监控备份新鲜度、磁盘余量、抓源成功率与失败任务，异常主动自愈或告警 | 每 6 小时 |

## 4. 安全护栏与不变量

- Hermes 通过 MCP 写入的所有数据，均走与网页端、iOS 端相同的 **URL 身份校验、revision 乐观锁、质量门禁与文件写锁**。
- MCP 端点无法读取 `.env`、私钥或直接修改服务器源码；只读 Token 会被严格拒绝任何 `write` scope 工具。
