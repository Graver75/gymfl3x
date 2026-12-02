"""Timed holds (plank), duration formatting, and the plank migration."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import (
    AppSetting,
    Base,
    Difficulty,
    ExerciseArchive,
    SessionSet,
    SessionStatus,
    TemplateExercise,
    User,
    WorkoutSession,
    WorkoutTemplate,
)
from app.handlers.workout import _logged_parts_from_sets, _upsert_logged_parts
from app.services.live_timers import (
    cancel,
    clamp_rest,
    elapsed_seconds,
    remaining_seconds,
    start_ticker,
)
from app.services.progression import (
    format_duration,
    format_logged_parts,
    format_segment,
    format_session_exercise,
    is_bodyweight,
    is_timed,
    suggest_next_duration,
)
from app.services.timed_migrate import (
    TIMED_MIGRATE_FLAG,
    TIMED_MIGRATE_FLAG_V2,
    convert_timed_set_values,
    migrate_timed_planks,
    migrate_timed_planks_v2,
    name_looks_timed,
)


class _Ex:
    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


def test_format_duration_short_and_clock():
    assert format_duration(45) == "45 с"
    assert format_duration(60) == "60 с"
    assert format_duration(90) == "1:30"
    assert format_duration(125) == "2:05"
    assert format_segment(12, 40) == "40×12"
    assert format_segment(0, 0, duration_sec=90) == "1:30"
    assert format_logged_parts(
        [
            {"set_number": 1, "drop_index": 0, "reps": 0, "weight": 0, "duration_sec": 60},
            {"set_number": 2, "drop_index": 0, "reps": 0, "weight": 0, "duration_sec": 75},
        ]
    ) == "60 с, 1:15"


def test_format_session_exercise_duration_not_reps():
    rows = [
        SessionSet(
            session_id=1,
            exercise_name="Планка",
            reps=0,
            weight=0,
            sets_count=1,
            difficulty=Difficulty.normal,
            volume=0,
            set_number=1,
            drop_index=0,
            duration_sec=45,
        ),
        SessionSet(
            session_id=1,
            exercise_name="Планка",
            reps=0,
            weight=0,
            sets_count=1,
            difficulty=Difficulty.normal,
            volume=0,
            set_number=2,
            drop_index=0,
            duration_sec=90,
        ),
    ]
    assert format_session_exercise(rows) == "45 с, 1:30"


def test_timed_excludes_bodyweight_and_suggests_seconds():
    plank = _Ex(timed=True, bodyweight=True, target_reps_min=30, target_reps_max=60, target_sets=3)
    legs = _Ex(timed=False, bodyweight=True, target_reps_min=10, target_reps_max=20, target_sets=3)
    assert is_timed(plank) and not is_bodyweight(plank)
    assert is_bodyweight(legs) and not is_timed(legs)
    nxt, note = suggest_next_duration(
        exercise=plank,
        last_duration=60,
        difficulty=Difficulty.easy,
        sets_count=3,
    )
    assert nxt == 65
    assert "1:05" in note
    same, _ = suggest_next_duration(
        exercise=plank,
        last_duration=45,
        difficulty=Difficulty.hard,
        sets_count=3,
    )
    assert same == 45


def test_name_looks_timed_is_conservative():
    assert name_looks_timed("Планка на локтях")
    assert name_looks_timed("планка прямая")
    assert name_looks_timed("Планка боковая 1")
    assert name_looks_timed("Боковая планка")
    assert name_looks_timed("Side Plank")
    assert name_looks_timed("Статика")
    assert name_looks_timed("Вис")
    assert name_looks_timed("Вис на турнике")
    assert name_looks_timed("Dead hold")
    assert not name_looks_timed("Подъём ног к корпусу")
    assert not name_looks_timed("Подъём коленей в висе")
    assert not name_looks_timed("Подъём ног в висе")
    assert not name_looks_timed("Жим лёжа")
    assert not name_looks_timed("household")
    assert not name_looks_timed("")


def test_convert_reps_as_seconds_and_keep_weighted():
    dur, reps, weight, action = convert_timed_set_values(weight=0, reps=45, duration_sec=None)
    assert (dur, reps, weight, action) == (45, 0, 0.0, "convert")
    dur, reps, weight, action = convert_timed_set_values(weight=10, reps=45, duration_sec=None)
    assert action == "keep"
    assert reps == 45 and weight == 10 and dur is None
    dur, reps, weight, action = convert_timed_set_values(weight=0, reps=0, duration_sec=30)
    assert action == "skip" and dur == 30


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        yield s
    await engine.dispose()


async def test_migration_converts_plank_and_is_idempotent(session: AsyncSession):
    user = User(telegram_id=7, display_name="A", short_code="A", onboarding_done=True)
    session.add(user)
    await session.flush()
    tpl = WorkoutTemplate(name="Core", hashtag="c")
    session.add(tpl)
    await session.flush()
    plank = TemplateExercise(
        template_id=tpl.id,
        name="Планка",
        bodyweight=True,
        timed=False,
        target_sets=3,
        target_reps_min=30,
        target_reps_max=60,
    )
    side = TemplateExercise(
        template_id=tpl.id,
        name="Боковая планка",
        bodyweight=True,
        position=1,
    )
    legs = TemplateExercise(
        template_id=tpl.id,
        name="Подъём ног к корпусу",
        bodyweight=True,
        position=2,
    )
    session.add_all([plank, side, legs])
    session.add(
        ExerciseArchive(
            name="Планка",
            name_key="планка",
            bodyweight=True,
            timed=False,
        )
    )
    ws = WorkoutSession(
        user_id=user.id,
        template_id=tpl.id,
        session_date=date(2026, 11, 1),
        status=SessionStatus.finished,
    )
    session.add(ws)
    await session.flush()
    clear = SessionSet(
        session_id=ws.id,
        exercise_id=plank.id,
        exercise_name="Планка",
        reps=45,
        weight=0,
        sets_count=1,
        difficulty=Difficulty.normal,
        volume=45,
        set_number=1,
        drop_index=0,
    )
    weighted = SessionSet(
        session_id=ws.id,
        exercise_id=plank.id,
        exercise_name="Планка",
        reps=20,
        weight=10,
        sets_count=1,
        difficulty=Difficulty.normal,
        volume=200,
        set_number=2,
        drop_index=0,
    )
    legs_set = SessionSet(
        session_id=ws.id,
        exercise_id=legs.id,
        exercise_name="Подъём ног к корпусу",
        reps=12,
        weight=0,
        sets_count=1,
        difficulty=Difficulty.normal,
        volume=12,
        set_number=1,
        drop_index=0,
    )
    session.add_all([clear, weighted, legs_set])
    await session.commit()

    stats = await migrate_timed_planks(session)
    assert stats.sets_converted == 1
    assert stats.sets_kept == 1
    assert weighted.id in stats.kept_ids

    await session.refresh(plank)
    await session.refresh(side)
    await session.refresh(legs)
    await session.refresh(clear)
    await session.refresh(weighted)
    await session.refresh(legs_set)
    assert plank.timed and not plank.bodyweight
    assert side.timed and not side.bodyweight
    assert legs.bodyweight and not legs.timed
    assert clear.duration_sec == 45 and clear.reps == 0 and clear.weight == 0
    assert weighted.duration_sec is None and weighted.reps == 20 and weighted.weight == 10
    assert legs_set.reps == 12 and legs_set.duration_sec is None
    assert await session.get(AppSetting, TIMED_MIGRATE_FLAG) is not None

    again = await migrate_timed_planks(session)
    assert again.skipped
    await session.refresh(clear)
    assert clear.duration_sec == 45 and clear.reps == 0


async def test_v2_marks_plank_variants_and_skips_when_flag_set(session: AsyncSession):
    """v1 is already set in prod, so v2 must run on its own flag."""
    session.add(AppSetting(key=TIMED_MIGRATE_FLAG, value="1"))
    user = User(telegram_id=9, display_name="C", short_code="C", onboarding_done=True)
    session.add(user)
    await session.flush()
    tpl = WorkoutTemplate(name="Core", hashtag="c")
    session.add(tpl)
    await session.flush()
    elbows = TemplateExercise(
        template_id=tpl.id,
        name="Планка на локтях",
        bodyweight=True,
        timed=False,
        target_sets=3,
        target_reps_min=30,
        target_reps_max=60,
    )
    side = TemplateExercise(
        template_id=tpl.id,
        name="Планка боковая 1",
        bodyweight=True,
        timed=False,
        position=1,
    )
    legs = TemplateExercise(
        template_id=tpl.id,
        name="Подъём ног к корпусу",
        bodyweight=True,
        position=2,
    )
    hanging = TemplateExercise(
        template_id=tpl.id,
        name="Подъём коленей в висе",
        bodyweight=True,
        position=3,
    )
    session.add_all([elbows, side, legs, hanging])
    ws = WorkoutSession(
        user_id=user.id,
        template_id=tpl.id,
        session_date=date(2026, 11, 3),
        status=SessionStatus.finished,
    )
    session.add(ws)
    await session.flush()
    zero = SessionSet(
        session_id=ws.id,
        exercise_id=elbows.id,
        exercise_name="Планка прямая",
        reps=40,
        weight=0,
        sets_count=1,
        difficulty=Difficulty.normal,
        volume=40,
        set_number=1,
        drop_index=0,
    )
    weighted = SessionSet(
        session_id=ws.id,
        exercise_id=elbows.id,
        exercise_name="Планка обратная",
        reps=12,
        weight=8,
        sets_count=1,
        difficulty=Difficulty.normal,
        volume=96,
        set_number=2,
        drop_index=0,
    )
    already = SessionSet(
        session_id=ws.id,
        exercise_id=side.id,
        exercise_name="Планка боковая 2",
        reps=0,
        weight=0,
        sets_count=1,
        difficulty=Difficulty.normal,
        volume=0,
        set_number=1,
        drop_index=0,
        duration_sec=30,
    )
    legs_set = SessionSet(
        session_id=ws.id,
        exercise_id=legs.id,
        exercise_name="Подъём ног к корпусу",
        reps=15,
        weight=0,
        sets_count=1,
        difficulty=Difficulty.normal,
        volume=15,
        set_number=1,
        drop_index=0,
    )
    session.add_all([zero, weighted, already, legs_set])
    await session.commit()

    stats = await migrate_timed_planks_v2(session)
    assert stats.sets_converted == 1
    assert weighted.id in stats.kept_ids
    await session.refresh(elbows)
    await session.refresh(side)
    await session.refresh(legs)
    await session.refresh(hanging)
    await session.refresh(zero)
    await session.refresh(weighted)
    await session.refresh(already)
    await session.refresh(legs_set)
    assert elbows.timed and not elbows.bodyweight
    assert side.timed and not side.bodyweight
    assert legs.bodyweight and not legs.timed
    assert hanging.bodyweight and not hanging.timed
    assert zero.duration_sec == 40 and zero.reps == 0 and zero.weight == 0
    assert weighted.duration_sec is None and weighted.reps == 12 and weighted.weight == 8
    assert already.duration_sec == 30 and already.reps == 0
    assert legs_set.reps == 15 and legs_set.duration_sec is None
    assert await session.get(AppSetting, TIMED_MIGRATE_FLAG_V2) is not None

    again = await migrate_timed_planks_v2(session)
    assert again.skipped
    await session.refresh(zero)
    assert zero.duration_sec == 40 and zero.reps == 0


async def test_logged_parts_keep_duration(session: AsyncSession):
    user = User(telegram_id=8, display_name="B", short_code="B", onboarding_done=True)
    session.add(user)
    await session.flush()
    tpl = WorkoutTemplate(name="Core", hashtag="c")
    session.add(tpl)
    await session.flush()
    plank = TemplateExercise(template_id=tpl.id, name="Планка", timed=True, bodyweight=False)
    session.add(plank)
    ws = WorkoutSession(
        user_id=user.id,
        template_id=tpl.id,
        session_date=date(2026, 11, 2),
        status=SessionStatus.active,
    )
    session.add(ws)
    await session.commit()
    logged = [
        {
            "set_number": 1,
            "drop_index": 0,
            "weight": 0.0,
            "reps": 0,
            "duration_sec": 75,
            "rpe": None,
        }
    ]
    await _upsert_logged_parts(
        session,
        ws,
        exercise_id=plank.id,
        exercise_name="Планка",
        logged=logged,
    )
    await session.commit()
    rows = list((await session.execute(select(SessionSet))).scalars().all())
    assert rows[0].duration_sec == 75
    assert rows[0].reps == 0
    parts = _logged_parts_from_sets(rows)
    assert parts[0]["duration_sec"] == 75
    assert format_logged_parts(parts) == "1:15"


class _Bot:
    def __init__(self):
        self.edits: list[str] = []
        self.sent: list[str] = []

    async def edit_message_text(self, text, chat_id, message_id, reply_markup=None):
        self.edits.append(text)

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append(text)


async def test_rest_ticker_notifies_once_and_cancel_stops_it():
    assert clamp_rest(90) == 90
    assert clamp_rest(-5) == 0
    assert clamp_rest(9999) == 300
    assert elapsed_seconds(1000, now=1005) == 5
    assert remaining_seconds(1000, 90, now=1030) == 60

    bot = _Bot()
    import time

    started = time.time() - 10
    box = {"started": started, "total": 10, "n": 0}

    async def render():
        box["n"] += 1
        return f"tick {box['n']}", None

    done = asyncio.Event()

    async def on_done():
        await bot.send_message(1, "done")
        done.set()

    def stop_when():
        return remaining_seconds(box["started"], box["total"]) <= 0

    await start_ticker(
        bot,
        chat_id=1,
        user_id=2,
        message_id=3,
        kind="rest",
        box=box,
        render=render,
        stop_when=stop_when,
        on_done=on_done,
        interval=0.01,
    )
    await asyncio.wait_for(done.wait(), timeout=1)
    assert bot.sent == ["done"]
    await cancel(1, 2)

    bot2 = _Bot()
    calls = {"n": 0}

    async def render2():
        calls["n"] += 1
        return f"h {calls['n']}", None

    await start_ticker(
        bot2,
        chat_id=5,
        user_id=6,
        message_id=7,
        kind="hold",
        box={},
        render=render2,
        interval=0.01,
    )
    await asyncio.sleep(0.05)
    await cancel(5, 6)
    frozen = calls["n"]
    await asyncio.sleep(0.05)
    assert frozen == calls["n"]
    assert frozen >= 1
