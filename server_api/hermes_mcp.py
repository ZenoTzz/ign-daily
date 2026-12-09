"""Hermes Agent & MCP v2 server mounted natively on IGN Daily FastAPI (/mcp).

Implements standard MCP JSON-RPC 2.0 over Streamable HTTP (POST /mcp) with:
- Dual authentication: existing user Bearer session token OR dedicated IGN_DAILY_MCP_TOKEN
  (plus optional read-only IGN_DAILY_MCP_READONLY_TOKEN).
- Explicit Read vs Scoped-Write tool separation with JSONL audit trail (data/mcp-audit.jsonl).
- Strict adherence to IGN Daily invariants (URL identity, revision locking, quality gates).
"""
from __future__ import annotations

import hmac
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request

try:
    from fastapi.responses import JSONResponse
except Exception:  # Dependency-free unit test stub compatibility
    class JSONResponse(dict):  # type: ignore[no-redef]
        def __init__(self, content: Any, status_code: int = 200) -> None:
            super().__init__(content)
            self.body = content
            self.status_code = status_code

CST = timezone(timedelta(hours=8))
MCP_PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "ign-daily-mcp", "version": "2.0.0"}

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "list_daily_articles",
        "scope": "read",
        "description": "List IGN Daily articles for a news date (YYYY-MM-DD), including cn_title, en_title, source_status, translation_status, cover_image, and triage fields.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "News date YYYY-MM-DD (defaults to latest available)"},
                "status": {"type": "string", "description": "Optional filter: none|requested|needs_review|done|failed_source"},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
            },
        },
    },
    {
        "name": "get_article_source",
        "scope": "read",
        "description": "Read the cached English source (body_en, paragraphs_en, cover_image, images) for a specific article.",
        "inputSchema": {
            "type": "object",
            "required": ["date", "article_id"],
            "properties": {
                "date": {"type": "string"},
                "article_id": {"type": "integer", "minimum": 1},
            },
        },
    },
    {
        "name": "get_article_detail",
        "scope": "read",
        "description": "Read the full translation and optional polish draft for an article.",
        "inputSchema": {
            "type": "object",
            "required": ["date", "article_id"],
            "properties": {
                "date": {"type": "string"},
                "article_id": {"type": "integer", "minimum": 1},
            },
        },
    },
    {
        "name": "get_fetch_failures",
        "scope": "read",
        "description": "List articles on a given news date that are missing a valid source cache or cover image.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "News date YYYY-MM-DD (defaults to latest available)"},
            },
        },
    },
    {
        "name": "lookup_dictionary",
        "scope": "read",
        "description": "Search canonical terminology in data/dict.json by English or Chinese substring.",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "category": {"type": "string", "default": ""},
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
            },
        },
    },
    {
        "name": "list_jobs",
        "scope": "read",
        "description": "List recent translation jobs and their per-article progress/errors.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "default": "translation"},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
            },
        },
    },
    {
        "name": "get_runtime_configuration",
        "scope": "read",
        "description": "Read non-secret runtime automation-config.json (model routing, owners, compare models).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_ops_health",
        "scope": "read",
        "description": "Return live server health: today's source/cover/translation coverage, disk space, latest backup age, media cache, and active jobs.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_style_exemplars",
        "scope": "read",
        "description": "Retrieve top matching real editorial few-shot exemplars (title+subtitle rewrites and paragraph rewrites) from data/learning/style-exemplars.json without bloating prompts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["all", "title", "paragraph"], "default": "all"},
                "query": {"type": "string", "default": "", "description": "Optional English/Chinese context for relevance ranking"},
                "limit": {"type": "integer", "default": 6, "minimum": 1, "maximum": 50},
            },
        },
    },
    {
        "name": "upsert_article_source",
        "scope": "write",
        "description": "Retry automatic FeedBurner/source fetch or write a clean English source body and cover_image for an article.",
        "inputSchema": {
            "type": "object",
            "required": ["date", "article_id"],
            "properties": {
                "date": {"type": "string"},
                "article_id": {"type": "integer", "minimum": 1},
                "mode": {"type": "string", "enum": ["retry", "manual"], "default": "retry"},
                "body_en": {"type": "string"},
                "title_en": {"type": "string"},
                "cover_image": {"type": "string"},
            },
        },
    },
    {
        "name": "update_article_triage",
        "scope": "write",
        "description": "Attach editorial triage metadata (priority S/A/B/C, topic_cluster, angle, tags) to an article in index.json.",
        "inputSchema": {
            "type": "object",
            "required": ["date", "article_id"],
            "properties": {
                "date": {"type": "string"},
                "article_id": {"type": "integer", "minimum": 1},
                "priority": {"type": "string", "enum": ["S", "A", "B", "C"]},
                "topic_cluster": {"type": "string"},
                "angle": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "request_translation",
        "scope": "write",
        "description": "Queue or trigger fulltext translation for one or more articles with strict URL identity verification.",
        "inputSchema": {
            "type": "object",
            "required": ["date", "ids", "expected_urls"],
            "properties": {
                "date": {"type": "string"},
                "ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
                "expected_urls": {"type": "object", "additionalProperties": {"type": "string"}},
            },
        },
    },
    {
        "name": "propose_dict_candidate",
        "scope": "write",
        "description": "Submit a new terminology candidate to the pending review queue without overwriting canonical dict.json.",
        "inputSchema": {
            "type": "object",
            "required": ["en", "cn", "category"],
            "properties": {
                "en": {"type": "string"},
                "cn": {"type": "string"},
                "category": {"type": "string"},
                "note": {"type": "string", "default": ""},
            },
        },
    },
    {
        "name": "save_article_polish",
        "scope": "write",
        "description": "Save a revision-checked polish draft for an article (returns 409 on revision conflict).",
        "inputSchema": {
            "type": "object",
            "required": ["date", "article_id", "url", "body"],
            "properties": {
                "date": {"type": "string"},
                "article_id": {"type": "integer", "minimum": 1},
                "url": {"type": "string"},
                "expected_revision": {"type": ["string", "null"]},
                "title": {"type": "string", "default": ""},
                "subtitle": {"type": "string", "default": ""},
                "summary": {"type": "string", "default": ""},
                "body": {"type": "string"},
            },
        },
    },
    {
        "name": "import_polished_article",
        "scope": "write",
        "description": "Import a finalized Chinese article (e.g. from Google Docs) for a dated IGN Daily article and immediately update Layer 4 style exemplars and learning observations.",
        "inputSchema": {
            "type": "object",
            "required": ["date", "article_id", "body"],
            "properties": {
                "date": {"type": "string"},
                "article_id": {"type": "integer", "minimum": 1},
                "title": {"type": "string", "default": ""},
                "subtitle": {"type": "string", "default": ""},
                "body": {"type": "string"},
                "source": {"type": "string", "default": "google_docs_hermes"},
            },
        },
    },
    {
        "name": "apply_learning_decision",
        "scope": "write",
        "description": "Immediately accept, limit, observe, reject, or archive a learning rule or observation in active-rules.json and weekly/latest.json.",
        "inputSchema": {
            "type": "object",
            "required": ["rule_id", "decision"],
            "properties": {
                "rule_id": {"type": "string"},
                "decision": {"type": "string", "enum": ["accept", "limit", "reject", "observe", "archive"]},
                "note": {"type": "string", "default": ""},
                "week_id": {"type": "string", "default": ""},
            },
        },
    },
]

TOOL_BY_NAME = {spec["name"]: spec for spec in TOOL_SPECS}


def _latest_date(app_dir: Path) -> str:
    dates = sorted(p.name for p in (app_dir / "data").glob("20??-??-??") if (p / "index.json").is_file())
    if not dates:
        return datetime.now(CST).strftime("%Y-%m-%d")
    return dates[-1]


def _audit_mcp_call(app_dir: Path, actor: str, scope: str, tool: str, args: dict[str, Any], ok: bool, error: str = "") -> None:
    log_path = app_dir / "data" / "mcp-audit.jsonl"
    record = {
        "time_cn": datetime.now(CST).isoformat(timespec="seconds"),
        "actor": actor,
        "scope": scope,
        "tool": tool,
        "args_keys": sorted(args.keys()),
        "ok": ok,
        "error": error[:200] if error else "",
    }
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _authenticate_mcp(request: Request, core: Any) -> tuple[str, set[str], Any]:
    auth = (request.headers.get("Authorization") or "").strip()
    token = ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    elif request.headers.get("X-MCP-Token"):
        token = request.headers.get("X-MCP-Token", "").strip()

    if not token:
        try:
            user = core.current_user(
                ign_daily_session=request.cookies.get(core.SESSION_COOKIE),
                authorization=request.headers.get("Authorization"),
            )
            return str(user["username"]), {"read", "write"}, user
        except HTTPException:
            raise HTTPException(status_code=401, detail="Missing MCP Bearer token")

    rw_secret = os.environ.get("IGN_DAILY_MCP_TOKEN", "").strip()
    ro_secret = os.environ.get("IGN_DAILY_MCP_READONLY_TOKEN", "").strip()

    if rw_secret and hmac.compare_digest(token, rw_secret):
        pseudo_user = {"username": "hermes-agent", "id": 0}
        return "hermes-agent", {"read", "write"}, pseudo_user
    if ro_secret and hmac.compare_digest(token, ro_secret):
        pseudo_user = {"username": "hermes-readonly", "id": 0}
        return "hermes-readonly", {"read"}, pseudo_user

    try:
        user = core.current_user(
            ign_daily_session=request.cookies.get(core.SESSION_COOKIE),
            authorization=request.headers.get("Authorization"),
        )
        return str(user["username"]), {"read", "write"}, user
    except HTTPException as exc:
        raise HTTPException(status_code=401, detail="Invalid MCP token") from exc


def _make_model(cls: Any, **kwargs: Any) -> Any:
    try:
        return cls(**kwargs)
    except TypeError:
        obj = cls()
        for k, v in kwargs.items():
            setattr(obj, k, v)
        return obj


def _execute_tool(name: str, args: dict[str, Any], scopes: set[str], user: Any, core: Any, workbench: Any) -> Any:
    spec = TOOL_BY_NAME.get(name)
    if not spec:
        raise ValueError(f"Unknown MCP tool: {name}")
    needed_scope = spec["scope"]
    if needed_scope not in scopes:
        raise PermissionError(f"Tool '{name}' requires '{needed_scope}' scope")

    app_dir: Path = core.APP_DIR

    if name == "list_daily_articles":
        date = core.validate_article_date(args.get("date") or _latest_date(app_dir))
        idx_path = app_dir / "data" / date / "index.json"
        if not idx_path.is_file():
            return {"date": date, "total": 0, "articles": []}
        arts = core.read_json(idx_path, {}).get("articles", [])
        status_filter = str(args.get("status") or "").strip()
        if status_filter == "failed_source":
            arts = [a for a in arts if a.get("source_status") == "failed" or not (app_dir / "data" / date / "sources" / f"{int(a.get('id', 0)):02d}.json").is_file()]
        elif status_filter:
            arts = [a for a in arts if a.get("translation_status") == status_filter]
        limit = max(1, min(200, int(args.get("limit") or 50)))
        return {"date": date, "total": len(arts), "articles": arts[:limit]}

    if name == "get_article_source":
        date = core.validate_article_date(args["date"])
        aid = workbench._validate_article_id(int(args["article_id"]))
        src_path = app_dir / "data" / date / "sources" / f"{aid:02d}.json"
        if not src_path.is_file():
            raise FileNotFoundError(f"Source cache missing for {date} #{aid}")
        return core.read_json(src_path, {})

    if name == "get_article_detail":
        date = core.validate_article_date(args["date"])
        aid = workbench._validate_article_id(int(args["article_id"]))
        trans_path = app_dir / "data" / date / "translations" / f"{aid:02d}.json"
        polish_path = app_dir / "data" / date / "polished" / f"{aid:02d}.json"
        return {
            "date": date,
            "article_id": aid,
            "translation": core.read_json(trans_path, None) if trans_path.is_file() else None,
            "polish": core.read_json(polish_path, None) if polish_path.is_file() else None,
        }

    if name == "get_fetch_failures":
        date = core.validate_article_date(args.get("date") or _latest_date(app_dir))
        idx_path = app_dir / "data" / date / "index.json"
        arts = core.read_json(idx_path, {}).get("articles", []) if idx_path.is_file() else []
        failures = []
        for a in arts:
            aid = int(a.get("id", 0) or 0)
            has_src = (app_dir / "data" / date / "sources" / f"{aid:02d}.json").is_file()
            if not has_src or not a.get("cover_image") or a.get("source_status") == "failed":
                failures.append({
                    "id": aid,
                    "en_title": a.get("en_title"),
                    "url": a.get("url"),
                    "has_source": has_src,
                    "has_cover": bool(a.get("cover_image")),
                    "source_status": a.get("source_status"),
                    "source_error": a.get("source_error"),
                })
        return {"date": date, "count": len(failures), "failures": failures}

    if name == "lookup_dictionary":
        q = str(args.get("query") or "").strip().lower()
        cat_filter = str(args.get("category") or "").strip()
        limit = max(1, min(100, int(args.get("limit") or 20)))
        d = core.read_json(app_dir / "data" / "dict.json", {})
        hits = []
        for cat, entries in d.items():
            if cat == "_meta" or not isinstance(entries, dict):
                continue
            if cat_filter and cat != cat_filter:
                continue
            for en, cn in entries.items():
                if q in en.lower() or (isinstance(cn, str) and q in cn.lower()):
                    hits.append({"category": cat, "en": en, "cn": cn})
                    if len(hits) >= limit:
                        return {"count": len(hits), "matches": hits}
        return {"count": len(hits), "matches": hits}

    if name == "list_jobs":
        kind = args.get("kind") or "translation"
        limit = max(1, min(50, int(args.get("limit") or 10)))
        return core.list_jobs(kind=kind, limit=limit, user=user)

    if name == "get_runtime_configuration":
        return core.read_json(app_dir / "data" / "automation-config.json", {})

    if name == "get_ops_health":
        # Invoke registered ops_health logic directly
        return workbench._ops_health_impl(core)

    if name == "get_style_exemplars":
        return workbench._learning_exemplars_impl(
            core,
            kind=str(args.get("kind") or "all"),
            query=str(args.get("query") or ""),
            limit=int(args.get("limit") or 6),
        )

    if name == "upsert_article_source":
        req = _make_model(
            workbench.SourceRescueRequest,
            mode=args.get("mode", "retry"),
            body_en=args.get("body_en", ""),
            title_en=args.get("title_en", ""),
            cover_image=args.get("cover_image", ""),
            images=[],
        )
        return workbench._rescue_source_impl(args["date"], int(args["article_id"]), req, core)

    if name == "update_article_triage":
        req = _make_model(
            workbench.TriageUpdateRequest,
            priority=args.get("priority"),
            topic_cluster=args.get("topic_cluster"),
            angle=args.get("angle"),
            tags=args.get("tags"),
        )
        return workbench._update_triage_impl(args["date"], int(args["article_id"]), req, core)

    if name == "request_translation":
        req = _make_model(
            core.TranslationRequest,
            date=args["date"],
            ids=[int(x) for x in args["ids"]],
            expected_urls={str(k): str(v) for k, v in (args.get("expected_urls") or {}).items()},
            trigger_workflow=None,
        )
        return core.request_translation(req, user=user)

    if name == "propose_dict_candidate":
        req = _make_model(
            core.DictCandidateRequest,
            en=str(args["en"]),
            cn=str(args["cn"]),
            category=str(args["category"]),
            note=str(args.get("note") or "Proposed via Hermes MCP"),
        )
        return core.submit_dict_candidate(req, user=user)

    if name == "save_article_polish":
        req = _make_model(
            core.PolishWriteRequest,
            url=str(args["url"]),
            expected_revision=args.get("expected_revision"),
            title=str(args.get("title") or ""),
            subtitle=str(args.get("subtitle") or ""),
            summary=str(args.get("summary") or ""),
            body=str(args.get("body") or ""),
        )
        return core.put_article_polish(args["date"], int(args["article_id"]), req, user=user)

    if name == "import_polished_article":
        return workbench._import_polished_article_impl(
            date=str(args["date"]),
            article_id=int(args["article_id"]),
            title=str(args.get("title") or ""),
            subtitle=str(args.get("subtitle") or ""),
            body=str(args.get("body") or ""),
            source=str(args.get("source") or "google_docs_hermes"),
            username=str(user.get("username") if isinstance(user, dict) else user["username"]),
            core=core,
        )

    if name == "apply_learning_decision":
        req = _make_model(
            workbench.LearningDecisionRequest,
            rule_id=str(args["rule_id"]),
            decision=str(args["decision"]),
            note=str(args.get("note") or ""),
            week_id=str(args.get("week_id") or ""),
        )
        return workbench._apply_learning_decision_impl(
            req,
            str(user.get("username") if isinstance(user, dict) else user["username"]),
            core,
        )

    raise ValueError(f"Unhandled tool: {name}")


def register_hermes_mcp_routes(app: FastAPI, core: Any, workbench: Any) -> None:
    """Mount standard Streamable HTTP MCP endpoints (/mcp & /mcp/manifest) for Hermes Agent."""

    @app.get("/mcp/manifest")
    def mcp_manifest(request: Request) -> dict[str, Any]:
        actor, scopes, _ = _authenticate_mcp(request, core)
        visible = [
            {k: v for k, v in t.items() if k != "scope"} | {"scope": t["scope"]}
            for t in TOOL_SPECS
            if t["scope"] in scopes
        ]
        return {
            "ok": True,
            "server": SERVER_INFO,
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "actor": actor,
            "scopes": sorted(scopes),
            "tools": visible,
        }

    @app.post("/mcp")
    async def mcp_rpc(request: Request) -> JSONResponse:
        actor, scopes, user = _authenticate_mcp(request, core)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)

        req_id = body.get("id")
        method = body.get("method")
        params = body.get("params") or {}

        if method == "initialize":
            return JSONResponse({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                },
            })

        if method in ("notifications/initialized", "ping"):
            return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {}})

        if method == "tools/list":
            tools = [
                {
                    "name": t["name"],
                    "description": f"[{t['scope']}] {t['description']}",
                    "inputSchema": t["inputSchema"],
                    "annotations": {
                        "readOnlyHint": t["scope"] == "read",
                        "destructiveHint": False,
                    },
                }
                for t in TOOL_SPECS
                if t["scope"] in scopes
            ]
            return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}})

        if method == "resources/list":
            resources = [
                {"uri": "ign-daily://guides/AGENTS.md", "name": "AGENTS.md", "mimeType": "text/markdown"},
                {"uri": "ign-daily://guides/TRANSLATION_GUIDE.md", "name": "TRANSLATION_GUIDE.md", "mimeType": "text/markdown"},
                {"uri": "ign-daily://guides/STYLE_PROFILE.md", "name": "STYLE_PROFILE.md", "mimeType": "text/markdown"},
                {"uri": "ign-daily://config/automation-config.json", "name": "automation-config.json", "mimeType": "application/json"},
            ]
            return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {"resources": resources}})

        if method == "resources/read":
            uri = str(params.get("uri") or "")
            allowed_map = {
                "ign-daily://guides/AGENTS.md": (core.APP_DIR / "AGENTS.md", "text/markdown"),
                "ign-daily://guides/TRANSLATION_GUIDE.md": (core.APP_DIR / "TRANSLATION_GUIDE.md", "text/markdown"),
                "ign-daily://guides/STYLE_PROFILE.md": (core.APP_DIR / "STYLE_PROFILE.md", "text/markdown"),
                "ign-daily://config/automation-config.json": (core.APP_DIR / "data" / "automation-config.json", "application/json"),
            }
            if uri not in allowed_map:
                return JSONResponse({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Resource not found"}})
            path, mime = allowed_map[uri]
            text = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
            return JSONResponse({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"contents": [{"uri": uri, "mimeType": mime, "text": text}]},
            })

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            spec = TOOL_BY_NAME.get(tool_name)
            try:
                result = _execute_tool(tool_name, tool_args, scopes, user, core, workbench)
                if spec and spec["scope"] == "write":
                    _audit_mcp_call(core.APP_DIR, actor, "write", tool_name, tool_args, ok=True)
                return JSONResponse({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                        "isError": False,
                    },
                })
            except Exception as exc:
                err_msg = getattr(exc, "detail", str(exc))
                if spec and spec["scope"] == "write":
                    _audit_mcp_call(core.APP_DIR, actor, "write", tool_name, tool_args, ok=False, error=str(err_msg))
                return JSONResponse({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(err_msg)}, ensure_ascii=False)}],
                        "isError": True,
                    },
                })

        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
