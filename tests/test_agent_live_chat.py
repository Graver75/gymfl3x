"""Live coach updates and pausable ask_user."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import AgentPausedRun, Base
from app.services.agent.context import AgentContext
from app.services.agent.live import (
    LiveUpdateGate,
    actor_may_answer,
    ack_text_from_step,
    answer_tool_payload,
    classify_pending_text,
    decide_text_for_pending,
    ensure_agent_paused_runs,
    inject_answer,
    live_message_parts,
    same_thread,
)
from app.services.agent.tools import ALWAYS_ON_TOOLS, openai_tools_schema
from app.services.gemini_client import GeminiResult, ToolCall
from app.services.llm_providers import ProviderSpec


def test_live_tools_always_on_and_in_schema():
    assert "send_update" in ALWAYS_ON_TOOLS
    assert "ask_user" in ALWAYS_ON_TOOLS
    names = {t["function"]["name"] for t in openai_tools_schema()}
    assert "send_update" in names
    assert "ask_user" in names
    ask = next(t for t in openai_tools_schema() if t["function"]["name"] == "ask_user")
    assert "question" in ask["function"]["parameters"]["required"]


def test_live_messages_use_markdown_html():
    from app.services.coach_markdown import PhotoSegment, TextSegment

    parts = live_message_parts("Сейчас гляну **жим** и историю.", kind="chat")
    assert parts and isinstance(parts[0], TextSegment)
    assert "<b>жим</b>" in parts[0].html
    assert "**" not in parts[0].html
    assert "жим" in parts[0].plain
    assert "<b>" not in parts[0].plain

    table = (
        "| Упр | кг |\n"
        "|---|---:|\n"
        "| Жим лёжа | 100 |\n"
        "| Тяга | 60 |\n"
    )
    rendered = live_message_parts(table, kind="chat")
    blob = " ".join(
        p.html if isinstance(p, TextSegment) else p.alt_html for p in rendered
    )
    assert "<pre>" in blob or any(isinstance(p, PhotoSegment) for p in rendered)
    assert "|---|" not in blob


@pytest.mark.asyncio
async def test_live_send_falls_back_to_plain():
    from app.services.coach_delivery import _deliver_coach_parts
    from app.services.agent.live import live_message_parts

    class Bot:
        def __init__(self) -> None:
            self.sent: list[tuple[str, dict]] = []

        async def send_message(self, chat_id, text, **kw):
            if kw.get("parse_mode", "HTML") != None and "<b>" in text:
                raise RuntimeError("bad html")
            self.sent.append((text, kw))
            return type("M", (), {"message_id": len(self.sent)})()

    bot = Bot()
    parts = live_message_parts("Сейчас гляну **жим**.", kind="chat_group")
    msg = await _deliver_coach_parts(
        bot=bot,
        chat_id=7,
        waiting_message=None,
        parts=parts,
        reply_markup=None,
        send_kwargs={"reply_to_message_id": 3},
    )
    assert msg is not None and msg.message_id == 1
    assert bot.sent[0][1].get("parse_mode") is None
    assert "<b>" not in bot.sent[0][0]
    assert "жим" in bot.sent[0][0]
    assert bot.sent[0][1]["reply_to_message_id"] == 3


def test_ack_from_first_step_text_only():
    plan = "Сейчас гляну твою программу и историю, потом предложу варианты"
    assert ack_text_from_step(plan, ["get_program"]) == plan
    assert ack_text_from_step(plan, ["ask_user"]) is None
    assert ack_text_from_step("Оставь жим, он и так растёт.", ["get_program"]) is None
    assert ack_text_from_step(plan, []) is None


def test_classify_answer_new_question_and_cancel():
    options = ["Жим", "Тяга"]
    assert (
        classify_pending_text(
            "жим", options=options, allow_text=True, reply_to_ask=False
        )
        == "answer"
    )
    assert (
        classify_pending_text(
            "2", options=options, allow_text=False, reply_to_ask=False
        )
        == "answer"
    )
    assert (
        classify_pending_text(
            "а что по посещаемости за месяц?",
            options=options,
            allow_text=True,
            reply_to_ask=False,
        )
        == "new_question"
    )
    assert (
        classify_pending_text(
            "отмена", options=options, allow_text=True, reply_to_ask=False
        )
        == "cancel"
    )
    assert (
        classify_pending_text(
            "сделай как считаешь нужным сегодня",
            options=options,
            allow_text=False,
            reply_to_ask=False,
        )
        == "new_question"
    )
    assert (
        classify_pending_text(
            "давай жим в смите",
            options=options,
            allow_text=True,
            reply_to_ask=True,
        )
        == "answer"
    )


def test_actor_and_thread():
    assert actor_may_answer(asker_user_id=3, actor_user_id=3)
    assert not actor_may_answer(asker_user_id=3, actor_user_id=4)
    assert same_thread(None, None)
    assert same_thread(None, 0)
    assert not same_thread(15, None)
    assert same_thread(15, 15)


def test_update_gate_cap_and_rate():
    gate = LiveUpdateGate(cap=2, min_interval=10, sent=0)
    ok, _ = gate.admit("Сейчас гляну программу", now=1)
    assert ok
    gate.commit("Сейчас гляну программу", now=1)
    ok, reason = gate.admit("Сейчас гляну программу", now=2)
    assert not ok and reason == "duplicate"
    ok, reason = gate.admit("В программе четыре дня", now=2)
    assert ok and reason == "ok"
    gate.commit("В программе четыре дня", now=2)
    ok, reason = gate.admit("Ещё один факт", now=3)
    assert not ok and reason == "cap"


def test_inject_answer_openai_and_text():
    payload = answer_tool_payload(source="button", text="Жим", option_index=0)
    state = inject_answer(
        {
            "wire": "openai",
            "messages": [{"role": "assistant", "tool_calls": [{"id": "c1"}]}],
            "pending_tool_call_id": "c1",
        },
        payload,
    )
    tool = state["messages"][-1]
    assert tool["role"] == "tool"
    assert tool["tool_call_id"] == "c1"
    assert "Жим" in tool["content"]

    text_state = inject_answer(
        {"wire": "text", "pending_results": [{"name": "get_program", "result": {"ok": True}}]},
        answer_tool_payload(source="timeout", text=None, option_index=None),
    )
    assert "timed_out" in text_state["current_user"]
    assert text_state["pending_results"][-1]["name"] == "ask_user"


@pytest.mark.asyncio
async def test_migration_is_idempotent():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await ensure_agent_paused_runs(conn)
        await ensure_agent_paused_runs(conn)
        await conn.execute(
            text(
                "INSERT INTO agent_paused_runs "
                "(user_id, chat_id, status, question, allow_text, updates_sent) "
                "VALUES (1, 42, 'waiting', 'Жим или тяга?', 1, 0)"
            )
        )
    async with engine.begin() as conn:
        await ensure_agent_paused_runs(conn)
        count = (
            await conn.execute(text("SELECT COUNT(*) FROM agent_paused_runs"))
        ).scalar()
    assert count == 1
    await engine.dispose()

    bare = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with bare.begin() as conn:
        await ensure_agent_paused_runs(conn)
        await ensure_agent_paused_runs(conn)
        await conn.execute(
            text(
                "INSERT INTO agent_paused_runs (user_id, chat_id) VALUES (3, 9)"
            )
        )
        await ensure_agent_paused_runs(conn)
        bare_count = (
            await conn.execute(text("SELECT COUNT(*) FROM agent_paused_runs"))
        ).scalar()
        status = (
            await conn.execute(text("SELECT status FROM agent_paused_runs"))
        ).scalar()
    assert bare_count == 1
    assert status == "waiting"
    await bare.dispose()


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await ensure_agent_paused_runs(conn)
    async with factory() as s:
        yield s
    await engine.dispose()


@pytest.mark.asyncio
async def test_only_asker_text_resumes_and_claim_is_once(session: AsyncSession):
    from datetime import datetime, timedelta, timezone

    from app.services.agent.live import claim_waiting

    now = datetime.now(timezone.utc)
    session.add(
        AgentPausedRun(
            user_id=7,
            chat_id=100,
            message_thread_id=5,
            status="waiting",
            question="Жим или тяга?",
            options_json='["Жим", "Тяга"]',
            allow_text=True,
            state_json="{}",
            expires_at=now + timedelta(minutes=5),
        )
    )
    await session.commit()
    other = await decide_text_for_pending(
        session,
        user_id=8,
        chat_id=100,
        message_thread_id=5,
        text="Жим",
        reply_to_message_id=None,
    )
    assert other.action == "none"
    wrong_thread = await decide_text_for_pending(
        session,
        user_id=7,
        chat_id=100,
        message_thread_id=9,
        text="Жим",
        reply_to_message_id=None,
    )
    assert wrong_thread.action == "none"
    hit = await decide_text_for_pending(
        session,
        user_id=7,
        chat_id=100,
        message_thread_id=5,
        text="Жим",
        reply_to_message_id=None,
    )
    assert hit.action == "resume"
    assert hit.answer_text == "Жим"
    assert hit.option_index == 0
    row = await claim_waiting(
        session, int(hit.paused_id), source="text", answer_text="Жим"
    )
    assert row is not None and row.status == "resumed"
    again = await claim_waiting(
        session, int(hit.paused_id), source="text", answer_text="Жим"
    )
    assert again is None


@pytest.mark.asyncio
async def test_group_chatter_does_not_cancel_ask(session: AsyncSession):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    session.add(
        AgentPausedRun(
            user_id=7,
            chat_id=100,
            status="waiting",
            question="Жим или тяга?",
            options_json='["Жим", "Тяга"]',
            allow_text=True,
            state_json="{}",
            expires_at=now + timedelta(minutes=5),
        )
    )
    await session.commit()
    left = await decide_text_for_pending(
        session,
        user_id=7,
        chat_id=100,
        message_thread_id=None,
        text="а что по посещаемости за месяц, кто пропустил?",
        reply_to_message_id=None,
        accept_new_question=False,
    )
    assert left.action == "none"
    fresh = await decide_text_for_pending(
        session,
        user_id=7,
        chat_id=100,
        message_thread_id=None,
        text="Жим",
        reply_to_message_id=None,
        accept_new_question=False,
    )
    assert fresh.action == "resume"


@pytest.mark.asyncio
async def test_native_loop_posts_plan_then_final(monkeypatch):
    from app.services.agent.loop import _native_loop

    spec = ProviderSpec(
        id="p", label="p", kind="openai", api_key="k", model="m", supports_tools=True
    )
    monkeypatch.setattr("app.services.agent.loop.get_provider_spec", lambda _pid: spec)

    async def _noop(**_kwargs):
        return None

    monkeypatch.setattr("app.services.agent.loop._log_usage", _noop)
    seen = {"n": 0}

    async def gen(**_kwargs):
        seen["n"] += 1
        if seen["n"] == 1:
            return "p", GeminiResult(
                status="ok",
                text="Сейчас гляну программу и историю, потом предложу варианты",
                tool_calls=[ToolCall(id="c1", name="get_program", args={})],
            )
        return "p", GeminiResult(status="ok", text="Оставь жим.", tool_calls=None)

    monkeypatch.setattr("app.services.agent.loop.generate_with_provider_tools", gen)

    async def exec_tool(_ctx, _name, _args):
        return {"ok": True, "days": 4}

    monkeypatch.setattr("app.services.agent.loop.execute_tool", exec_tool)
    posted: list[str] = []

    async def live_post(text: str):
        posted.append(text)
        return {"ok": True, "delivered": True}

    user = SimpleNamespace(id=1, onboarding_done=True, is_admin=False, active_crew_id=None)
    ctx = AgentContext(
        session=AsyncMock(),
        user=user,
        allowed_tools={"get_program", "send_update", "ask_user"},
        kind="chat",
        chat_id=5,
        question="что поменять",
    )
    ctx.live_post = live_post
    ctx.live_gate = LiveUpdateGate(cap=4, min_interval=2.5)
    result = await _native_loop(
        ctx=ctx,
        provider_id="p",
        system="sys",
        user_text="что поменять",
        history=[],
        max_steps=4,
        user_id=1,
        user_label="И",
    )
    assert result.status == "ok"
    assert result.text == "Оставь жим."
    assert posted == ["Сейчас гляну программу и историю, потом предложу варианты"]
    assert seen["n"] == 2


@pytest.mark.asyncio
async def test_ask_user_pauses_and_resume_uses_tool_result(monkeypatch):
    from app.services.agent.loop import LIVE_DIALOG_BLOCK, _native_loop

    assert "ask_user" in LIVE_DIALOG_BLOCK
    assert "очевид" in LIVE_DIALOG_BLOCK
    spec = ProviderSpec(
        id="p", label="p", kind="openai", api_key="k", model="m", supports_tools=True
    )
    monkeypatch.setattr("app.services.agent.loop.get_provider_spec", lambda _pid: spec)

    async def _noop(**_kwargs):
        return None

    monkeypatch.setattr("app.services.agent.loop._log_usage", _noop)
    phase = {"n": 0}

    async def gen(**kwargs):
        phase["n"] += 1
        if phase["n"] == 1:
            return "p", GeminiResult(
                status="ok",
                text=None,
                tool_calls=[
                    ToolCall(
                        id="call_ask",
                        name="ask_user",
                        args={
                            "question": "Жим или тяга?",
                            "options": ["Жим", "Тяга"],
                            "allow_text": False,
                        },
                    )
                ],
            )
        messages = kwargs.get("messages") or []
        assert any(
            m.get("role") == "tool" and "Жим" in (m.get("content") or "")
            for m in messages
        )
        return "p", GeminiResult(
            status="ok", text="Тогда оставляем жим.", tool_calls=None
        )

    monkeypatch.setattr("app.services.agent.loop.generate_with_provider_tools", gen)
    user = SimpleNamespace(id=1, onboarding_done=True, is_admin=False, active_crew_id=None)
    ctx = AgentContext(
        session=AsyncMock(),
        user=user,
        allowed_tools={"ask_user", "get_program"},
        kind="chat",
        question="что сегодня",
    )
    paused = await _native_loop(
        ctx=ctx,
        provider_id="p",
        system="sys",
        user_text="что сегодня",
        history=[],
        max_steps=4,
        user_id=1,
        user_label="И",
    )
    assert paused.status == "waiting_user"
    assert phase["n"] == 1
    state = paused.pause_state
    assert state["pending_tool_call_id"] == "call_ask"
    assert all(m.get("role") != "tool" for m in state["messages"])
    state = inject_answer(
        state, answer_tool_payload(source="button", text="Жим", option_index=0)
    )
    done = await _native_loop(
        ctx=ctx,
        provider_id="p",
        system="sys",
        user_text="",
        history=[],
        max_steps=4,
        user_id=1,
        user_label="И",
        initial_openai=state["messages"],
        start_step=int(state["start_step"]),
    )
    assert done.status == "ok"
    assert done.text == "Тогда оставляем жим."
    assert phase["n"] == 2


@pytest.mark.asyncio
async def test_system_prompt_teaches_live_tools(monkeypatch):
    from app.services.agent.loop import _build_system

    async def _core(*_a, **_k):
        return "CORE"

    monkeypatch.setattr("app.services.agent.loop.resolve_system_prompt_for", _core)
    text = await _build_system(
        "chat", onboarding_done=True, use_native=True, allow_mutate=False
    )
    assert "send_update" in text
    assert "ask_user" in text
    assert "Применить" in text
