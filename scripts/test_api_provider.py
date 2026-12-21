#!/usr/bin/env python3
"""Offline regression tests for provider selection and request payloads."""
from __future__ import annotations

import json
import os
import sys
import unittest
import urllib.error
from contextlib import contextmanager
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))

from api_provider import (  # noqa: E402
    chat_completions_endpoint,
    is_claude_model,
    is_deepseek_model,
    is_gemini_model,
    is_openai_reasoning_model,
    is_safe_api_key_env,
    normalize_reasoning_effort,
    resolve_api_key,
    resolve_role_config,
)
from translate_titles_deepseek import call_deepseek_response  # noqa: E402


class _Response:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps({
            "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }).encode("utf-8")


@contextmanager
def _env(**values):
    old = {key: os.environ.get(key) for key in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class ApiProviderTests(unittest.TestCase):
    def test_endpoint_normalization(self):
        self.assertEqual(
            chat_completions_endpoint("https://api.apikey.fan/v1"),
            "https://api.apikey.fan/v1/chat/completions",
        )
        self.assertEqual(
            chat_completions_endpoint("https://api.apikey.fan/v1/"),
            "https://api.apikey.fan/v1/chat/completions",
        )
        self.assertEqual(
            chat_completions_endpoint("https://api.apikey.fan/v1/chat/completions"),
            "https://api.apikey.fan/v1/chat/completions",
        )

    def test_exact_reasoning_efforts_keep_xhigh(self):
        for effort in ("none", "low", "medium", "high", "xhigh", "max"):
            self.assertEqual(normalize_reasoning_effort(effort), effort)
        self.assertEqual(normalize_reasoning_effort("disabled"), "none")
        self.assertIsNone(normalize_reasoning_effort("thinking"))

    def test_generic_relay_does_not_reuse_another_provider_key(self):
        with _env(TRANSLATOR_API_KEY=None, DEEPSEEK_API_KEY="deepseek-secret", GEMINI_API_KEY="gemini-secret"):
            self.assertEqual(resolve_api_key("https://api.apikey.fan/v1"), "")

    def test_gpt56_payload_uses_standard_fields(self):
        captured = {}

        def fake_request(url, data=None, **kwargs):
            request = url
            captured.update(
                url=request.full_url,
                payload=json.loads(request.data),
                kwargs=kwargs,
            )
            return _Response()

        with _env(
            TRANSLATOR_REASONING_EFFORT="xhigh",
            TRANSLATOR_THINKING_MODE=None,
            TRANSLATOR_API_TIMEOUT_SECONDS="900",
        ):
            with patch("translate_titles_deepseek.urllib.request.urlopen", side_effect=fake_request):
                call_deepseek_response(
                    "test-key",
                    "gpt-5.6-terra",
                    "https://api.apikey.fan/v1",
                    [{"role": "user", "content": "{}"}],
                    max_tokens=321,
                )
        payload = captured["payload"]
        self.assertEqual(captured["url"], "https://api.apikey.fan/v1/chat/completions")
        self.assertEqual(payload["max_completion_tokens"], 321)
        self.assertEqual(payload["reasoning_effort"], "xhigh")
        self.assertNotIn("max_tokens", payload)
        self.assertNotIn("temperature", payload)
        self.assertNotIn("thinking", payload)
        self.assertEqual(captured["kwargs"]["timeout"], 900)

    def test_gpt61_sol_low_uses_reasoning_request_shape(self):
        captured = {}

        def fake_request(request, **kwargs):
            captured.update(payload=json.loads(request.data), url=request.full_url)
            return _Response()

        self.assertTrue(is_openai_reasoning_model("gpt-6-sol"))
        self.assertTrue(is_openai_reasoning_model("gpt-6.1-sol"))
        with _env(TRANSLATOR_REASONING_EFFORT="low", TRANSLATOR_THINKING_MODE=None):
            with patch("translate_titles_deepseek.urllib.request.urlopen", side_effect=fake_request):
                call_deepseek_response(
                    "test-key", "gpt-6.1-sol", "https://api.apikey.fan/v1",
                    [{"role": "user", "content": "{}"}], max_tokens=321,
                )
        payload = captured["payload"]
        self.assertEqual(payload["model"], "gpt-6.1-sol")
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertEqual(payload["max_completion_tokens"], 321)
        self.assertNotIn("max_tokens", payload)
        self.assertNotIn("temperature", payload)
        self.assertNotIn("thinking", payload)

    def test_gpt63_astra_low_uses_reasoning_request_shape(self):
        captured = {}

        def fake_request(request, **kwargs):
            captured.update(payload=json.loads(request.data), url=request.full_url)
            return _Response()

        self.assertTrue(is_openai_reasoning_model("gpt-6.2-astra"))
        self.assertTrue(is_openai_reasoning_model("gpt-6.3-astra"))
        with _env(TRANSLATOR_REASONING_EFFORT="low", TRANSLATOR_THINKING_MODE=None):
            with patch("translate_titles_deepseek.urllib.request.urlopen", side_effect=fake_request):
                call_deepseek_response(
                    "test-key", "gpt-6.3-astra", "https://api.apikey.fan/v1",
                    [{"role": "user", "content": "{}"}], max_tokens=321,
                )
        payload = captured["payload"]
        self.assertEqual(payload["model"], "gpt-6.3-astra")
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertEqual(payload["max_completion_tokens"], 321)
        self.assertNotIn("max_tokens", payload)
        self.assertNotIn("temperature", payload)
        self.assertNotIn("thinking", payload)

    def test_gemini4_neon_medium_uses_openai_relay_without_deepseek_thinking(self):
        captured = {}

        def fake_request(request, **kwargs):
            captured.update(payload=json.loads(request.data), url=request.full_url)
            return _Response()

        self.assertTrue(is_gemini_model("gemini-4-neon"))
        self.assertFalse(is_gemini_model("gpt-6.3-astra"))
        with _env(TRANSLATOR_REASONING_EFFORT="medium", TRANSLATOR_THINKING_MODE=None):
            with patch("translate_titles_deepseek.urllib.request.urlopen", side_effect=fake_request):
                call_deepseek_response(
                    "test-key", "gemini-4-neon", "https://api.apikey.fan/v1",
                    [{"role": "user", "content": "{}"}], max_tokens=321,
                )
        payload = captured["payload"]
        self.assertEqual(captured["url"], "https://api.apikey.fan/v1/chat/completions")
        self.assertEqual(payload["model"], "gemini-4-neon")
        self.assertEqual(payload["reasoning_effort"], "medium")
        self.assertEqual(payload["max_tokens"], 321)
        self.assertEqual(payload["temperature"], 0.2)
        self.assertNotIn("max_completion_tokens", payload)
        self.assertNotIn("thinking", payload)

    def test_multi_key_slot_resolution_and_forbidden_env_rejection(self):
        self.assertFalse(is_safe_api_key_env("GITHUB_PAT_IGN_DAILY"))
        self.assertFalse(is_safe_api_key_env("IGN_DAILY_ADMIN_PASSWORD"))
        self.assertTrue(is_safe_api_key_env("APIKEY_FAN_CLAUDE_KEY"))
        env = {
            "APIKEY_FAN_GEMINI_KEY": "gem-k",
            "APIKEY_FAN_CLAUDE_KEY": "cla-k",
            "APIKEY_FAN_DEEPSEEK_KEY": "ds-k",
            "APIKEY_FAN_OPENAI_KEY": "oa-k",
            "GITHUB_PAT_IGN_DAILY": "should-not-leak",
        }
        self.assertEqual(resolve_api_key("https://api.apikey.fan/v1", model="gemini-4-neon", env_map=env), "gem-k")
        self.assertEqual(resolve_api_key("https://api.apikey.fan/v1", model="claude-sonnet-5-5", env_map=env), "cla-k")
        self.assertEqual(resolve_api_key("https://api.apikey.fan/v1", model="deepseek-v4-pro", env_map=env), "ds-k")
        self.assertEqual(resolve_api_key("https://api.apikey.fan/v1", model="gpt-6.3-astra", env_map=env), "oa-k")
        self.assertEqual(resolve_api_key("https://api.apikey.fan/v1", key_env="APIKEY_FAN_MISSING_KEY", env_map=env), "")
        self.assertEqual(resolve_api_key("https://api.apikey.fan/v1", key_env="GITHUB_PAT_IGN_DAILY", env_map=env), "")

    def test_resolve_role_config_distinguishes_shared_model_presets(self):
        cfg = {
            "api_title_preset": "gemini-4-neon@special",
            "api_fulltext_preset": "gemini-4-neon@other",
            "api_title_thinking": "low",
            "api_fulltext_thinking": "medium",
            "api_models": [
                {"id": "gemini-4-neon@special", "model": "gemini-4-neon", "base_url": "https://api.apikey.fan/v1", "api_key_env": "APIKEY_FAN_GEMINI_KEY"},
                {"id": "gemini-4-neon@other", "model": "gemini-4-neon", "base_url": "https://api.apikey.fan/v1", "api_key_env": "OTHER_GEMINI_KEY"},
            ],
        }
        title_cfg = resolve_role_config(cfg, "title")
        full_cfg = resolve_role_config(cfg, "fulltext")
        self.assertEqual(title_cfg["api_key_env"], "APIKEY_FAN_GEMINI_KEY")
        self.assertEqual(title_cfg["thinking"], "low")
        self.assertEqual(full_cfg["api_key_env"], "OTHER_GEMINI_KEY")
        self.assertEqual(full_cfg["thinking"], "medium")

    def test_claude_uses_anthropic_messages_endpoint_and_adaptive_thinking(self):
        captured = {}

        class _AnthropicResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return json.dumps({
                    "content": [{"type": "text", "text": "{\"title\": \"测试\"}"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 12, "output_tokens": 8, "cache_read_input_tokens": 4, "output_tokens_details": {"thinking_tokens": 2}},
                }).encode("utf-8")

        def fake_request(request, **kwargs):
            captured.update(payload=json.loads(request.data), url=request.full_url, headers=dict(request.header_items()))
            return _AnthropicResponse()

        self.assertTrue(is_claude_model("claude-sonnet-5-5"))
        self.assertTrue(is_deepseek_model("deepseek-flash"))
        with _env(TRANSLATOR_REASONING_EFFORT="disabled", TRANSLATOR_THINKING_MODE=None):
            with patch("translate_titles_deepseek.urllib.request.urlopen", side_effect=fake_request):
                text, usage = call_deepseek_response(
                    "claude-key", "claude-sonnet-5-5", "https://api.apikey.fan/v1",
                    [{"role": "system", "content": "JSON only"}, {"role": "user", "content": "{}"}],
                    max_tokens=300,
                )
        self.assertEqual(captured["url"], "https://api.apikey.fan/v1/messages")
        self.assertEqual(captured["headers"]["X-api-key"], "claude-key")
        self.assertNotIn("thinking", captured["payload"])
        self.assertEqual(text, "{\"title\": \"测试\"}")
        self.assertEqual(usage["prompt_cache_hit_tokens"], 4)
        self.assertEqual(usage["reasoning_tokens"], 2)
        self.assertEqual(usage["_finish_reason"], "end_turn")

        with _env(TRANSLATOR_REASONING_EFFORT="low", TRANSLATOR_THINKING_MODE=None):
            with patch("translate_titles_deepseek.urllib.request.urlopen", side_effect=fake_request):
                call_deepseek_response(
                    "claude-key", "claude-sonnet-5-5", "https://api.apikey.fan/v1",
                    [{"role": "user", "content": "{}"}],
                    max_tokens=300,
                )
        self.assertEqual(captured["payload"]["thinking"], {"type": "adaptive"})
        self.assertEqual(captured["payload"]["output_config"], {"effort": "low"})
        self.assertNotIn("temperature", captured["payload"])

    def test_deepseek_payload_unchanged_shape(self):
        captured = {}

        def fake_request(url, data=None, **kwargs):
            request = url
            captured.update(url=request.full_url, payload=json.loads(request.data))
            return _Response()

        with _env(TRANSLATOR_THINKING_MODE="high", TRANSLATOR_REASONING_EFFORT=None):
            with patch("translate_titles_deepseek.urllib.request.urlopen", side_effect=fake_request):
                call_deepseek_response(
                    "test-key",
                    "deepseek-v4-flash",
                    "https://api.deepseek.com",
                    [{"role": "user", "content": "{}"}],
                    max_tokens=321,
                )
        payload = captured["payload"]
        self.assertEqual(captured["url"], "https://api.deepseek.com/chat/completions")
        self.assertEqual(payload["max_tokens"], 321)
        self.assertEqual(payload["temperature"], 0.2)
        self.assertEqual(payload["thinking"], {"type": "enabled"})
        self.assertEqual(payload["reasoning_effort"], "high")

    def test_transient_gateway_error_is_retried(self):
        error = urllib.error.HTTPError(
            "https://api.apikey.fan/v1/chat/completions",
            502,
            "Bad Gateway",
            {},
            None,
        )
        with _env(TRANSLATOR_API_MAX_ATTEMPTS="3"):
            with patch(
                "translate_titles_deepseek.urllib.request.urlopen",
                side_effect=[error, _Response()],
            ) as mocked, patch("translate_titles_deepseek.time.sleep") as sleep:
                result, _usage = call_deepseek_response(
                    "test-key",
                    "gpt-5.6-terra",
                    "https://api.apikey.fan/v1",
                    [{"role": "user", "content": "{}"}],
                )
        self.assertEqual(result, "{}")
        self.assertEqual(mocked.call_count, 2)
        sleep.assert_called_once_with(2)


if __name__ == "__main__":
    unittest.main()
