#!/usr/bin/env python3
"""Helpers for selecting OpenAI-compatible provider credentials."""
from __future__ import annotations

from collections.abc import Mapping
import os
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit


GENERIC_REASONING_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
OPENAI_REASONING_MODEL_RE = re.compile(r"^gpt-(?:5\.6|6(?:\.\d+)?)(?:-|$)")
GEMINI_MODEL_RE = re.compile(r"^gemini(?:-|$)")
CLAUDE_MODEL_RE = re.compile(r"^claude(?:-|$)")
DEEPSEEK_MODEL_RE = re.compile(r"^deepseek(?:-|$)")
SAFE_KEY_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
FORBIDDEN_KEY_ENV_PARTS = ("ADMIN", "PASSWORD", "COOKIE", "PAT", "GITHUB", "WECHAT", "MCP", "TOKEN", "SECRET")

KNOWN_KEY_SLOTS: tuple[tuple[str, str], ...] = (
    ("APIKEY_FAN_GEMINI_KEY", "APIKEY.FAN Gemini 特价 (1x)"),
    ("APIKEY_FAN_OPENAI_KEY", "APIKEY.FAN OpenAI / Codex Lite (0.5x)"),
    ("APIKEY_FAN_CLAUDE_KEY", "APIKEY.FAN Claude Max 外接版 (2.5x)"),
    ("APIKEY_FAN_DEEPSEEK_KEY", "APIKEY.FAN DeepSeek 大厂直供 (0.5x)"),
    ("DEEPSEEK_API_KEY", "DeepSeek 官方直连"),
    ("TRANSLATOR_API_KEY", "通用默认 Key"),
)


def provider_from_base_url(base_url: str) -> str:
    value = (base_url or "").lower()
    if "generativelanguage.googleapis.com" in value or "googleapis.com" in value:
        return "gemini"
    if "deepseek" in value:
        return "deepseek"
    return "generic"


def chat_completions_endpoint(base_url: str) -> str:
    """Return the Chat Completions endpoint for an OpenAI-compatible base URL.

    Accept both a normal API root (``.../v1``) and an already-complete endpoint
    so configuration can be copied from either a provider guide or an existing
    deployment without producing a doubled path.
    """
    value = (base_url or "").strip()
    if not value:
        return "/chat/completions"
    parts = urlsplit(value)
    path = parts.path.rstrip("/")
    if path.casefold().endswith("/chat/completions"):
        final_path = path
    else:
        final_path = f"{path}/chat/completions" if path else "/chat/completions"
    return urlunsplit((parts.scheme, parts.netloc, final_path, parts.query, parts.fragment))


def anthropic_messages_endpoint(base_url: str) -> str:
    """Return the Anthropic Messages endpoint for a direct or relay base URL."""
    value = (base_url or "").strip()
    if not value:
        return "/v1/messages"
    parts = urlsplit(value)
    path = parts.path.rstrip("/")
    low = path.casefold()
    if low.endswith("/messages"):
        final_path = path
    elif low.endswith("/chat/completions"):
        final_path = path[: -len("/chat/completions")] + "/messages"
    elif low.endswith("/v1"):
        final_path = f"{path}/messages"
    else:
        final_path = f"{path}/v1/messages" if path else "/v1/messages"
    return urlunsplit((parts.scheme, parts.netloc, final_path, parts.query, parts.fragment))


def is_openai_reasoning_model(model: str) -> bool:
    """Whether the configured GPT model uses reasoning Chat Completions fields."""
    value = (model or "").strip().casefold()
    return bool(OPENAI_REASONING_MODEL_RE.match(value))


def is_gemini_model(model: str) -> bool:
    """Whether the configured model belongs to Google's Gemini family."""
    value = (model or "").strip().casefold()
    return bool(GEMINI_MODEL_RE.match(value))


def is_claude_model(model: str) -> bool:
    """Whether the configured model belongs to Anthropic's Claude family."""
    value = (model or "").strip().casefold()
    return bool(CLAUDE_MODEL_RE.match(value))


def is_deepseek_model(model: str) -> bool:
    """Whether the configured model belongs to DeepSeek's model family."""
    value = (model or "").strip().casefold()
    return bool(DEEPSEEK_MODEL_RE.match(value))


def is_safe_api_key_env(name: str) -> bool:
    """Allow only explicit API key environment variable names."""
    value = (name or "").strip()
    if not value or not SAFE_KEY_ENV_RE.match(value):
        return False
    if not (value.endswith("_API_KEY") or value.endswith("_KEY")):
        return False
    return not any(part in value for part in FORBIDDEN_KEY_ENV_PARTS)


def mask_api_key(value: str) -> str:
    """Return a non-secret display preview of an API key."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if len(raw) <= 10:
        return raw[:2] + "..." + raw[-2:]
    return f"{raw[:6]}...{raw[-4:]}"


def build_anthropic_payload(
    model: str,
    messages: list[dict[str, str]],
    max_tokens: int = 1200,
    effort: str | None = None,
    temperature: float = 0.2,
) -> dict[str, Any]:
    """Build an Anthropic Messages API request payload for Claude models."""
    system_parts: list[str] = []
    chat_messages: list[dict[str, str]] = []
    for msg in messages:
        role = str(msg.get("role") or "user").strip().lower()
        content = str(msg.get("content") or "")
        if role == "system":
            if content:
                system_parts.append(content)
        elif role in ("user", "assistant"):
            chat_messages.append({"role": role, "content": content})
    if not chat_messages:
        chat_messages.append({"role": "user", "content": ""})
    payload: dict[str, Any] = {
        "model": model,
        "messages": chat_messages,
        "max_tokens": max(64, int(max_tokens or 1200)),
    }
    if system_parts:
        payload["system"] = "\n\n".join(system_parts)
    eff = (effort or "").strip().casefold()
    if eff in ("low", "medium", "high", "xhigh", "max"):
        mapped = "max" if eff in ("xhigh", "max") else eff
        payload["thinking"] = {"type": "adaptive"}
        payload["output_config"] = {"effort": mapped}
        # Reserve enough output budget when adaptive thinking is enabled.
        payload["max_tokens"] = max(payload["max_tokens"], 2048)
    else:
        payload["temperature"] = temperature
    return payload


def parse_anthropic_response(data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Extract text and OpenAI-normalized usage metrics from /v1/messages."""
    blocks = data.get("content") or []
    text = "".join(
        str(b.get("text") or "")
        for b in blocks
        if isinstance(b, dict) and b.get("type") == "text"
    )
    raw_usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    inp = int(raw_usage.get("input_tokens") or 0)
    out = int(raw_usage.get("output_tokens") or 0)
    cache_read = int(raw_usage.get("cache_read_input_tokens") or 0)
    details = raw_usage.get("output_tokens_details") if isinstance(raw_usage.get("output_tokens_details"), dict) else {}
    thinking_tokens = int(details.get("thinking_tokens") or 0)
    usage: dict[str, Any] = {
        "prompt_tokens": inp,
        "completion_tokens": out,
        "total_tokens": inp + out,
        "prompt_cache_hit_tokens": cache_read,
        "prompt_cache_miss_tokens": max(0, inp - cache_read),
        "reasoning_tokens": thinking_tokens,
        "_finish_reason": str(data.get("stop_reason") or ""),
    }
    return text, usage


def normalize_reasoning_effort(value: str | None = None) -> str | None:
    """Normalize the exact GPT-5.6 reasoning scale without collapsing xhigh.

    ``TRANSLATOR_REASONING_EFFORT`` is the preferred variable.  The legacy
    ``TRANSLATOR_THINKING_MODE`` name is accepted so existing workflow wiring
    can be migrated independently.  ``disabled`` maps to the API's explicit
    ``none`` value; unknown values are omitted instead of silently changing the
    requested effort.
    """
    raw = value
    if raw is None:
        raw = os.environ.get("TRANSLATOR_REASONING_EFFORT")
    if raw is None:
        raw = os.environ.get("TRANSLATOR_THINKING_MODE")
    raw = (raw or "").strip().casefold()
    if raw in {"disabled", "off", "false", "no"}:
        return "none"
    return raw if raw in GENERIC_REASONING_EFFORTS else None


def resolve_api_key(
    base_url: str = "",
    model: str = "",
    key_env: str = "",
    env_map: Mapping[str, str] | None = None,
) -> str:
    """Pick the right API key for the configured endpoint, model, or explicit slot."""
    env = env_map if env_map is not None else os.environ
    explicit = (key_env or env.get("TRANSLATOR_API_KEY_ENV") or "").strip()
    if explicit:
        if not is_safe_api_key_env(explicit):
            return ""
        # Never fall back to a wrong-platform credential when an explicit slot is missing.
        return str(env.get(explicit) or "").strip()
    provider = provider_from_base_url(base_url)
    if provider == "gemini":
        candidates: tuple[str, ...] = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "TRANSLATOR_API_KEY")
    elif provider == "deepseek":
        candidates = ("DEEPSEEK_API_KEY", "TRANSLATOR_API_KEY")
    else:
        model_val = (model or "").strip().casefold()
        if model_val and is_gemini_model(model_val):
            candidates = ("APIKEY_FAN_GEMINI_KEY", "TRANSLATOR_API_KEY")
        elif model_val and is_claude_model(model_val):
            candidates = ("APIKEY_FAN_CLAUDE_KEY", "TRANSLATOR_API_KEY")
        elif model_val and is_deepseek_model(model_val):
            candidates = ("APIKEY_FAN_DEEPSEEK_KEY", "TRANSLATOR_API_KEY")
        elif model_val and (is_openai_reasoning_model(model_val) or model_val.startswith("gpt-")):
            candidates = ("APIKEY_FAN_OPENAI_KEY", "TRANSLATOR_API_KEY")
        else:
            # A credential issued for another provider must never be sent to a
            # generic relay merely because it exists in the same environment.
            candidates = ("TRANSLATOR_API_KEY",)
    for name in candidates:
        value = str(env.get(name) or "").strip()
        if value:
            return value
    return ""


def api_key_help(base_url: str = "", model: str = "", key_env: str = "") -> str:
    explicit = (key_env or os.environ.get("TRANSLATOR_API_KEY_ENV") or "").strip()
    if explicit:
        if not is_safe_api_key_env(explicit):
            return f"Invalid API key slot name: {explicit}"
        return f"{explicit} is not set on server"
    provider = provider_from_base_url(base_url)
    if provider == "gemini":
        return "GEMINI_API_KEY/GOOGLE_API_KEY is not set for Gemini API"
    if provider == "deepseek":
        return "DEEPSEEK_API_KEY/TRANSLATOR_API_KEY is not set for DeepSeek API"
    model_val = (model or "").strip().casefold()
    if model_val and is_gemini_model(model_val):
        return "APIKEY_FAN_GEMINI_KEY/TRANSLATOR_API_KEY is not set for Gemini relay"
    if model_val and is_claude_model(model_val):
        return "APIKEY_FAN_CLAUDE_KEY/TRANSLATOR_API_KEY is not set for Claude relay"
    if model_val and is_deepseek_model(model_val):
        return "APIKEY_FAN_DEEPSEEK_KEY/TRANSLATOR_API_KEY is not set for DeepSeek relay"
    if model_val and (is_openai_reasoning_model(model_val) or model_val.startswith("gpt-")):
        return "APIKEY_FAN_OPENAI_KEY/TRANSLATOR_API_KEY is not set for OpenAI relay"
    return "TRANSLATOR_API_KEY is not set for the OpenAI-compatible API"


def resolve_role_config(cfg: Mapping[str, Any] | None, role: str = "fulltext") -> dict[str, str]:
    """Resolve effective preset/model/base_url/api_key_env/thinking for a role."""
    data = cfg if isinstance(cfg, Mapping) else {}
    role_key = role if role in ("title", "fulltext", "nightly") else "fulltext"
    default_model = "deepseek-flash" if role_key == "nightly" else "gemini-4-neon"
    preset_id = str(data.get(f"api_{role_key}_preset") or "").strip()
    raw_model = str(data.get(f"api_{role_key}_model") or data.get("api_model") or "").strip()
    models = data.get("api_models") if isinstance(data.get("api_models"), list) else []
    preset: Mapping[str, Any] = {}
    if preset_id:
        for item in models:
            if isinstance(item, Mapping) and str(item.get("id") or item.get("model") or "").strip() == preset_id:
                preset = item
                break
    if not preset and raw_model:
        for item in models:
            if isinstance(item, Mapping) and str(item.get("model") or "").strip() == raw_model:
                preset = item
                break
    model = raw_model or str(preset.get("model") or "").strip() or default_model
    if preset and preset.get("model"):
        model = str(preset.get("model") or model).strip()
    base_url = str(
        data.get(f"api_{role_key}_base_url")
        or preset.get("base_url")
        or data.get("api_base_url")
        or "https://api.apikey.fan/v1"
    ).strip().rstrip("/")
    api_key_env = str(
        data.get(f"api_{role_key}_key_env")
        or preset.get("api_key_env")
        or ""
    ).strip()
    thinking = str(
        data.get(f"api_{role_key}_thinking")
        or preset.get("default_thinking")
        or "disabled"
    ).strip().lower()
    resolved_preset_id = str(preset.get("id") or preset_id or model).strip()
    return {
        "preset_id": resolved_preset_id,
        "model": model,
        "base_url": base_url,
        "api_key_env": api_key_env,
        "thinking": thinking,
    }
