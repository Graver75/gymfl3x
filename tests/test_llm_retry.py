"""Empty-retry policy, output cap, and length-cut continuation."""

from __future__ import annotations

import inspect
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db.models import Base
from app.db.session import ensure_coach_usage_finish_reason
from app.services.coach_usage import get_usage_log, record_usage
from app.services.gemini_client import GeminiResult
from app.services.llm_providers import (
    CHAT_COACH_THINKING,
    ProviderSpec,
    apply_tokenn_thinking_suffix,
    chat_coach_thinking,
    generate_with_provider,
    normalize_tokenn_thinking,
)
from app.services.llm_retry import (
    CONTINUE_USER_PROMPT,
    TRIMMED_NOTE,
    agent_max_tokens,
    completion_timeout_sec,
    continue_length_cut,
    is_length_cut,
    join_length_parts,
    log_length_cut,
    should_continue_length_cut,
    should_retry_empty_or_length,
)
from app.services.nn_client import request_coach_detailed


def test_agent_max_tokens_chat_group():
    assert agent_max_tokens("chat_group") == 8192
    assert agent_max_tokens("chat") == 8192
    assert agent_max_tokens(None) == 2048


def test_agent_max_tokens_chat_is_8192() -> None:
    assert agent_max_tokens("chat") == 8192
    assert agent_max_tokens("chat_group") == 8192
    assert agent_max_tokens("chat_admin") == 8192
    assert agent_max_tokens("chat") >= 3072
    assert agent_max_tokens("week_plan") == 2048


def test_retry_on_empty_choices():
    assert should_retry_empty_or_length(error="empty choices")
    assert should_retry_empty_or_length(
        status="error",
        error="empty choices",
        finish_reason="length",
        output_tokens=2048,
        max_tokens=2048,
    )


def test_retry_on_length_cut_without_content():
    assert is_length_cut("length", 2048, 2048)
    assert should_retry_empty_or_length(
        status="error",
        finish_reason="length",
        text="",
        tool_calls=None,
        output_tokens=2048,
        max_tokens=2048,
    )


def test_no_retry_when_tool_calls_or_text_present():
    """Empty retry stays off once the model produced text or a tool call.

    A length cut that already has text is not accepted as final and is not
    retried from scratch. It continues via should_continue_length_cut.
    """
    assert not should_retry_empty_or_length(
        status="ok",
        finish_reason="length",
        text="hello",
        output_tokens=2048,
        max_tokens=2048,
    )
    assert not should_retry_empty_or_length(
        status="ok",
        finish_reason="stop",
        text="ok",
        tool_calls=[{"name": "x"}],
    )
    assert (
        should_retry_empty_or_length(
            finish_reason="length", text="partial", tool_calls=[]
        )
        is False
    )
    assert (
        should_retry_empty_or_length(
            finish_reason="stop", text="", tool_calls=[object()]
        )
        is False
    )
    assert (
        should_retry_empty_or_length(
            finish_reason="length", text="   ", tool_calls=None
        )
        is True
    )
    assert (
        should_continue_length_cut(
            finish_reason="length", text="partial", tool_calls=[]
        )
        is True
    )
    assert (
        should_continue_length_cut(
            finish_reason="LENGTH", text="partial", tool_calls=[object()]
        )
        is False
    )
    assert (
        should_continue_length_cut(
            finish_reason="length", text="", tool_calls=[]
        )
        is False
    )
    assert (
        should_continue_length_cut(
            finish_reason="stop", text="полный ответ", tool_calls=[]
        )
        is False
    )
    assert (
        should_continue_length_cut(
            finish_reason="MAX_TOKENS", text="x", tool_calls=()
        )
        is True
    )


def test_nn_client_includes_chat_group_in_3072_set():
    src = inspect.getsource(request_coach_detailed)
    assert '"chat_group"' in src
    # 3072 branch must list chat_group
    assert "chat_group" in src[src.find("tokens = 3072") - 400 : src.find("tokens = 3072") + 20]


def test_timeout_scales_past_2000_and_again_at_8192() -> None:
    assert completion_timeout_sec(2048, 60) == 120
    assert completion_timeout_sec(3072, 60) == 120
    assert completion_timeout_sec(8192, 60) == 180
    assert completion_timeout_sec(8192, 200) == 200
    assert completion_timeout_sec(1024, 60) == 60
    assert completion_timeout_sec(512, 60, has_image=True) == 120


def test_join_mid_word_space_and_overlap() -> None:
    assert join_length_parts("гипер", "трофия") == "гипертрофия"
    assert join_length_parts("Готово.", "Дальше жим.") == "Готово. Дальше жим."
    assert join_length_parts("строка ", "следующая") == "строка следующая"
    assert join_length_parts("абзац\n", "ещё") == "абзац\nещё"
    left = "это уже написанное предложение"
    right = "это уже написанное предложение и дальше"
    assert join_length_parts(left, right) == "это уже написанное предложение и дальше"


def test_log_length_cut_includes_tokens_and_text_len(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    log_length_cut(
        logging.getLogger("gymflex.llm_retry"),
        finish_reason="length",
        output_tokens=2048,
        max_tokens=2048,
        text="abc",
    )
    assert "finish_reason=length" in caplog.text
    assert "output_tokens=2048" in caplog.text
    assert "max_tokens=2048" in caplog.text
    assert "text_len=3" in caplog.text


class _R:
    def __init__(
        self,
        text: str,
        finish: str,
        *,
        status: str = "ok",
        tools: list | None = None,
        output_tokens: int = 100,
    ) -> None:
        self.text = text
        self.finish_reason = finish
        self.status = status
        self.tool_calls = tools
        self.output_tokens = output_tokens


async def test_continue_joins_mid_word_then_stops() -> None:
    seen: list[str] = []

    async def fetch(so_far: str) -> _R:
        seen.append(so_far)
        return _R("трофия мышц готова.", "stop")

    out = await continue_length_cut("гипер", fetch, max_tokens=8192)
    assert out == "гипертрофия мышц готова."
    assert seen == ["гипер"]
    assert TRIMMED_NOTE not in out


async def test_still_cut_after_two_continuations_adds_note() -> None:
    n = 0

    async def fetch(so_far: str) -> _R:
        nonlocal n
        n += 1
        assert so_far
        return _R(" ещё", "length", output_tokens=8192)

    out = await continue_length_cut("начало", fetch, max_tokens=8192)
    assert n == 2
    assert out.startswith("начало ещё")
    assert out.rstrip().endswith(TRIMMED_NOTE)


async def test_tool_call_on_continuation_does_not_add_note() -> None:
    async def fetch(so_far: str) -> _R:
        del so_far
        return _R("хвост", "length", tools=[{"name": "get_profile"}])

    out = await continue_length_cut("начало ", fetch, max_tokens=8192)
    assert out == "начало хвост"
    assert TRIMMED_NOTE not in out


def test_chat_coach_thinking_floor_is_medium() -> None:
    """Tokenn has no low/off suffix. Chat coach stays on medium (no suffix)."""
    assert CHAT_COACH_THINKING == "medium"
    assert chat_coach_thinking("chat") == "medium"
    assert chat_coach_thinking("chat_group") == "medium"
    assert chat_coach_thinking("chat_admin") is None
    assert normalize_tokenn_thinking("low") == "medium"
    assert normalize_tokenn_thinking("off") == "medium"
    assert apply_tokenn_thinking_suffix("привет think_hard", "low") == "привет"
    assert apply_tokenn_thinking_suffix("привет ultrathink", "off") == "привет"
    assert apply_tokenn_thinking_suffix("привет", "medium") == "привет"


async def test_generate_uses_8192_timeout_and_medium_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.llm_providers as lp

    spec = ProviderSpec(
        id="tokenn",
        label="Tokenn",
        kind="openai",
        api_key="sk-test",
        model="gemini-3.7-flash",
        base_url="https://api.tokenn.pro/v1",
    )
    monkeypatch.setattr(lp, "get_provider_spec", lambda pid: spec)
    monkeypatch.setattr(lp, "provider_configured", lambda _spec: True)
    monkeypatch.setattr(lp, "_tokenn_opts_loaded", True)
    monkeypatch.setattr(lp, "_tokenn_thinking", "high")
    monkeypatch.setattr(lp, "_tokenn_web", False)
    monkeypatch.setattr(lp, "_tokenn_model_override", None)
    monkeypatch.setattr(lp, "_tokenn_key_cache_loaded", False)

    class _S:
        nn_timeout_sec = 30.0
        tokenn_model = "gemini-3.7-flash"
        tokenn_api_key = "sk-test"
        tokenn_api_keys = ""

    monkeypatch.setattr(lp, "get_settings", lambda: _S())
    captured: dict = {}

    async def fake_chat(**kwargs):
        captured.update(kwargs)
        return GeminiResult(text="ok", status="ok", finish_reason="stop")

    monkeypatch.setattr(lp, "chat_completions", fake_chat)
    _pid, result = await generate_with_provider(
        provider_id="tokenn",
        system="sys",
        user_text="привет think_hard",
        max_tokens=8192,
        thinking="medium",
    )
    assert result.status == "ok"
    assert captured["max_tokens"] == 8192
    assert captured["timeout"] == 180.0
    assert captured["user_text"] == "привет"


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(
        session=None,
        user=SimpleNamespace(onboarding_done=True),
        kind="chat",
        group_chat_db_id=None,
        actions_log=[],
        submitted_draft_id=None,
        tool_trace=[],
        followups=[],
        panel=None,
        op_draft_id=None,
        prompt_tokens=0,
        output_tokens=0,
        finish_reason=None,
    )


def _tokenn_spec() -> ProviderSpec:
    return ProviderSpec(
        id="tokenn",
        label="Tokenn",
        kind="openai",
        api_key="sk-test",
        model="gemini-3.7-flash",
        base_url="https://api.tokenn.pro/v1",
    )


async def test_native_loop_continues_length_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.agent import loop as agent_loop

    monkeypatch.setattr(agent_loop, "get_provider_spec", lambda pid: _tokenn_spec())
    calls: list[tuple] = []

    async def fake_tools(**kwargs):
        calls.append(("tools", kwargs.get("max_tokens"), kwargs.get("thinking")))
        return (
            "tokenn",
            GeminiResult(
                text="гипер",
                status="ok",
                finish_reason="length",
                output_tokens=8192,
            ),
        )

    async def fake_gen(**kwargs):
        calls.append(
            (
                "gen",
                kwargs.get("max_tokens"),
                kwargs.get("thinking"),
                kwargs.get("user_text"),
            )
        )
        return (
            "tokenn",
            GeminiResult(
                text="трофия и жим 3х8.",
                status="ok",
                finish_reason="stop",
                output_tokens=40,
            ),
        )

    async def fake_log(**kwargs):
        del kwargs
        return None

    monkeypatch.setattr(agent_loop, "generate_with_provider_tools", fake_tools)
    monkeypatch.setattr(agent_loop, "generate_with_provider", fake_gen)
    monkeypatch.setattr(agent_loop, "_log_usage", fake_log)

    out = await agent_loop._native_loop(
        ctx=_ctx(),
        provider_id="tokenn",
        system="sys",
        user_text="как тренироваться",
        history=[],
        max_steps=3,
        user_id=1,
        user_label="u",
        kind="chat",
    )
    assert out.status == "ok"
    assert out.text == "гипертрофия и жим 3х8."
    assert calls[0] == ("tools", 8192, "medium")
    assert calls[1][0] == "gen"
    assert calls[1][1] == 8192
    assert calls[1][2] == "medium"
    assert calls[1][3] == CONTINUE_USER_PROMPT


async def test_continuation_records_final_finish_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agent_runs stores ctx.finish_reason; continuation must leave the last one."""
    from app.services.agent import loop as agent_loop

    monkeypatch.setattr(agent_loop, "get_provider_spec", lambda pid: _tokenn_spec())

    async def fake_tools(**kwargs):
        del kwargs
        return (
            "tokenn",
            GeminiResult(
                text="гипер",
                status="ok",
                finish_reason="length",
                output_tokens=8192,
            ),
        )

    async def fake_gen(**kwargs):
        del kwargs
        return (
            "tokenn",
            GeminiResult(
                text="трофия.",
                status="ok",
                finish_reason="stop",
                output_tokens=12,
            ),
        )

    async def fake_record(*args, **kwargs):
        del args, kwargs
        return None

    monkeypatch.setattr(agent_loop, "generate_with_provider_tools", fake_tools)
    monkeypatch.setattr(agent_loop, "generate_with_provider", fake_gen)
    monkeypatch.setattr(agent_loop, "record_usage", fake_record)

    ctx = _ctx()
    out = await agent_loop._native_loop(
        ctx=ctx,
        provider_id="tokenn",
        system="sys",
        user_text="план",
        history=[],
        max_steps=2,
        user_id=1,
        user_label="u",
    )
    assert out.text == "гипертрофия."
    assert ctx.finish_reason == "stop"


async def test_native_loop_notes_when_still_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.agent import loop as agent_loop

    monkeypatch.setattr(agent_loop, "get_provider_spec", lambda pid: _tokenn_spec())
    gen_calls = {"n": 0}

    async def fake_tools(**kwargs):
        del kwargs
        return (
            "tokenn",
            GeminiResult(
                text="черновик",
                status="ok",
                finish_reason="length",
                output_tokens=8192,
            ),
        )

    async def fake_gen(**kwargs):
        del kwargs
        gen_calls["n"] += 1
        return (
            "tokenn",
            GeminiResult(
                text=" ещё",
                status="ok",
                finish_reason="length",
                output_tokens=8192,
            ),
        )

    async def fake_log(**kwargs):
        del kwargs
        return None

    monkeypatch.setattr(agent_loop, "generate_with_provider_tools", fake_tools)
    monkeypatch.setattr(agent_loop, "generate_with_provider", fake_gen)
    monkeypatch.setattr(agent_loop, "_log_usage", fake_log)

    ctx = _ctx()
    ctx.kind = "chat_group"
    out = await agent_loop._native_loop(
        ctx=ctx,
        provider_id="tokenn",
        system="sys",
        user_text="план",
        history=[],
        max_steps=2,
        user_id=1,
        user_label="u",
        kind="chat_group",
    )
    assert gen_calls["n"] == 2
    assert out.text is not None
    assert out.text.startswith("черновик ещё")
    assert out.text.endswith(TRIMMED_NOTE)


async def test_finish_reason_column_migration_and_log() -> None:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE coach_usage_logs ("
                "id INTEGER PRIMARY KEY, status VARCHAR(16) NOT NULL)"
            )
        )
        await ensure_coach_usage_finish_reason(conn)
        await ensure_coach_usage_finish_reason(conn)
        info = await conn.execute(text("PRAGMA table_info(coach_usage_logs)"))
        assert "finish_reason" in {row[1] for row in info}

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        await record_usage(
            session,
            status="ok",
            kind="chat_agent",
            provider="tokenn",
            output_tokens=8192,
            finish_reason="length",
        )
        saved = await get_usage_log(session, 1)
    await engine.dispose()
    assert saved is not None
    assert saved["finish_reason"] == "length"
    assert saved["output_tokens"] == 8192
