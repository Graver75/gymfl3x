"""Tokenn model / web / thinking request opts."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.llm_providers import (
    TOKENN_MODEL_ALLOWLIST,
    apply_tokenn_thinking_suffix,
    get_tokenn_request_opts,
    list_tokenn_models,
    normalize_tokenn_thinking,
)
from app.services import openai_llm


def test_normalize_thinking() -> None:
    assert normalize_tokenn_thinking("high") == "high"
    assert normalize_tokenn_thinking("think_hard") == "high"
    assert normalize_tokenn_thinking("ultrathink") == "x-high"
    assert normalize_tokenn_thinking("xhigh") == "x-high"
    assert normalize_tokenn_thinking(None) == "medium"
    assert normalize_tokenn_thinking("min") == "medium"
    # low/off are not a separate Tokenn rung; they stay on the medium floor.
    assert normalize_tokenn_thinking("low") == "medium"
    assert normalize_tokenn_thinking("off") == "medium"
    assert normalize_tokenn_thinking("none") == "medium"


def test_thinking_suffix_idempotent() -> None:
    assert apply_tokenn_thinking_suffix("hello", "medium") == "hello"
    assert apply_tokenn_thinking_suffix("hello", "high") == "hello think_hard"
    assert (
        apply_tokenn_thinking_suffix("hello think_hard", "high") == "hello think_hard"
    )
    assert apply_tokenn_thinking_suffix("hello", "x-high") == "hello ultrathink"
    # switch high → x-high replaces suffix
    assert (
        apply_tokenn_thinking_suffix("hello think_hard", "x-high")
        == "hello ultrathink"
    )
    # x-high → medium strips
    assert apply_tokenn_thinking_suffix("hello ultrathink", "medium") == "hello"


def test_get_opts_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.llm_providers as lp

    monkeypatch.setattr(lp, "_tokenn_opts_loaded", False)
    monkeypatch.setattr(lp, "_tokenn_model_override", None)
    monkeypatch.setattr(lp, "_tokenn_web", False)
    monkeypatch.setattr(lp, "_tokenn_thinking", "medium")

    class _S:
        tokenn_model = "gemini-3.7-flash"

    monkeypatch.setattr(lp, "get_settings", lambda: _S())
    opts = get_tokenn_request_opts()
    assert opts["model"] == "gemini-3.7-flash"
    assert opts["web"] is False
    assert opts["thinking"] == "medium"


@pytest.mark.asyncio
async def test_list_tokenn_models_probes_and_drops_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.llm_providers as lp

    monkeypatch.setattr(lp, "_tokenn_models_cache", None)
    monkeypatch.setattr(lp, "_tokenn_key_cache_loaded", True)
    monkeypatch.setattr(lp, "_tokenn_db_keys", [])
    monkeypatch.setattr(lp, "_tokenn_legacy_override", None)
    monkeypatch.setattr(lp, "_tokenn_active_fp", None)

    class _S:
        tokenn_api_key = "sk-test"
        tokenn_base_url = "https://api.tokenn.pro/v1"
        tokenn_api_keys = ""

    monkeypatch.setattr(lp, "get_settings", lambda: _S())

    catalog = {
        "data": [
            {"id": "gemini-3.7-flash"},
            {"id": "gemini-3.6-flash"},
            {"id": "claude-opus-5"},
            {"id": "random-junk"},
            {"id": "gpt-5.5"},
        ]
    }
    alive = {"gemini-3.7-flash", "claude-opus-5"}

    class _GetResp:
        status_code = 200
        content = b"{}"

        def json(self):
            return catalog

    class _PostResp:
        def __init__(self, model: str):
            self._model = model
            self.status_code = 200 if model in alive else 404
            self.content = b"{}"
            self.text = "{}"

        def json(self):
            if self._model in alive:
                return {"id": "x", "choices": [{"message": {"content": "1"}}]}
            return {"error": {"message": "model not found"}}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            return _GetResp()

        async def post(self, url, headers=None, json=None):
            return _PostResp(str((json or {}).get("model") or ""))

    async def _fake_quota(*a, **k):
        return 1000

    monkeypatch.setattr(
        "app.services.openai_llm.fetch_remain_quota", _fake_quota
    )

    with patch("httpx.AsyncClient", _Client):
        models = await list_tokenn_models(force=True)
    assert models == ["claude-opus-5", "gemini-3.7-flash"]
    assert "random-junk" not in models
    assert "gpt-5.5" not in models
    assert "gemini-3.6-flash" not in models


@pytest.mark.asyncio
async def test_probe_retries_next_key_on_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.llm_providers as lp
    import httpx

    calls: list[str] = []

    class _Resp:
        def __init__(self, status: int, body: dict):
            self.status_code = status
            self._body = body
            self.text = str(body)
            self.content = b"{}"

        def json(self):
            return self._body

    class _Client:
        async def post(self, url, headers=None, json=None):
            auth = (headers or {}).get("Authorization") or ""
            calls.append(auth)
            if "sk-poor" in auth:
                return _Resp(
                    402,
                    {"error": {"code": "insufficient_quota", "message": "no"}},
                )
            return _Resp(
                200, {"id": "x", "choices": [{"message": {"content": "1"}}]}
            )

    ok = await lp._probe_tokenn_model(
        _Client(),
        base="https://api.tokenn.pro/v1",
        api_keys=["sk-poor", "sk-rich"],
        model="gemini-3.7-flash",
    )
    assert ok is True
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_chat_completions_includes_web() -> None:
    captured: dict = {}

    class _Resp:
        status_code = 200
        content = b"{}"
        text = "{}"

        def json(self):
            return {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            captured["json"] = json
            return _Resp()

    with patch.object(openai_llm.httpx, "AsyncClient", _Client):
        result = await openai_llm.chat_completions(
            api_key="sk-test",
            base_url="https://api.tokenn.pro/v1",
            model="gpt-test",
            system="sys",
            user_text="hi",
            web=True,
        )
    assert result.status == "ok"
    assert captured["json"]["web"] is True
    assert captured["json"]["model"] == "gpt-test"


@pytest.mark.asyncio
async def test_chat_completions_tools_includes_web() -> None:
    captured: dict = {}

    class _Resp:
        status_code = 200
        content = b"{}"
        text = "{}"

        def json(self):
            return {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            captured["json"] = json
            return _Resp()

    with patch.object(openai_llm.httpx, "AsyncClient", _Client):
        result = await openai_llm.chat_completions_tools(
            api_key="sk-test",
            base_url="https://api.tokenn.pro/v1",
            model="gpt-test",
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            web=False,
        )
    assert result.status == "ok"
    assert captured["json"]["web"] is False
