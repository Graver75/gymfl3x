"""Named program drafts and the group choice vote."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import (
    Base,
    Crew,
    CrewKind,
    CrewMember,
    ProgramChangeLog,
    ProgramDraft,
    User,
    WorkoutTemplate,
)
from app.db.session import migrate_program_draft_tables
from app.services.agent.context import AgentContext
from app.services.agent.loop import _edit_intent
from app.services.agent.tools import READ_ONLY_TOOLS, TOOLS_BY_NAME, _save_program_draft
from app.services.program_drafts import (
    KEEP_KEY,
    apply_program_draft_to_crew,
    cast_choice_ballot,
    create_program_draft,
    decide_choice,
    delete_program_draft,
    detach_live_ids,
    duplicate_from_live,
    duplicate_program_draft,
    finalize_choice_vote,
    format_draft_card,
    normalize_coach_program,
    parse_options,
    start_choice_vote,
)
from app.services.program_proposal import (
    add_exercise,
    add_template,
    apply_draft_dict,
    empty_schedule,
    set_day,
    snapshot_live,
)
from app.keyboards import program_card_kb, program_empty_kb


def _now() -> datetime:
    return datetime.now(timezone.utc)


def test_program_card_links_drafts():
    card = program_card_kb(None)
    empty = program_empty_kb(can_pick=False)
    card_data = [b.callback_data for row in card.inline_keyboard for b in row]
    empty_data = [b.callback_data for row in empty.inline_keyboard for b in row]
    assert "pd:list" in card_data
    assert "pd:list" in empty_data


def test_normalize_russian_schedule():
    data = normalize_coach_program(
        {
            "templates": [
                {
                    "name": "Жим",
                    "exercises": [
                        {"name": "Жим лёжа", "sets": 4, "reps_min": 6, "reps_max": 8}
                    ],
                },
                {
                    "name": "Тяга",
                    "exercises": [{"name": "Тяга блока", "reps": 10}],
                },
            ],
            "schedule": {"Пн": "Жим", "ср": "Тяга", "Пт": "отдых"},
        }
    )
    assert data["schedule"]["0"]
    assert data["schedule"]["2"]
    assert data["schedule"]["0"] != data["schedule"]["2"]
    assert data["schedule"]["4"] is None
    assert data["templates"][1]["exercises"][0]["target_reps_min"] == 10
    assert data["templates"][1]["exercises"][0]["target_reps_max"] == 10
    assert "schedule_mode" not in data


def test_normalize_rotation_keeps_mode_order_and_reminders():
    data = normalize_coach_program(
        {
            "schedule_mode": "rotation",
            "rotation": ["Тяга", "Жим"],
            "reminder_weekdays": ["Ср", "Пн"],
            "templates": [
                {"name": "Жим", "exercises": [{"name": "Жим лёжа", "sets": 3, "reps": 8}]},
                {"name": "Тяга", "exercises": [{"name": "Тяга блока", "reps": 10}]},
            ],
            "schedule": {"Пн": "Жим", "Ср": "Тяга"},
        }
    )
    assert data["schedule_mode"] == "rotation"
    assert [t["name"] for t in data["templates"]] == ["Тяга", "Жим"]
    assert data["reminder_weekdays"] == [0, 2]
    assert data["schedule"]["0"] != data["schedule"]["2"]


def test_decide_quorum_deadline_and_tie():
    keys = ["d1", "d2", KEEP_KEY]
    deadline = _now() + timedelta(hours=48)
    wait = decide_choice([1, 2], {1: "d1"}, keys, now=_now(), deadline=deadline)
    assert wait.action == "wait"
    assert wait.waiting == 1

    won = decide_choice([1, 2], {1: "d1", 2: "d1"}, keys, now=_now(), deadline=deadline)
    assert won.action == "apply"
    assert won.winner_key == "d1"

    tie = decide_choice([1, 2], {1: "d1", 2: "d2"}, keys, now=_now(), deadline=deadline)
    assert tie.action == "tie"

    expired = decide_choice(
        [1, 2],
        {1: "d1"},
        keys,
        now=deadline + timedelta(minutes=1),
        deadline=deadline,
    )
    assert expired.action == "expire"

    late_tie = decide_choice(
        [1, 2],
        {1: "d1", 2: KEEP_KEY},
        keys,
        now=deadline + timedelta(minutes=1),
        deadline=deadline,
    )
    assert late_tie.action == "tie"


def test_save_variant_is_edit_intent():
    assert _edit_intent("сохрани это как черновик программы")
    assert _edit_intent("сделай вариант программы на 4 дня")
    assert not _edit_intent("как тебе такая программа на день ног?")


def test_save_tool_is_mutating_and_registered():
    assert "save_program_draft" in TOOLS_BY_NAME
    assert TOOLS_BY_NAME["save_program_draft"].mutates is True
    assert "list_program_drafts" in READ_ONLY_TOOLS
    assert "save_program_draft" not in READ_ONLY_TOOLS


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


async def _crew(session: AsyncSession, name: str, kind: CrewKind, *users: User) -> Crew:
    crew = Crew(name=name, kind=kind)
    session.add(crew)
    await session.flush()
    for user in users:
        session.add(CrewMember(crew_id=crew.id, user_id=user.id))
    await session.flush()
    return crew


def _program(day: str, exercise: str) -> dict:
    data = {"templates": [], "schedule": empty_schedule()}
    add_template(data, day)
    add_exercise(data, 0, exercise, 3, 8, 12, 2.5)
    set_day(data, 0, 0)
    return data


@pytest.mark.asyncio
async def test_duplicate_edit_and_delete(session: AsyncSession):
    user = await _user(session, 1, "Ира")
    crew = await _crew(session, "Solo", CrewKind.solo, user)
    await apply_draft_dict(
        session, crew.id, _program("Старая", "Тяга"), user.id, detail="seed", upsert_custom_archive=False
    )
    copy = await duplicate_from_live(session, crew_id=crew.id, author_user_id=user.id, name="Сила")
    assert copy.status == "open"
    assert copy.source == "manual"
    assert "Тяга" in copy.draft_json

    again = await duplicate_program_draft(session, copy, author_user_id=user.id)
    assert again.id != copy.id
    assert again.name.endswith("копия")
    assert "Тяга" in again.draft_json

    other = await _crew(session, "Лагман", CrewKind.group, user)
    moved = await duplicate_program_draft(
        session, copy, author_user_id=user.id, crew_id=other.id, name="В чат"
    )
    detached = detach_live_ids({"templates": [{"live_id": 9, "exercises": [{"live_id": 3}]}], "schedule": {}})
    assert detached["templates"][0]["live_id"] is None
    assert "live_id" not in moved.draft_json or '"live_id": null' in moved.draft_json or '"live_id": None' not in moved.draft_json

    err = await delete_program_draft(session, copy)
    assert err is None
    assert copy.status == "deleted"


@pytest.mark.asyncio
async def test_apply_solo_archives_previous(session: AsyncSession):
    user = await _user(session, 2, "Катя")
    crew = await _crew(session, "Своя", CrewKind.solo, user)
    user.active_crew_id = crew.id
    await apply_draft_dict(
        session, crew.id, _program("Старая", "Тяга"), user.id, detail="seed", upsert_custom_archive=False
    )
    variant = await duplicate_from_live(session, crew_id=crew.id, author_user_id=user.id, name="Новая")
    body = _program("Новая", "Присед")
    # keep it as a full replacement of the copied live ids by writing fresh json
    from app.services.program_proposal import dump_draft

    variant.draft_json = dump_draft(body)
    result = await apply_program_draft_to_crew(session, variant, crew.id, user.id, user=user)
    assert result["ok"] is True
    live = await snapshot_live(session, crew.id)
    assert live["templates"][0]["name"] == "Новая"
    assert live["templates"][0]["exercises"][0]["name"] == "Присед"
    archived = (
        await session.execute(
            select(ProgramDraft).where(ProgramDraft.source == "history", ProgramDraft.status == "archived")
        )
    ).scalars().all()
    assert archived
    assert "Тяга" in archived[0].draft_json
    assert variant.status == "applied"
    logs = (await session.execute(select(ProgramChangeLog.action))).scalars().all()
    assert "draft.archive" in logs
    assert "draft.applied" in logs


def _rotation_program() -> dict:
    return normalize_coach_program(
        {
            "schedule_mode": "rotation",
            "rotation": ["Спина", "Ноги"],
            "reminder_weekdays": "каждый день",
            "templates": [
                {"name": "Ноги", "exercises": [{"name": "Присед", "sets": 3, "reps": 8}]},
                {"name": "Спина", "exercises": [{"name": "Тяга", "sets": 3, "reps": 8}]},
            ],
        }
    )


@pytest.mark.asyncio
async def test_program_draft_and_vote_apply_rotation(session: AsyncSession):
    user = await _user(session, 20, "Нина")
    solo = await _crew(session, "Своя", CrewKind.solo, user)
    user.active_crew_id = solo.id
    await apply_draft_dict(
        session, solo.id, _program("Старая", "Жим"), user.id, detail="seed", upsert_custom_archive=False
    )
    body = _rotation_program()
    variant = await create_program_draft(
        session,
        crew_id=solo.id,
        author_user_id=user.id,
        name="Круг",
        source="coach",
        data=body,
    )
    from app.services.program_proposal import parse_draft

    stored = parse_draft(variant.draft_json)
    assert stored["schedule_mode"] == "rotation"
    assert [t["name"] for t in stored["templates"]] == ["Спина", "Ноги"]
    card = format_draft_card(variant)
    assert "Ротация" in card
    assert "Спина" in card and "Ноги" in card

    applied = await apply_program_draft_to_crew(session, variant, solo.id, user.id, user=user)
    assert applied["ok"] is True
    live = await snapshot_live(session, solo.id)
    assert live["schedule_mode"] == "rotation"
    assert [t["name"] for t in live["templates"]] == ["Спина", "Ноги"]
    assert live.get("reminder_weekdays") in (None, [])
    await session.refresh(solo)
    assert solo.schedule_mode == "rotation"
    positions = list(
        (
            await session.execute(
                select(WorkoutTemplate.name, WorkoutTemplate.rotation_position)
                .where(WorkoutTemplate.crew_id == solo.id)
                .order_by(WorkoutTemplate.rotation_position)
            )
        ).all()
    )
    assert positions == [("Спина", 0), ("Ноги", 1)]

    ira = await _user(session, 21, "Ира")
    katya = await _user(session, 22, "Катя")
    group = await _crew(session, "Тусовка", CrewKind.group, ira, katya)
    await apply_draft_dict(
        session, group.id, _program("Старая", "Жим"), ira.id, detail="seed", upsert_custom_archive=False
    )
    circle = await create_program_draft(
        session,
        crew_id=group.id,
        author_user_id=ira.id,
        name="Ротация",
        source="coach",
        data=_rotation_program(),
    )
    other = await duplicate_from_live(session, crew_id=group.id, author_user_id=katya.id, name="Как есть")
    vote, err, _old = await start_choice_vote(
        session,
        crew_id=group.id,
        author_user_id=ira.id,
        draft_ids=[circle.id, other.id],
        include_keep=False,
    )
    assert err is None and vote is not None
    options = parse_options(vote.options_json)
    winner = next(item for item in options if item["draft_id"] == circle.id)
    assert parse_draft(winner["draft_json"])["schedule_mode"] == "rotation"
    assert [t["name"] for t in parse_draft(winner["draft_json"])["templates"]] == ["Спина", "Ноги"]
    await cast_choice_ballot(session, vote.id, ira.id, winner["key"])
    await cast_choice_ballot(session, vote.id, katya.id, winner["key"])
    done = await finalize_choice_vote(session, vote.id)
    assert done["closed"] is True
    live = await snapshot_live(session, group.id)
    assert live["schedule_mode"] == "rotation"
    assert [t["name"] for t in live["templates"]] == ["Спина", "Ноги"]
    await session.refresh(group)
    assert group.schedule_mode == "rotation"


@pytest.mark.asyncio
async def test_choice_vote_applies_winner_and_keeps_history(session: AsyncSession):
    ira = await _user(session, 3, "Ира")
    katya = await _user(session, 4, "Катя")
    crew = await _crew(session, "Лагман", CrewKind.group, ira, katya)
    await apply_draft_dict(
        session, crew.id, _program("Старая", "Тяга"), ira.id, detail="seed", upsert_custom_archive=False
    )
    left = await duplicate_from_live(session, crew_id=crew.id, author_user_id=ira.id, name="Сила")
    right = await duplicate_from_live(session, crew_id=crew.id, author_user_id=katya.id, name="Объём")
    from app.services.program_proposal import dump_draft

    left.draft_json = dump_draft(_program("Сила", "Присед"))
    right.draft_json = dump_draft(_program("Объём", "Жим"))
    vote, err, _old = await start_choice_vote(
        session,
        crew_id=crew.id,
        author_user_id=ira.id,
        draft_ids=[left.id, right.id],
        include_keep=True,
    )
    assert err is None and vote is not None
    assert len(parse_options(vote.options_json)) == 3

    # Edit after launch must not change the snapshotted option.
    left.draft_json = dump_draft(_program("Сила", "Уже не то"))

    partial = await cast_choice_ballot(session, vote.id, ira.id, f"d{left.id}")
    assert partial["ok"] is True
    waiting = await finalize_choice_vote(session, vote.id)
    assert waiting["closed"] is False
    live = await snapshot_live(session, crew.id)
    assert live["templates"][0]["exercises"][0]["name"] == "Тяга"

    outsider = await _user(session, 5, "Петя")
    denied = await cast_choice_ballot(session, vote.id, outsider.id, f"d{left.id}")
    assert denied["ok"] is False

    await cast_choice_ballot(session, vote.id, katya.id, f"d{left.id}")
    done = await finalize_choice_vote(session, vote.id)
    assert done["closed"] is True
    assert done["status"] == "applied"
    live = await snapshot_live(session, crew.id)
    assert live["templates"][0]["name"] == "Сила"
    assert live["templates"][0]["exercises"][0]["name"] == "Присед"
    await session.refresh(left)
    await session.refresh(right)
    assert left.status == "open"  # edited after the snapshot, so it stays a draft
    assert right.status == "open"
    history = (
        await session.execute(
            select(ProgramDraft).where(ProgramDraft.source == "history")
        )
    ).scalars().all()
    assert history and "Тяга" in history[0].draft_json
    blocked = await delete_program_draft(session, right)
    assert blocked is None  # vote is closed, loser can be deleted

    logs = (await session.execute(select(ProgramChangeLog.action))).scalars().all()
    assert "choice.applied" in logs


@pytest.mark.asyncio
async def test_choice_tie_keep_and_expiry(session: AsyncSession):
    ira = await _user(session, 6, "Ира")
    katya = await _user(session, 7, "Катя")
    crew = await _crew(session, "Лагман", CrewKind.group, ira, katya)
    await apply_draft_dict(
        session, crew.id, _program("Старая", "Тяга"), ira.id, detail="seed", upsert_custom_archive=False
    )
    left = await duplicate_from_live(session, crew_id=crew.id, author_user_id=ira.id, name="Сила")
    right = await duplicate_from_live(session, crew_id=crew.id, author_user_id=katya.id, name="Объём")
    from app.services.program_proposal import dump_draft

    left.draft_json = dump_draft(_program("Сила", "Присед"))
    right.draft_json = dump_draft(_program("Объём", "Жим"))
    vote, err, _old = await start_choice_vote(
        session,
        crew_id=crew.id,
        author_user_id=ira.id,
        draft_ids=[left.id, right.id],
        include_keep=False,
    )
    assert err is None and vote is not None
    await cast_choice_ballot(session, vote.id, ira.id, f"d{left.id}")
    await cast_choice_ballot(session, vote.id, katya.id, f"d{right.id}")
    tie = await finalize_choice_vote(session, vote.id)
    assert tie["status"] == "open"
    live = await snapshot_live(session, crew.id)
    assert live["templates"][0]["exercises"][0]["name"] == "Тяга"

    # Switch breaks the tie.
    await cast_choice_ballot(session, vote.id, katya.id, f"d{left.id}")
    won = await finalize_choice_vote(session, vote.id)
    assert won["status"] == "applied"
    live = await snapshot_live(session, crew.id)
    assert live["templates"][0]["exercises"][0]["name"] == "Присед"

    # A fresh vote where everyone keeps the current program.
    vote2, err2, _old = await start_choice_vote(
        session,
        crew_id=crew.id,
        author_user_id=ira.id,
        draft_ids=[right.id],
        include_keep=True,
    )
    assert err2 is None and vote2 is not None
    await cast_choice_ballot(session, vote2.id, ira.id, KEEP_KEY)
    await cast_choice_ballot(session, vote2.id, katya.id, KEEP_KEY)
    kept = await finalize_choice_vote(session, vote2.id)
    assert kept["status"] == "applied"
    assert kept["winner_key"] == KEEP_KEY
    live = await snapshot_live(session, crew.id)
    assert live["templates"][0]["exercises"][0]["name"] == "Присед"
    templates = (
        await session.execute(select(WorkoutTemplate).where(WorkoutTemplate.crew_id == crew.id))
    ).scalars().all()
    assert len(templates) == 1

    # Deadline with a missing vote does not apply.
    extra = await duplicate_from_live(
        session, crew_id=crew.id, author_user_id=ira.id, name="Запас"
    )
    vote3, err3, _old = await start_choice_vote(
        session,
        crew_id=crew.id,
        author_user_id=ira.id,
        draft_ids=[extra.id, right.id],
        include_keep=False,
    )
    assert err3 is None and vote3 is not None
    await cast_choice_ballot(session, vote3.id, ira.id, f"d{right.id}")
    expired = await finalize_choice_vote(
        session, vote3.id, now=_now() + timedelta(hours=49)
    )
    assert expired["status"] == "expired"
    live = await snapshot_live(session, crew.id)
    assert live["templates"][0]["exercises"][0]["name"] == "Присед"
    open_left = await session.get(ProgramDraft, left.id)
    assert open_left is not None and open_left.status == "applied"


@pytest.mark.asyncio
async def test_save_program_draft_tool_does_not_touch_live(session: AsyncSession):
    user = await _user(session, 8, "Ира")
    crew = await _crew(session, "Лагман", CrewKind.group, user)
    await apply_draft_dict(
        session, crew.id, _program("Старая", "Тяга"), user.id, detail="seed", upsert_custom_archive=False
    )
    ctx = AgentContext(session=session, user=user, default_crew_id=crew.id)
    out = await _save_program_draft(
        ctx,
        {
            "name": "От тренера",
            "program": {
                "templates": [
                    {
                        "name": "Ноги",
                        "exercises": [{"name": "Присед", "sets": 5, "reps_min": 5, "reps_max": 5}],
                    }
                ],
                "schedule": {"Пн": "Ноги"},
            },
        },
    )
    assert out["ok"] is True
    assert out["program_draft_id"]
    assert "draft_id" not in out
    live = await snapshot_live(session, crew.id)
    assert live["templates"][0]["exercises"][0]["name"] == "Тяга"
    row = await session.get(ProgramDraft, int(out["program_draft_id"]))
    assert row is not None
    assert row.source == "coach"
    assert row.status == "open"
    assert "Присед" in row.draft_json


@pytest.mark.asyncio
async def test_migrate_program_drafts_is_idempotent():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE program_drafts (id INTEGER PRIMARY KEY)"))
        await migrate_program_draft_tables(conn)
        await migrate_program_draft_tables(conn)
        draft_cols = {row[1] for row in (await conn.execute(text("PRAGMA table_info(program_drafts)"))).fetchall()}
        vote_cols = {
            row[1] for row in (await conn.execute(text("PRAGMA table_info(program_choice_votes)"))).fetchall()
        }
        ballot_cols = {
            row[1] for row in (await conn.execute(text("PRAGMA table_info(program_choice_ballots)"))).fetchall()
        }
    await engine.dispose()
    assert {"name", "source", "status", "draft_json", "crew_id", "author_user_id"} <= draft_cols
    assert {"options_json", "deadline_at", "winner_key", "status"} <= vote_cols
    assert {"vote_id", "user_id", "option_key"} <= ballot_cols


def test_handlers_are_wired():
    import app.handlers.program_drafts as drafts
    from app.handlers import setup_routers

    root = setup_routers()
    names = [r.name for r in root.sub_routers]
    assert drafts.router.name == "program_drafts"
    assert "program_drafts" in names
    assert names.index("program_drafts") < names.index("group")
