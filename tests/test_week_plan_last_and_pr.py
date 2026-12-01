"""last_logged_sets identity, guard-plan wording, PR line by volume."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import (
    Base,
    Difficulty,
    SessionSet,
    SessionStatus,
    TemplateExercise,
    User,
    WorkoutSession,
    WorkoutTemplate,
)
from app.services.history import format_pr_line
from app.services.week_plan import (
    _round_down,
    guard_plan_sets,
    history_names_for,
    last_logged_sets,
)


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        yield s
    await engine.dispose()


def test_history_names_for_explicit_synonyms_only():
    names = history_names_for("Хаммер плечи")
    assert "Hammer Strength плечи" in names
    # Generic shared handle is not a synonym of another movement
    assert history_names_for("Трицепс палка") == {"Трицепс палка"}
    assert "Верхняя тяга палка" not in history_names_for("Трицепс палка")


def test_format_pr_line_max_weight_and_volume_set():
    line = format_pr_line(
        {"best_weight": 25, "best_set_weight": 22.5, "best_reps": 12}
    )
    assert line == "PR: макс. вес 25 кг, лучший сет по объёму 22.5×12"


def test_format_pr_line_bodyweight_reps():
    assert format_pr_line({"best_weight": 0, "best_reps": 15}) == "PR: 15 повт"


def test_guard_heavy_is_a_floor_and_wording_matches():
    ex = TemplateExercise(
        name="Трицепс палка",
        target_sets=2,
        target_reps_min=12,
        target_reps_max=15,
    )
    # Last 60 kg was not clean (below min reps) — floor = round_down(60*0.7)=40
    last = [{"kg": 60.0, "reps": 6, "drop": False}, {"kg": 60.0, "reps": 8, "drop": False}]
    # LLM reasonably proposed this exercise's own last (~25)
    proposed = [{"n": 1, "kg": 25.0, "reps": 12, "rpe": 9}, {"n": 2, "kg": 25.0, "reps": 14, "rpe": 9}]
    sets, note = guard_plan_sets(ex, proposed, last)
    assert _round_down(60 * 0.7) == 40
    assert [s["kg"] for s in sets] == [40.0, 40.0]
    assert note is not None
    assert "не ставь ниже 40 кг" in note
    assert "сбрось максимум" not in note
    assert "60 кг" in note


def test_guard_leaves_plan_alone_when_already_above_floor():
    ex = TemplateExercise(
        name="Трицепс палка",
        target_sets=2,
        target_reps_min=12,
        target_reps_max=15,
    )
    last = [{"kg": 25.0, "reps": 10, "drop": False}, {"kg": 25.0, "reps": 8, "drop": False}]
    proposed = [{"n": 1, "kg": 25.0, "reps": 12, "rpe": 9}, {"n": 2, "kg": 25.0, "reps": 14, "rpe": 9}]
    sets, note = guard_plan_sets(ex, proposed, last)
    assert _round_down(25 * 0.7) == 17.5
    assert [s["kg"] for s in sets] == [25.0, 25.0]
    assert note is None


def _add_set(session, ws, *, exercise, kg, reps, set_number, drop=0, difficulty=Difficulty.hard):
    session.add(
        SessionSet(
            session_id=ws.id,
            exercise_id=exercise.id,
            exercise_name=exercise.name,
            reps=reps,
            weight=kg,
            sets_count=1,
            difficulty=difficulty,
            volume=kg * reps,
            set_number=set_number,
            drop_index=drop,
        )
    )


@pytest.mark.asyncio
async def test_last_logged_sets_does_not_merge_shared_machine(session: AsyncSession):
    user = User(telegram_id=2, display_name="Ruslan", short_code="R", onboarding_done=True)
    chest = WorkoutTemplate(name="День груди", hashtag="#chest")
    back = WorkoutTemplate(name="День спины", hashtag="#back")
    session.add_all([user, chest, back])
    await session.flush()
    tri = TemplateExercise(
        template_id=chest.id,
        name="Трицепс палка",
        machine_name="палка",
        target_sets=2,
        target_reps_min=12,
        target_reps_max=15,
        position=1,
    )
    pulldown = TemplateExercise(
        template_id=back.id,
        name="Верхняя тяга палка",
        machine_name="палка",
        target_sets=2,
        target_reps_min=10,
        target_reps_max=12,
        position=1,
    )
    session.add_all([tri, pulldown])
    await session.flush()

    chest_day = WorkoutSession(
        user_id=user.id,
        template_id=chest.id,
        session_date=date(2026, 11, 24),
        status=SessionStatus.finished,
        started_at=datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 24, 18, 0, tzinfo=timezone.utc),
    )
    back_day = WorkoutSession(
        user_id=user.id,
        template_id=back.id,
        session_date=date(2026, 11, 27),
        status=SessionStatus.finished,
        started_at=datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc),
    )
    session.add_all([chest_day, back_day])
    await session.flush()
    _add_set(session, chest_day, exercise=tri, kg=25, reps=10, set_number=1)
    _add_set(session, chest_day, exercise=tri, kg=25, reps=8, set_number=2)
    _add_set(session, back_day, exercise=pulldown, kg=60, reps=6, set_number=1)
    _add_set(session, back_day, exercise=pulldown, kg=60, reps=8, set_number=2)
    await session.flush()

    last = await last_logged_sets(session, user.id, [tri, pulldown])
    assert [s["kg"] for s in last[tri.id]] == [25.0, 25.0]
    assert [s["reps"] for s in last[tri.id]] == [10, 8]
    assert [s["kg"] for s in last[pulldown.id]] == [60.0, 60.0]


@pytest.mark.asyncio
async def test_last_logged_sets_merges_explicit_hammer_synonym(session: AsyncSession):
    user = User(telegram_id=3, display_name="Ivan", short_code="И", onboarding_done=True)
    tpl = WorkoutTemplate(name="День груди", hashtag="#chest")
    session.add_all([user, tpl])
    await session.flush()
    hammer = TemplateExercise(
        template_id=tpl.id,
        name="Хаммер плечи",
        machine_name="Hammer Strength Iso-Lateral Shoulder Press",
        target_sets=3,
        target_reps_min=8,
        target_reps_max=12,
        position=1,
    )
    session.add(hammer)
    await session.flush()
    ws = WorkoutSession(
        user_id=user.id,
        template_id=tpl.id,
        session_date=date(2026, 10, 1),
        status=SessionStatus.finished,
        started_at=datetime(2026, 10, 1, 15, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 10, 1, 16, 0, tzinfo=timezone.utc),
    )
    session.add(ws)
    await session.flush()
    # Logged under the old English name, no template id (imported history)
    session.add(
        SessionSet(
            session_id=ws.id,
            exercise_id=None,
            exercise_name="Hammer Strength плечи",
            reps=10,
            weight=18.0,
            sets_count=1,
            difficulty=Difficulty.normal,
            volume=180.0,
            set_number=1,
            drop_index=0,
        )
    )
    await session.flush()

    last = await last_logged_sets(session, user.id, [hammer])
    assert [s["kg"] for s in last[hammer.id]] == [18.0]
    assert last[hammer.id][0]["reps"] == 10
