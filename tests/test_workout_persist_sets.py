"""Mid-exercise SessionSet persist / resume helpers."""

from __future__ import annotations

from datetime import date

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
from app.handlers.workout import (
    _delete_logged_part,
    _logged_parts_from_sets,
    _next_set_from_parts,
    _set_exercise_difficulty,
    _upsert_logged_parts,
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


async def _seed(session: AsyncSession) -> tuple[User, WorkoutSession, TemplateExercise]:
    u = User(telegram_id=1, display_name="T", short_code="T", onboarding_done=True)
    session.add(u)
    await session.flush()
    tpl = WorkoutTemplate(name="Day", hashtag="d", crew_id=None)
    session.add(tpl)
    await session.flush()
    ex = TemplateExercise(
        template_id=tpl.id,
        name="Жим",
        position=0,
        target_sets=3,
        target_reps_min=6,
        target_reps_max=10,
        weight_step=2.5,
    )
    session.add(ex)
    await session.flush()
    ws = WorkoutSession(
        user_id=u.id,
        template_id=tpl.id,
        session_date=date(2026, 10, 12),
        status=SessionStatus.active,
    )
    session.add(ws)
    await session.commit()
    await session.refresh(ws)
    await session.refresh(ex)
    return u, ws, ex


def test_logged_parts_roundtrip_and_next_set():
    rows = [
        SessionSet(
            session_id=1,
            exercise_id=1,
            exercise_name="Жим",
            reps=8,
            weight=60,
            sets_count=1,
            difficulty=Difficulty.normal,
            volume=480,
            set_number=1,
            drop_index=0,
            rpe_1_10=7,
        ),
        SessionSet(
            session_id=1,
            exercise_id=1,
            exercise_name="Жим",
            reps=6,
            weight=50,
            sets_count=1,
            difficulty=Difficulty.normal,
            volume=300,
            set_number=1,
            drop_index=1,
        ),
        SessionSet(
            session_id=1,
            exercise_id=1,
            exercise_name="Жим",
            reps=8,
            weight=62.5,
            sets_count=1,
            difficulty=Difficulty.normal,
            volume=500,
            set_number=2,
            drop_index=0,
        ),
    ]
    parts = _logged_parts_from_sets(rows)
    assert [p["set_number"] for p in parts] == [1, 1, 2]
    assert parts[0]["rpe"] == 7
    assert parts[1]["drop_index"] == 1
    assert _next_set_from_parts(parts) == 3
    assert _next_set_from_parts([]) == 1


@pytest.mark.asyncio
async def test_upsert_then_resume_next_set(session: AsyncSession):
    _u, ws, ex = await _seed(session)
    logged = [
        {"set_number": 1, "drop_index": 0, "weight": 60.0, "reps": 8, "rpe": 7},
        {"set_number": 2, "drop_index": 0, "weight": 62.5, "reps": 8, "rpe": None},
    ]
    n = await _upsert_logged_parts(
        session,
        ws,
        exercise_id=ex.id,
        exercise_name=ex.name,
        logged=logged,
        difficulty=Difficulty.normal,
    )
    await session.commit()
    assert n == 2

    # Re-upsert same keys must not duplicate
    n2 = await _upsert_logged_parts(
        session,
        ws,
        exercise_id=ex.id,
        exercise_name=ex.name,
        logged=[
            {
                "set_number": 2,
                "drop_index": 0,
                "weight": 65.0,
                "reps": 7,
                "rpe": 8,
            }
        ],
        difficulty=Difficulty.normal,
    )
    await session.commit()
    assert n2 == 1

    from sqlalchemy import select

    rows = list(
        (
            await session.execute(
                select(SessionSet).where(SessionSet.session_id == ws.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 2
    by_sn = {int(r.set_number): r for r in rows}
    assert by_sn[2].weight == 65.0
    assert by_sn[2].reps == 7
    parts = _logged_parts_from_sets(rows)
    assert _next_set_from_parts(parts) == 3


@pytest.mark.asyncio
async def test_undo_deletes_persisted_and_difficulty_stamp(session: AsyncSession):
    _u, ws, ex = await _seed(session)
    await _upsert_logged_parts(
        session,
        ws,
        exercise_id=ex.id,
        exercise_name=ex.name,
        logged=[
            {"set_number": 1, "drop_index": 0, "weight": 60.0, "reps": 8, "rpe": None},
            {"set_number": 2, "drop_index": 0, "weight": 60.0, "reps": 8, "rpe": None},
        ],
    )
    await session.commit()
    ok = await _delete_logged_part(
        session,
        ws,
        exercise_id=ex.id,
        exercise_name=ex.name,
        set_number=2,
        drop_index=0,
    )
    await session.commit()
    assert ok
    from sqlalchemy import select

    rows = list(
        (
            await session.execute(
                select(SessionSet).where(SessionSet.session_id == ws.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].set_number == 1
    assert rows[0].difficulty == Difficulty.normal

    await _set_exercise_difficulty(
        session,
        ws,
        exercise_id=ex.id,
        exercise_name=ex.name,
        difficulty=Difficulty.hard,
    )
    await session.commit()
    await session.refresh(rows[0])
    assert rows[0].difficulty == Difficulty.hard
