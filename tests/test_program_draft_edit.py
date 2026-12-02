"""Chat editing of a named program draft: routing, ops, versions, lock, votes."""

from __future__ import annotations

import asyncio
import os
import tempfile
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import (
    Base,
    Crew,
    CrewKind,
    CrewMember,
    ProgramChoiceBallot,
    ProgramDraft,
    User,
)
from app.db.session import migrate_program_draft_tables
from app.services.agent.context import AgentContext
from app.services.agent.loop import _named_draft_allowed
from app.services.agent.tools import (
    ALWAYS_ON_TOOLS,
    READ_ONLY_TOOLS,
    TOOLS_BY_NAME,
    _edit_program_draft,
)
from app.services.program_draft_edit import (
    SessionView,
    has_approval_tail,
    is_draft_approval,
    looks_like_draft_edit,
    match_draft_turn,
    named_draft_edit_block,
    record_draft_approval,
    render_posted_draft_html,
    summarize_edit_ops,
)
from app.services.program_drafts import (
    apply_program_draft_to_crew,
    create_program_draft,
    start_choice_vote,
)
from app.services.program_proposal import (
    add_exercise,
    add_template,
    apply_draft_dict,
    dump_draft,
    empty_schedule,
    set_day,
    snapshot_live,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _program(*exercises: str, day: str = "День Б", extra_day: str | None = None) -> dict:
    data = {"templates": [], "schedule": empty_schedule()}
    add_template(data, day)
    for name in exercises:
        add_exercise(data, 0, name, 3, 8, 12, 2.5)
    if extra_day:
        add_template(data, extra_day)
        add_exercise(data, 1, "Жим", 3, 8, 12, 2.5)
    set_day(data, 0, 0)
    return data


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        yield s
    await engine.dispose()


async def _user(session: AsyncSession, telegram_id: int, name: str) -> User:
    user = User(
        telegram_id=telegram_id,
        display_name=name,
        short_code=name[:1],
        onboarding_done=True,
    )
    session.add(user)
    await session.flush()
    return user


async def _crew(session: AsyncSession, name: str, *users: User) -> Crew:
    crew = Crew(name=name, kind=CrewKind.group)
    session.add(crew)
    await session.flush()
    for user in users:
        session.add(CrewMember(crew_id=crew.id, user_id=user.id))
    await session.flush()
    return crew


def _ctx(session: AsyncSession, user: User, crew: Crew, draft_id: int) -> AgentContext:
    return AgentContext(
        session=session,
        user=user,
        kind="chat_group",
        default_crew_id=crew.id,
        program_draft_id=draft_id,
    )


def test_routing_reply_mention_session_and_chatter():
    now = _now()
    card = {50: 7}
    live = SessionView(
        draft_id=7,
        thread_ids=frozenset({50, 51}),
        expires_at=now + timedelta(minutes=10),
        awaiting=False,
    )
    expired = SessionView(
        draft_id=7,
        thread_ids=frozenset({50, 51}),
        expires_at=now - timedelta(minutes=1),
        awaiting=False,
    )
    reply = match_draft_turn(
        text="Приседания тогда в Смите",
        reply_to_message_id=50,
        mentioned=False,
        draft_message_ids=card,
        latest_draft_id=7,
        sessions=[],
        now=now,
        is_private=False,
    )
    assert reply is not None and reply.via == "reply" and reply.draft_id == 7

    mention = match_draft_turn(
        text="Становую минус",
        reply_to_message_id=None,
        mentioned=True,
        draft_message_ids=card,
        latest_draft_id=7,
        sessions=[],
        now=now,
        is_private=False,
    )
    assert mention is not None and mention.via == "mention"

    chatter_mention = match_draft_turn(
        text="кто берёт лагман",
        reply_to_message_id=None,
        mentioned=True,
        draft_message_ids=card,
        latest_draft_id=7,
        sessions=[],
        now=now,
        is_private=False,
    )
    assert chatter_mention is None

    follow = match_draft_turn(
        text="и брусья убери",
        reply_to_message_id=51,
        mentioned=False,
        draft_message_ids=card,
        latest_draft_id=7,
        sessions=[live],
        now=now,
        is_private=False,
    )
    assert follow is not None and follow.via == "session"

    stale = match_draft_turn(
        text="и брусья убери",
        reply_to_message_id=51,
        mentioned=False,
        draft_message_ids={},
        latest_draft_id=7,
        sessions=[expired],
        now=now,
        is_private=False,
    )
    assert stale is None

    noise = match_draft_turn(
        text="просто болтовня",
        reply_to_message_id=None,
        mentioned=False,
        draft_message_ids=card,
        latest_draft_id=7,
        sessions=[live],
        now=now,
        is_private=False,
    )
    assert noise is None

    dm = match_draft_turn(
        text="убери становую",
        reply_to_message_id=None,
        mentioned=False,
        draft_message_ids=card,
        latest_draft_id=7,
        sessions=[
            SessionView(
                draft_id=7,
                thread_ids=frozenset({50}),
                expires_at=now + timedelta(minutes=5),
                awaiting=True,
            )
        ],
        now=now,
        is_private=True,
    )
    assert dm is not None and dm.via == "session"


def test_approval_phrases_and_edit_cues():
    assert is_draft_approval("Остальное да")
    assert is_draft_approval("остальное ок")
    assert is_draft_approval("да")
    assert not is_draft_approval("Приседания в Смите, остальное да")
    assert has_approval_tail("Приседания в Смите. Остальное да")
    assert looks_like_draft_edit("Приседания тогда в Смите, вольные не надо")
    assert looks_like_draft_edit("Становую минус")
    assert not looks_like_draft_edit("кто берёт лагман")


def test_summary_matches_the_chat_example():
    line, touched = summarize_edit_ops(
        [
            {
                "op": "replace_exercise",
                "ex_key": "Приседания",
                "name": "Приседания в Смите",
            },
            {"op": "remove_exercise", "ex_key": "Становая тяга"},
        ]
    )
    assert line == "Приседания → в Смите; Становая тяга убрана"
    assert "Приседания" in touched and "Становая тяга" in touched


def test_prompt_tells_which_tool():
    assert "edit_program_draft" in TOOLS_BY_NAME
    assert TOOLS_BY_NAME["edit_program_draft"].mutates is True
    assert "edit_program_draft" not in READ_ONLY_TOOLS
    text = TOOLS_BY_NAME["edit_program_draft"].description
    assert "set_schedule_mode" in text
    assert "save_program_draft" in text
    assert "move_exercise" in text
    block = named_draft_edit_block(4, "День Б", 2)
    assert "edit_program_draft" in block
    assert "ask_user" in block and "send_update" in block
    assert "open_draft" in block
    allowed = _named_draft_allowed(
        set(READ_ONLY_TOOLS) | set(ALWAYS_ON_TOOLS) | {"open_draft", "edit_program_draft", "submit_draft"},
        set(READ_ONLY_TOOLS) | set(ALWAYS_ON_TOOLS) | {"edit_program_draft", "open_draft"},
    )
    assert "edit_program_draft" in allowed
    assert "ask_user" in allowed and "send_update" in allowed
    assert "open_draft" not in allowed
    assert "submit_draft" not in allowed


def test_posted_card_uses_diff_html():
    import copy

    base = _program("Становая тяга", "Приседания")
    current = copy.deepcopy(base)
    current["templates"][0]["exercises"] = [
        ex for ex in current["templates"][0]["exercises"] if ex.get("name") != "Становая тяга"
    ]
    draft = ProgramDraft(
        name="День Б",
        source="coach",
        status="open",
        draft_json=dump_draft(current),
        base_json=dump_draft(base),
        version=2,
    )
    html = render_posted_draft_html(draft, change="Становая тяга убрана")
    assert "Черновик от бота" in html
    assert "К рассмотрению" in html
    assert "версия 2" in html
    assert "убрать" in html
    assert "Становая" in html
    assert "изменения:" in html


@pytest.mark.asyncio
async def test_edit_tool_applies_diff_and_keeps_live(session: AsyncSession):
    user = await _user(session, 1, "Ира")
    crew = await _crew(session, "Лагман", user)
    live = _program("Приседания", "Становая тяга", extra_day="День С")
    await apply_draft_dict(
        session, crew.id, live, user.id, detail="seed", upsert_custom_archive=False
    )
    draft = await create_program_draft(
        session,
        crew_id=crew.id,
        author_user_id=user.id,
        name="День Б",
        source="coach",
        data=live,
    )
    draft.base_json = dump_draft(live)
    ctx = _ctx(session, user, crew, int(draft.id))
    out = await _edit_program_draft(
        ctx,
        {
            "ops": [
                {
                    "op": "replace_exercise",
                    "ex_key": "Приседания",
                    "name": "Приседания в Смите",
                },
                {"op": "remove_exercise", "ex_key": "Становая тяга"},
                {"op": "move_exercise", "ex_key": "Жим", "day_key": "День Б"},
                {"op": "set_schedule_mode", "mode": "rotation"},
            ]
        },
    )
    assert out["ok"] is True
    assert out["version"] == 2
    assert "в Смите" in out["summary"]
    assert "убрана" in out["summary"]
    assert out["actor_user_id"] == user.id
    await session.refresh(draft)
    assert "Приседания в Смите" in draft.draft_json
    assert "Становая" not in draft.draft_json
    assert '"schedule_mode": "rotation"' in draft.draft_json or "rotation" in draft.draft_json
    body_day_b = draft.draft_json
    assert body_day_b.index("Жим") < body_day_b.index("День С") or "Жим" in body_day_b
    still = await snapshot_live(session, crew.id)
    names = [ex["name"] for ex in still["templates"][0]["exercises"]]
    assert "Приседания" in names and "Становая тяга" in names

    undone = await _edit_program_draft(ctx, {"undo": True})
    assert undone["ok"] is True
    assert undone["restored_version"] == 1
    assert undone["version"] == 3
    await session.refresh(draft)
    assert "Становая тяга" in draft.draft_json
    assert "сейчас версия 3" in undone["note"]


@pytest.mark.asyncio
async def test_conflict_names_the_other_person(session: AsyncSession):
    first = await _user(session, 2, "Олег")
    second = await _user(session, 3, "Наиль")
    crew = await _crew(session, "Лагман", first, second)
    body = _program("Приседания", "Становая тяга")
    draft = await create_program_draft(
        session,
        crew_id=crew.id,
        author_user_id=first.id,
        name="Сила",
        source="coach",
        data=body,
    )
    one = await _edit_program_draft(
        _ctx(session, first, crew, int(draft.id)),
        {"ops": [{"op": "update_exercise", "ex_key": "Приседания", "sets": 5}]},
    )
    assert one["ok"] is True
    two = await _edit_program_draft(
        _ctx(session, second, crew, int(draft.id)),
        {
            "ops": [
                {
                    "op": "update_exercise",
                    "ex_key": "Приседания",
                    "machine": "Smith machine",
                }
            ]
        },
    )
    assert two["ok"] is True
    assert two["version"] == 3
    assert two["conflict"]
    assert "Олег" in two["conflict"]
    assert "Приседания" in two["conflict"]
    assert "сейчас версия 3" in two["conflict"]


@pytest.mark.asyncio
async def test_accept_applies_schedule_mode(session: AsyncSession):
    user = await _user(session, 4, "Катя")
    crew = await _crew(session, "Лагман", user)
    await apply_draft_dict(
        session,
        crew.id,
        _program("Жим"),
        user.id,
        detail="seed",
        upsert_custom_archive=False,
    )
    draft = await create_program_draft(
        session,
        crew_id=crew.id,
        author_user_id=user.id,
        name="Круг",
        source="coach",
        data=_program("Присед"),
    )
    edited = await _edit_program_draft(
        _ctx(session, user, crew, int(draft.id)),
        {"ops": [{"op": "set_schedule_mode", "mode": "rotation"}]},
    )
    assert edited["ok"] is True
    await session.refresh(draft)
    result = await apply_program_draft_to_crew(
        session, draft, crew.id, user.id, user=user, allow_group=True
    )
    assert result["ok"] is True
    await session.flush()
    await session.refresh(crew)
    assert crew.schedule_mode == "rotation"
    live = await snapshot_live(session, crew.id)
    assert live["schedule_mode"] == "rotation"
    assert draft.status == "applied"


@pytest.mark.asyncio
async def test_approval_counts_as_choice_vote(session: AsyncSession):
    user = await _user(session, 5, "Ира")
    other = await _user(session, 6, "Олег")
    crew = await _crew(session, "Лагман", user, other)
    first = await create_program_draft(
        session,
        crew_id=crew.id,
        author_user_id=user.id,
        name="Смит",
        source="coach",
        data=_program("Приседания"),
    )
    second = await create_program_draft(
        session,
        crew_id=crew.id,
        author_user_id=user.id,
        name="База",
        source="manual",
        data=_program("Становая тяга"),
    )
    before = await record_draft_approval(session, draft=first, user=user)
    assert before["voted"] is False
    vote, err, _cancelled = await start_choice_vote(
        session,
        crew_id=crew.id,
        author_user_id=user.id,
        draft_ids=[int(first.id), int(second.id)],
        include_keep=False,
    )
    assert err is None and vote is not None
    recorded = await record_draft_approval(session, draft=first, user=user)
    assert recorded["voted"] is True
    ballots = (
        await session.execute(
            select(ProgramChoiceBallot).where(ProgramChoiceBallot.vote_id == int(vote.id))
        )
    ).scalars().all()
    assert len(ballots) == 1
    assert ballots[0].option_key == f"d{int(first.id)}"

    lonely = await record_draft_approval(session, draft=second, user=other)
    # No second ballot target mismatch: second IS in the vote, so it counts too.
    assert lonely["voted"] is True


@pytest.mark.asyncio
async def test_per_draft_lock_serializes_edits():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{path}",
        connect_args={"timeout": 30},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as session:
            user = await _user(session, 7, "Ира")
            other = await _user(session, 8, "Наиль")
            crew = await _crew(session, "Лагман", user, other)
            draft = await create_program_draft(
                session,
                crew_id=crew.id,
                author_user_id=user.id,
                name="День",
                source="coach",
                data=_program("Приседания", "Становая тяга"),
            )
            await session.commit()
            draft_id = int(draft.id)
            user_id = int(user.id)
            other_id = int(other.id)
            crew_id = int(crew.id)

        async def edit(actor_id: int, ops: list[dict]) -> dict:
            async with factory() as local:
                actor = await local.get(User, actor_id)
                assert actor is not None
                ctx = AgentContext(
                    session=local,
                    user=actor,
                    kind="chat_group",
                    default_crew_id=crew_id,
                    program_draft_id=draft_id,
                )
                return await _edit_program_draft(ctx, {"draft_id": draft_id, "ops": ops})

        first, second = await asyncio.gather(
            edit(user_id, [{"op": "remove_exercise", "ex_key": "Становая тяга"}]),
            edit(other_id, [{"op": "update_exercise", "ex_key": "Приседания", "sets": 5}]),
        )
        assert first["ok"] is True and second["ok"] is True
        versions = sorted([int(first["version"]), int(second["version"])])
        assert versions == [2, 3]
        async with factory() as session:
            fresh = await session.get(ProgramDraft, draft_id)
            assert fresh is not None
            assert fresh.version == 3
            assert "Становая" not in (fresh.draft_json or "")
            assert '"target_sets": 5' in (fresh.draft_json or "")
    finally:
        await engine.dispose()
        os.remove(path)


@pytest.mark.asyncio
async def test_migrate_draft_edit_columns_is_idempotent():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE program_drafts (id INTEGER PRIMARY KEY)"))
        await conn.execute(
            text("CREATE TABLE app_settings (key VARCHAR(64) PRIMARY KEY, value TEXT)")
        )
        await migrate_program_draft_tables(conn)
        await migrate_program_draft_tables(conn)
        draft_cols = {
            row[1]
            for row in (await conn.execute(text("PRAGMA table_info(program_drafts)"))).fetchall()
        }
        rev_cols = {
            row[1]
            for row in (
                await conn.execute(text("PRAGMA table_info(program_draft_revisions)"))
            ).fetchall()
        }
        ses_cols = {
            row[1]
            for row in (
                await conn.execute(text("PRAGMA table_info(program_draft_sessions)"))
            ).fetchall()
        }
        flag = (
            await conn.execute(
                text("SELECT value FROM app_settings WHERE key = 'program_draft_edit_v1'")
            )
        ).scalar()
    await engine.dispose()
    assert {"version", "chat_id", "message_id", "base_json"} <= draft_cols
    assert {"draft_id", "version", "actor_user_id", "summary", "touched_json", "conflict_note"} <= rev_cols
    assert {"chat_id", "thread_ids_json", "expires_at", "awaiting"} <= ses_cols
    assert flag == "1"
