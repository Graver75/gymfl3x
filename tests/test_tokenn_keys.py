"""Tokenn multi-key pool + quota failover."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.services.gemini_client import GeminiResult
from app.services.llm_providers import (
    _dedupe_keys,
    _split_keys_blob,
    _with_tokenn_key_failover,
    effective_tokenn_api_key,
    is_tokenn_quota_error,
    tokenn_key_fp,
    tokenn_key_pool,
)
from app.services.coach_usage import tokenn_remain_setting_key


def test_split_and_dedupe() -> None:
    assert _split_keys_blob("a,b\nc ; d") == ["a", "b", "c", "d"]
    assert _dedupe_keys(["a", "a", "b", "", "b"]) == ["a", "b"]


def test_key_fp_stable() -> None:
    assert tokenn_key_fp("sk-test-aaaa") == tokenn_key_fp("sk-test-aaaa")
    assert tokenn_key_fp("sk-a") != tokenn_key_fp("sk-b")
    assert len(tokenn_key_fp("sk-test")) == 12


def test_remain_setting_key() -> None:
    assert tokenn_remain_setting_key("abc123") == "tokenn_last_remain_quota:abc123"


def test_is_tokenn_quota_error() -> None:
    assert is_tokenn_quota_error(GeminiResult(status="429", error="rate"))
    assert not is_tokenn_quota_error(
        GeminiResult(status="error", error="Input exceeds context window")
    )
    assert is_tokenn_quota_error(
        GeminiResult(status="error", error="402 insufficient quota")
    )
    assert is_tokenn_quota_error(
        GeminiResult(status="error", error="prepayment required")
    )
    assert not is_tokenn_quota_error(GeminiResult(status="ok", text="hi"))


def test_pool_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.llm_providers as lp

    monkeypatch.setattr(lp, "_tokenn_key_cache_loaded", True)
    monkeypatch.setattr(lp, "_tokenn_db_keys", [])
    monkeypatch.setattr(lp, "_tokenn_legacy_override", None)
    monkeypatch.setattr(lp, "_tokenn_active_fp", None)

    class _S:
        tokenn_api_key = "key-primary"
        tokenn_api_keys = "key-extra1,key-extra2"

    monkeypatch.setattr(lp, "get_settings", lambda: _S())
    pool = tokenn_key_pool()
    assert pool == ["key-primary", "key-extra1", "key-extra2"]
    assert effective_tokenn_api_key() == "key-primary"

    monkeypatch.setattr(lp, "_tokenn_active_fp", tokenn_key_fp("key-extra2"))
    assert effective_tokenn_api_key() == "key-extra2"


@pytest.mark.asyncio
async def test_failover_walks_pool_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.llm_providers as lp

    monkeypatch.setattr(lp, "_tokenn_key_cache_loaded", True)
    monkeypatch.setattr(lp, "_tokenn_db_keys", ["key-b"])
    monkeypatch.setattr(lp, "_tokenn_legacy_override", None)
    monkeypatch.setattr(lp, "_tokenn_active_fp", tokenn_key_fp("key-a"))

    class _S:
        tokenn_api_key = "key-a"
        tokenn_api_keys = ""
        tokenn_base_url = "https://api.tokenn.pro/v1"

    monkeypatch.setattr(lp, "get_settings", lambda: _S())

    calls: list[str] = []

    async def fake_call(api_key: str) -> GeminiResult:
        calls.append(api_key)
        if api_key == "key-a":
            return GeminiResult(status="error", error="402 insufficient quota")
        return GeminiResult(status="ok", text="ok")

    async def fake_rotate(*, exhausted_key=None, session=None, prefer_positive_remain=True):
        return "key-b"

    monkeypatch.setattr(lp, "rotate_tokenn_key_if_needed", fake_rotate)
    out = await _with_tokenn_key_failover(fake_call)
    assert out.status == "ok"
    assert calls == ["key-a", "key-b"]


@pytest.mark.asyncio
async def test_rotate_skips_zero_remain(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.llm_providers as lp

    monkeypatch.setattr(lp, "_tokenn_key_cache_loaded", True)
    monkeypatch.setattr(lp, "_tokenn_db_keys", ["key-b", "key-c"])
    monkeypatch.setattr(lp, "_tokenn_legacy_override", None)
    monkeypatch.setattr(lp, "_tokenn_active_fp", tokenn_key_fp("key-a"))

    class _S:
        tokenn_api_key = "key-a"
        tokenn_api_keys = ""
        tokenn_base_url = "https://api.tokenn.pro/v1"

    monkeypatch.setattr(lp, "get_settings", lambda: _S())

    activated: list[str] = []

    async def fake_set_active(session, key):
        activated.append(key)
        monkeypatch.setattr(lp, "_tokenn_active_fp", tokenn_key_fp(key))
        return key

    async def fake_reload(session=None):
        return effective_tokenn_api_key()

    async def fake_remain(*, api_key, base_url, timeout=5.0):
        return {"key-a": 0, "key-b": 0, "key-c": 100}.get(api_key)

    monkeypatch.setattr(lp, "reload_tokenn_api_key_cache", fake_reload)
    monkeypatch.setattr(lp, "set_active_tokenn_key", fake_set_active)

    with patch("app.services.openai_llm.fetch_remain_quota", new=fake_remain):
        result = await lp.rotate_tokenn_key_if_needed(
            AsyncMock(), exhausted_key="key-a"
        )
    assert result == "key-c"
    assert activated == ["key-c"]
