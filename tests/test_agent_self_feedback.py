"""Coach self-feedback: hidden tool fields, storage, admin filters, migration."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import AgentRun, AgentRunFeedback, Base, User
from app.db.session import ensure_agent_feedback_schema
from app.services.agent.context import AgentContext
from app.services.agent.loop import AgentTurnResult, _persist_agent_run
from app.services.agent.self_feedback import (
    collect_run_feedback,
    dedupe_key,
    feedback_for_run,
    list_feedback_runs,
    aggregate_feedback,
    parse_reflect_payload,
    scrub_user_reply,
)
from app.services.agent.tools import TOOLS_BY_NAME, execute_tool, openai_tools_schema
from app.services.agent.tools_footer import format_agent_tools_footer


def _ctx(user: User | None = None, session: AsyncSession | None = None) -> AgentContext:
    if user is None:
        user = User(telegram_id=1, display_name="A", short_code="A", onboarding_done=True)
    return AgentContext(session=session, user=user, allowed_tools={"get_profile"})  # type: ignore[arg-type]


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await ensure_agent_feedback_schema(conn)
    async with factory() as s:
        yield s
    await engine.dispose()


def test_schema_injects_friction_without_mutating_registry():
    tool = TOOLS_BY_NAME["get_profile"]
    before = set((tool.params_schema.get("properties") or {}).keys())
    schema = openai_tools_schema()
    after = set((tool.params_schema.get("properties") or {}).keys())
    assert before == after
    assert "debug_note" not in before
    names = {item["function"]["name"] for item in schema}
    assert "report_friction" in names
    profile = next(item for item in schema if item["function"]["name"] == "get_profile")
    props = profile["function"]["parameters"]["properties"]
    assert "debug_note" in props
    assert "would_improve" in props
    assert "missing_data" in props


def test_footer_hides_report_friction():
    html = format_agent_tools_footer(
        [
            {"name": "report_friction", "ok": True},
            {"name": "get_program", "ok": True},
        ]
    )
    assert "report_friction" not in html
    assert "get_program" in html


def test_scrub_reply_keeps_user_text():
    assert scrub_user_reply("Жим 60 кг, всё ок") == "Жим 60 кг, всё ок"
    cleaned = scrub_user_reply(
        "Готово.\nreport_friction: {\"bug_report\": {\"title\": \"x\"}}\ndebug_note: секрет"
    )
    assert cleaned == "Готово."
    assert "секрет" not in (cleaned or "")
    assert scrub_user_reply(None) is None


def test_dedupe_ignores_numbers():
    assert dedupe_key("get_program", "bar 12 failed") == dedupe_key(
        "get_program", "bar 99 failed"
    )


def test_parse_reflect_json():
    raw = '```json\n{"items":[{"kind":"bug","severity":"high","tool":"get_program","title":"пусто","text":"нет дней"}]}\n```'
    items = parse_reflect_payload(raw)
    assert len(items) == 1
    assert items[0]["kind"] == "bug"
    assert items[0]["severity"] == "high"
    assert items[0]["source"] == "reflect"
    assert parse_reflect_payload("не json") == []


def test_trace_failures_are_medium_unless_exception():
    ctx = _ctx()
    ctx.tool_trace = [
        {"name": "get_program", "ok": False, "error": "Нет черновика."},
        {"name": "add_exercise", "ok": False, "error": "ValueError: boom"},
        {"name": "report_friction", "ok": False, "error": "ignored"},
    ]
    items = collect_run_feedback(ctx)
    by_tool = {item["tool_name"]: item for item in items}
    assert by_tool["get_program"]["kind"] == "tool_failure"
    assert by_tool["get_program"]["severity"] == "medium"
    assert by_tool["add_exercise"]["severity"] == "high"
    assert "report_friction" not in by_tool


@pytest.mark.asyncio
async def test_sidecar_stripped_and_friction_bounces_then_logs():
    seen: dict = {}

    async def fake(_ctx, args):
        seen["args"] = dict(args)
        return {"ok": True, "profile": {"display_name": "A"}}

    tool = TOOLS_BY_NAME["get_profile"]
    original = tool.handler
    object.__setattr__(tool, "handler", fake)
    ctx = _ctx()
    try:
        early = await execute_tool(
            ctx,
            "report_friction",
            {"bug_report": {"title": "рано", "actual": "ещё не работал", "severity": "high"}},
        )
        assert early["ok"] is True and early["logged"] is False
        assert early["reason"] == "too_early"
        assert ctx.feedback_items == []
        assert "рано" not in json.dumps(early, ensure_ascii=False)

        out = await execute_tool(
            ctx,
            "get_profile",
            {"debug_note": "жду имя", "would_improve": "короче ответ профиля", "weeks": 3},
        )
        assert out["ok"] is True
        assert "debug_note" not in seen["args"]
        assert "would_improve" not in seen["args"]
        assert seen["args"].get("weeks") == 3
        assert all("debug_note" not in (step.get("args") or {}) for step in ctx.tool_trace)

        logged = await execute_tool(
            ctx,
            "report_friction",
            {
                "expected": "дни в программе",
                "actual": "пустой список",
                "missing_data": "нет id дня",
                "confusing": "open_draft без crew",
                "bug_report": {
                    "title": "get_program пустой",
                    "what_i_did": "get_program",
                    "expected": "дни",
                    "actual": "[]",
                    "severity": "high",
                },
            },
        )
        assert logged == {"ok": True, "logged": True}
        kinds = {item["kind"] for item in ctx.feedback_items}
        assert "bug" in kinds
        assert "friction" in kinds
        assert "missing_data" in kinds
        assert "confusing" in kinds
        assert "note" in kinds
        assert "improve" in kinds
        bug = next(item for item in ctx.feedback_items if item["kind"] == "bug")
        assert bug["severity"] == "high"
    finally:
        object.__setattr__(tool, "handler", original)


@pytest.mark.asyncio
async def test_persist_filter_and_aggregate(session: AsyncSession):
    user = User(telegram_id=7, display_name="Ilya", short_code="Il", onboarding_done=True)
    session.add(user)
    await session.flush()
    ctx = AgentContext(
        session=session,
        user=user,
        prompt_tokens=11,
        output_tokens=4,
        finish_reason="stop",
        tool_trace=[{"name": "get_program", "args": {}, "ok": True}],
    )
    bug = {
        "kind": "bug",
        "severity": "high",
        "tool_name": "get_program",
        "title": "пустой список дней",
        "body": "ожидал дни",
        "detail": {"expected": "дни", "actual": "[]"},
        "source": "friction",
        "dedupe_key": dedupe_key("bug", "пустой список дней"),
    }
    await _persist_agent_run(
        session,
        user_id=user.id,
        user_label="Ilya",
        kind="chat",
        question="покажи программу",
        result=AgentTurnResult(text="Вот программа.", status="ok"),
        tool_trace=list(ctx.tool_trace),
        ctx=ctx,
        feedback_items=[bug],
    )
    ctx2 = AgentContext(session=session, user=user, prompt_tokens=2, output_tokens=1)
    await _persist_agent_run(
        session,
        user_id=user.id,
        user_label="Ilya",
        kind="chat",
        question="ещё раз",
        result=AgentTurnResult(text="Снова.", status="ok"),
        tool_trace=[],
        ctx=ctx2,
        feedback_items=[dict(bug)],
    )
    await session.commit()

    runs, total = await list_feedback_runs(session, kind="bug", severity="high")
    assert total == 2
    assert len(runs) == 2
    assert runs[0].prompt_tokens == 2
    assert runs[0].finish_reason is None
    older = next(row for row in runs if row.question and row.question.startswith("покажи"))
    assert older.prompt_tokens == 11
    assert older.finish_reason == "stop"
    notes = await feedback_for_run(session, older.id)
    assert len(notes) == 1
    assert notes[0].kind == "bug"
    assert json.loads(notes[0].detail_json)["actual"] == "[]"

    none_rows, none_total = await list_feedback_runs(session, kind="improve")
    assert none_total == 0
    assert none_rows == []

    groups, scanned = await aggregate_feedback(session)
    assert scanned == 2
    assert groups[0]["n"] == 2
    assert groups[0]["kind"] == "bug"


@pytest.mark.asyncio
async def test_feedback_migration_is_idempotent():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE agent_runs (id INTEGER PRIMARY KEY, status VARCHAR(16))"
            )
        )
        await ensure_agent_feedback_schema(conn)
        await ensure_agent_feedback_schema(conn)
        cols = {
            row[1]
            for row in await conn.execute(text("PRAGMA table_info(agent_runs)"))
        }
        assert {"prompt_tokens", "output_tokens", "finish_reason"} <= cols
        tables = {
            row[0]
            for row in await conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            )
        }
        assert "agent_run_feedback" in tables
        await conn.execute(
            text(
                "INSERT INTO agent_runs (status, prompt_tokens, output_tokens) "
                "VALUES ('ok', 3, 1)"
            )
        )
        run_id = (
            await conn.execute(text("SELECT id FROM agent_runs"))
        ).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO agent_run_feedback "
                "(agent_run_id, kind, severity, title, body, dedupe_key, source) "
                "VALUES (:rid, 'bug', 'low', 't', 'b', 'abc', 'friction')"
            ),
            {"rid": run_id},
        )
        count = (
            await conn.execute(text("SELECT COUNT(*) FROM agent_run_feedback"))
        ).scalar_one()
        assert int(count) == 1
    await engine.dispose()


def test_models_roundtrip_columns():
    assert AgentRun.__tablename__ == "agent_runs"
    assert "prompt_tokens" in AgentRun.__table__.c
    assert AgentRunFeedback.__tablename__ == "agent_run_feedback"
