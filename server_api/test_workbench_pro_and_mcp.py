"""Dependency-free regression tests for workbench_pro and hermes_mcp extensions."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from test_ign_daily_api_helpers import load_api  # noqa: E402


class WorkbenchProAndHermesMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.api_dir = self.root / "api"
        self.day_dir = self.repo / "data" / "2026-12-09"
        (self.day_dir / "sources").mkdir(parents=True, exist_ok=True)
        (self.day_dir / "translations").mkdir(parents=True, exist_ok=True)
        (self.day_dir / "polished").mkdir(parents=True, exist_ok=True)
        self.api_dir.mkdir(parents=True, exist_ok=True)

        self.article_url = "https://www.ign.com/articles/gta-6-test-story"
        (self.day_dir / "index.json").write_text(
            json.dumps({
                "date": "2026-12-09",
                "total": 1,
                "articles": [{
                    "id": 1,
                    "en_title": "GTA 6 Test Story",
                    "cn_title": "《GTA 6》测试新闻",
                    "summary": "测试摘要",
                    "url": self.article_url,
                    "publish_time_cn": "2026-12-09 07:30",
                    "cover_image": "",
                    "translation_status": "done",
                    "translation_path": "translations/01.json",
                    "source_status": "failed",
                }],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.day_dir / "translations" / "01.json").write_text(
            json.dumps({
                "id": 1,
                "url": self.article_url,
                "en_title": "GTA 6 Test Story",
                "cn_title": "《GTA 6》测试新闻",
                "subtitle": "副标题",
                "paragraphs": [
                    {"en": "Rockstar Games confirmed GTA 6 news.", "cn": "R星确认了《GTA 6》的消息。"},
                    {"en": "Release details follow soon.", "cn": "发售详情将很快公布。"},
                ],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.repo / "data" / "dict.json").write_text(
            json.dumps({"_meta": {}, "games": {"Grand Theft Auto VI": "侠盗猎车手6"}, "companies": {"Rockstar Games": "R星"}}, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.repo / "data" / "automation-config.json").write_text(
            json.dumps({"title_translator": "api", "fulltext_translator": "api", "nightly_learner": "hermes"}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.api = load_api(
            self.repo,
            self.api_dir,
            {
                "IGN_DAILY_STORAGE_MODE": "local",
                "IGN_DAILY_MCP_TOKEN": "test-hermes-rw-token",
                "IGN_DAILY_MCP_READONLY_TOKEN": "test-hermes-ro-token",
            },
        )
        self.api.init_db()
        self.workbench_pro = self.api._workbench_pro
        self.hermes_mcp = self.api._hermes_mcp
        self.user = {"username": "tester", "id": 1}

    def test_media_proxy_allowlist_blocks_ssrf(self) -> None:
        self.assertFalse(self.workbench_pro.is_allowed_media_url("http://127.0.0.1/secret.jpg"))
        self.assertFalse(self.workbench_pro.is_allowed_media_url("https://evil.com/ignimgs.com/a.jpg"))
        self.assertFalse(self.workbench_pro.is_allowed_media_url("https://assets-prd.ignimgs.com/not-an-image.html"))
        self.assertTrue(self.workbench_pro.is_allowed_media_url("https://assets-prd.ignimgs.com/2026/12/09/pic.jpg?width=1280"))

    def test_manual_source_rescue_triage_and_learning_flywheel(self) -> None:
        # 1. Manual source rescue
        rescue_req = self.workbench_pro.SourceRescueRequest()
        rescue_req.mode = "manual"
        rescue_req.body_en = (
            "Rockstar Games has officially unveiled new details about GTA 6 today.\n\n"
            "The game launches worldwide with enhanced graphics and new gameplay features."
        )
        rescue_req.title_en = "GTA 6 Test Story"
        rescue_req.cover_image = "https://assets-prd.ignimgs.com/2026/12/09/gta6.jpg"
        rescue_req.images = []
        res = self.workbench_pro._rescue_source_impl("2026-12-09", 1, rescue_req, self.api)
        self.assertTrue(res["ok"])
        self.assertEqual(res["source"]["extractor_version"], "manual_rescue_v1")
        self.assertTrue((self.day_dir / "sources" / "01.json").is_file())
        updated_index = json.loads((self.day_dir / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(updated_index["articles"][0]["cover_image"], "https://assets-prd.ignimgs.com/2026/12/09/gta6.jpg")
        self.assertEqual(updated_index["articles"][0]["source_status"], "cached")

        # 2. Triage metadata
        triage_req = self.workbench_pro.TriageUpdateRequest()
        triage_req.priority = "S"
        triage_req.topic_cluster = "GTA 6"
        triage_req.angle = "重磅更新"
        triage_req.tags = ["GTA 6", "R星"]
        tr = self.workbench_pro._update_triage_impl("2026-12-09", 1, triage_req, self.api)
        self.assertEqual(tr["article"]["triage_priority"], "S")
        self.assertEqual(tr["article"]["topic_cluster"], "GTA 6")

        # 3. Real-time learning diff flywheel
        orig_trans = json.loads((self.day_dir / "translations" / "01.json").read_text(encoding="utf-8"))
        learning = self.workbench_pro._record_polish_learning_diff(
            self.repo,
            "2026-12-09",
            1,
            self.article_url,
            orig_trans,
            {"title": "《GTA 6》最新重磅消息确认", "body": "R星刚刚确认了《GTA 6》的最新动态。\n\n发售详情将很快公布。"},
            "tester",
        )
        self.assertTrue(learning["recorded"])
        self.assertEqual(learning["changed_count"], 2)
        self.assertTrue((self.repo / "data" / "learning" / "daily" / "2026-12-09.json").is_file())
        weekly = json.loads((self.repo / "data" / "learning" / "weekly" / "latest.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(weekly["summary"]["web_finalized_articles"], 1)

    def test_hermes_mcp_tools_scope_and_audit(self) -> None:
        # Read tool allowed with read-only scope
        listed = self.hermes_mcp._execute_tool("list_daily_articles", {"date": "2026-12-09"}, {"read"}, self.user, self.api, self.workbench_pro)
        self.assertEqual(listed["total"], 1)

        # Write tool denied with read-only scope
        with self.assertRaises(PermissionError):
            self.hermes_mcp._execute_tool(
                "update_article_triage",
                {"date": "2026-12-09", "article_id": 1, "priority": "A"},
                {"read"},
                self.user,
                self.api,
                self.workbench_pro,
            )

        # Write tool succeeds with read+write scope
        res = self.hermes_mcp._execute_tool(
            "update_article_triage",
            {"date": "2026-12-09", "article_id": 1, "priority": "A", "topic_cluster": "GTA 6"},
            {"read", "write"},
            self.user,
            self.api,
            self.workbench_pro,
        )
        self.assertEqual(res["article"]["triage_priority"], "A")

        # Dictionary lookup & ops health
        hits = self.hermes_mcp._execute_tool("lookup_dictionary", {"query": "Rockstar"}, {"read"}, self.user, self.api, self.workbench_pro)
        self.assertEqual(hits["count"], 1)
        health = self.hermes_mcp._execute_tool("get_ops_health", {}, {"read"}, self.user, self.api, self.workbench_pro)
        self.assertEqual(health["today"]["total"], 1)

    def test_learning_closure_and_new_mcp_tools(self) -> None:
        # 1. Import polished article via Hermes MCP -> populates Layer 4 style-exemplars.json
        imp = self.hermes_mcp._execute_tool(
            "import_polished_article",
            {
                "date": "2026-12-09",
                "article_id": 1,
                "title": "《GTA 6》终极情报确认",
                "subtitle": "真不跳票了？",
                "body": "R星刚刚确认了《GTA 6》的重磅消息。\n\n发售详情将很快公布。",
            },
            {"read", "write"},
            self.user,
            self.api,
            self.workbench_pro,
        )
        self.assertTrue(imp["ok"])
        self.assertEqual(imp["draft"]["subtitle"], "真不跳票了？")

        # 2. Retrieve style exemplars via Hermes MCP
        exs = self.hermes_mcp._execute_tool(
            "get_style_exemplars",
            {"kind": "title", "query": "GTA 6", "limit": 5},
            {"read"},
            self.user,
            self.api,
            self.workbench_pro,
        )
        self.assertTrue(exs["ok"])
        self.assertGreaterEqual(len(exs["title_exemplars"]), 1)
        self.assertEqual(exs["title_exemplars"][0]["user_subtitle"], "真不跳票了？")

        # 3. Apply learning decision immediately via Hermes MCP
        dec = self.hermes_mcp._execute_tool(
            "apply_learning_decision",
            {
                "rule_id": "rule-test-1",
                "decision": "accept",
                "note": "标题保持精炼，避免冗长副句",
            },
            {"read", "write"},
            self.user,
            self.api,
            self.workbench_pro,
        )
        self.assertTrue(dec["ok"])
        self.assertEqual(dec["active_rules_count"], 1)

        # Archive that rule immediately
        arc = self.hermes_mcp._execute_tool(
            "apply_learning_decision",
            {"rule_id": "rule-test-1", "decision": "archive"},
            {"read", "write"},
            self.user,
            self.api,
            self.workbench_pro,
        )
        self.assertTrue(arc["ok"])
        self.assertEqual(arc["active_rules_count"], 0)

        # 4. Run deterministic learning refresh
        ref = self.workbench_pro._run_learning_refresh_impl(self.api)
        self.assertTrue(ref["ok"])
        self.assertGreaterEqual(ref["title_exemplars"], 1)

    def test_models_status_masks_keys_and_test_endpoint(self) -> None:
        secret = "sk-test-secret-value-1234567890abcd"
        (self.repo / ".env").write_text(
            f"APIKEY_FAN_GEMINI_KEY={secret}\n",
            encoding="utf-8",
        )
        (self.repo / "data" / "automation-config.json").write_text(
            json.dumps({
                "title_translator": "api",
                "fulltext_translator": "api",
                "api_title_preset": "gemini-4-neon",
                "api_fulltext_preset": "gemini-4-neon",
                "api_title_thinking": "medium",
                "api_fulltext_thinking": "medium",
                "api_models": [
                    {"id": "gemini-4-neon", "label": "Gemini 4 Neon", "model": "gemini-4-neon", "base_url": "https://api.apikey.fan/v1", "api_key_env": "APIKEY_FAN_GEMINI_KEY", "default_thinking": "medium"},
                    {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5", "model": "claude-sonnet-5-5", "base_url": "https://api.apikey.fan/v1", "api_key_env": "APIKEY_FAN_CLAUDE_KEY", "default_thinking": "disabled"},
                ],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        routes: dict[str, object] = {}

        class _CaptureApp:
            def _reg(self, path: str, **_kwargs):
                def _wrap(fn):
                    routes[path] = fn
                    return fn
                return _wrap

            get = post = put = delete = _reg

        self.workbench_pro.register_workbench_pro_routes(_CaptureApp(), self.api)
        self.assertIn("/models/status", routes)
        self.assertIn("/models/test", routes)
        with patch.dict(os.environ, {"APIKEY_FAN_CLAUDE_KEY": ""}, clear=False):
            status = routes["/models/status"](user=self.user)
        self.assertTrue(status["ok"])
        serialized = json.dumps(status, ensure_ascii=False)
        self.assertNotIn(secret, serialized)
        ready_by_id = {p["id"]: p["ready"] for p in status["presets"]}
        self.assertTrue(ready_by_id["gemini-4-neon"])
        self.assertFalse(ready_by_id["claude-sonnet-5-5"])

        import types as _types
        req_obj = _types.SimpleNamespace(preset_id="gemini-4-neon", model="", base_url="", api_key_env="", thinking="medium")
        with patch.object(self.workbench_pro, "_call_chat_completions_with_meta", return_value=('{"ok": true}', {"prompt_tokens": 5, "completion_tokens": 4, "_finish_reason": "stop"})):
            res = routes["/models/test"](
                req_obj,
                user=self.user,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["model"], "gemini-4-neon")
        self.assertEqual(res["thinking"], "medium")
        self.assertEqual(res["finish_reason"], "stop")


if __name__ == "__main__":
    unittest.main()
