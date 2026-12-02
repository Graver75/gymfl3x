"""Rotation schedule: pointer, migration, drafts, weekday programs stay put."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import (
    Base,
    Crew,
    CrewKind,
    CrewMember,
    ScheduleDay,
    SessionStatus,
    User,
    WorkoutSession,
    WorkoutTemplate,
)
from app.db.session import _migrate_schedule_mode
from app.services.program_proposal import (
    apply_draft_dict,
    compact_program,
    compute_diff,
    empty_schedule,
    parse_draft,
    snapshot_live,
)
from app.services.rotation import (
    MODE_ROTATION,
    MODE_WEEKDAYS,
    column_from_json,
    diff_schedule_lines,
    ensure_rotation_positions,
    json_from_column,
    next_rotation_index,
    next_rotation_template,
    normalize_mode,
    reminder_allows,
    reorder_templates,
    seed_rotation_order,
    set_schedule_mode,
    today_view,
)


def test_next_index_wraps_and_unknown_starts_at_first():
    ids = [10, 20, 30]
    assert next_rotation_index(ids, None) == 0
    assert next_rotation_index(ids, 99) == 0
    assert next_rotation_index(ids, 10) == 1
    assert next_rotation_index(ids, 30) == 0
    assert next_rotation_index([], 1) == 0


def test_seed_order_follows_weekdays_then_leftovers():
    assert seed_rotation_order([(2, 8), (0, 3), (0, 3), (4, 8)], [3, 8, 9]) == [3, 8, 9]


def test_reminder_column_roundtrip():
    assert normalize_mode("Rotation") == MODE_ROTATION
    assert normalize_mode(None) == MODE_WEEKDAYS
    assert column_from_json(None) is None
    assert column_from_json([]) == ""
    assert column_from_json([2, 0, 2]) == "0,2"
    assert json_from_column(None) is None
    assert json_from_column("") == []
    assert json_from_column("4,1") == [1, 4]
    assert reminder_allows(None, 3) is True
    assert reminder_allows("", 3) is False
    assert reminder_allows("0,2", 2) is True
    assert reminder_allows("0,2", 1) is False


def test_reorder_requires_full_permutation():
    draft = {"templates": [{"key": "a"}, {"key": "b"}, {"key": "c"}]}
    assert reorder_templates(draft, [2, 0, 1]) is None
    assert [t["key"] for t in draft["templates"]] == ["c", "a", "b"]
    assert reorder_templates(draft, [0, 1]) is not None


def test_diff_ignores_weekday_programs_without_mode():
    live = {"templates": [{"name": "A"}], "schedule": empty_schedule()}
    draft = {"templates": [{"name": "A"}], "schedule": empty_schedule()}
    assert diff_schedule_lines(live, draft) == []
    draft["schedule_mode"] = "rotation"
    draft["templates"] = [{"name": "B"}, {"name": "A"}]
    lines = diff_schedule_lines(live, draft)
    assert any("ротация" in line for line in lines)
    assert any("Порядок ротации" in line for line in lines)


def test_parse_draft_keeps_rotation_and_old_drafts():
    old = parse_draft('{"templates": [], "schedule": {"0": null}}')
    assert "schedule_mode" not in old
    parsed = parse_draft(
        '{"templates": [{"key": "a", "name": "A"}], "schedule": {}, '
        '"schedule_mode": "rotation", "reminder_weekdays": [0, 2]}'
    )
    assert parsed["schedule_mode"] == "rotation"
    assert parsed["reminder_weekdays"] == [0, 2]
    compact = compact_program(parsed)
    assert compact["schedule_mode"] == "rotation"
    assert compact["rotation"] == ["A"]
    assert compact["pointer"] == "per_user"
    assert compact["reminder_weekdays"] == ["Пн", "Ср"]


@pytest.mark.asyncio
async def test_migration_is_idempotent():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(
            text("CREATE TABLE crews (id INTEGER PRIMARY KEY, name VARCHAR(128))")
        )
        await conn.execute(
            text("CREATE TABLE templates (id INTEGER PRIMARY KEY, name VARCHAR(128))")
        )
        await conn.execute(text("INSERT INTO crews (name) VALUES ('old')"))
        await _migrate_schedule_mode(conn)
        await _migrate_schedule_mode(conn)
        crew_cols = {
            row[1] for row in await conn.execute(text("PRAGMA table_info(crews)"))
        }
        tpl_cols = {
            row[1] for row in await conn.execute(text("PRAGMA table_info(templates)"))
        }
        assert "schedule_mode" in crew_cols
        assert "reminder_weekdays" in crew_cols
        assert "rotation_position" in tpl_cols
        mode = (
            await conn.execute(text("SELECT schedule_mode FROM crews"))
        ).scalar_one()
        assert mode == "weekdays"
    await engine.dispose()


def _factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    return engine, factory


async def _crew_with_days(session: AsyncSession, names: list[str]):
    user_a = User(
        telegram_id=1, display_name="Анна", short_code="А", onboarding_done=True
    )
    user_b = User(
        telegram_id=2, display_name="Борис", short_code="Б", onboarding_done=True
    )
    session.add_all([user_a, user_b])
    await session.flush()
    crew = Crew(name="Тусовка", kind=CrewKind.group, schedule_mode=MODE_ROTATION)
    session.add(crew)
    await session.flush()
    session.add_all(
        [
            CrewMember(crew_id=crew.id, user_id=user_a.id),
            CrewMember(crew_id=crew.id, user_id=user_b.id),
        ]
    )
    templates = []
    for i, name in enumerate(names):
        tpl = WorkoutTemplate(
            name=name,
            hashtag=name.lower(),
            crew_id=crew.id,
            rotation_position=i,
        )
        session.add(tpl)
        templates.append(tpl)
    await session.flush()
    return crew, user_a, user_b, templates


@pytest.mark.asyncio
async def test_pointer_is_per_user_and_wraps():
    engine, factory = _factory()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        crew, anna, boris, (day_a, day_b, day_c) = await _crew_with_days(
            session, ["A", "B", "C"]
        )
        today = date(2026, 12, 2)
        anna_next = await next_rotation_template(
            session, user_id=anna.id, crew_id=crew.id
        )
        boris_next = await next_rotation_template(
            session, user_id=boris.id, crew_id=crew.id
        )
        assert anna_next.id == day_a.id
        assert boris_next.id == day_a.id

        session.add(
            WorkoutSession(
                user_id=anna.id,
                template_id=day_a.id,
                session_date=today,
                status=SessionStatus.finished,
                started_at=datetime(2026, 12, 2, 8, tzinfo=timezone.utc),
            )
        )
        # skipped does not advance Boris
        session.add(
            WorkoutSession(
                user_id=boris.id,
                template_id=day_a.id,
                session_date=today,
                status=SessionStatus.skipped,
                started_at=datetime(2026, 12, 2, 9, tzinfo=timezone.utc),
            )
        )
        await session.commit()

        assert (
            await next_rotation_template(session, user_id=anna.id, crew_id=crew.id)
        ).id == day_b.id
        assert (
            await next_rotation_template(session, user_id=boris.id, crew_id=crew.id)
        ).id == day_a.id

        session.add(
            WorkoutSession(
                user_id=anna.id,
                template_id=day_c.id,
                session_date=today,
                status=SessionStatus.active,
                started_at=datetime(2026, 12, 2, 18, tzinfo=timezone.utc),
            )
        )
        await session.commit()
        view = await today_view(
            session, user_id=anna.id, crew_id=crew.id, on_date=today
        )
        assert view.mode == MODE_ROTATION
        assert view.in_progress is True
        assert view.template.id == day_c.id
        # after this started day, the following one wraps to A
        assert next_rotation_index(
            [day_a.id, day_b.id, day_c.id], day_c.id
        ) == 0
    await engine.dispose()


@pytest.mark.asyncio
async def test_weekdays_mode_still_uses_weekday_map():
    engine, factory = _factory()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        user = User(
            telegram_id=3, display_name="Вера", short_code="В", onboarding_done=True
        )
        session.add(user)
        await session.flush()
        crew = Crew(name="Соло", kind=CrewKind.solo)
        session.add(crew)
        await session.flush()
        push = WorkoutTemplate(name="Жим", hashtag="жим", crew_id=crew.id)
        pull = WorkoutTemplate(name="Тяга", hashtag="тяга", crew_id=crew.id)
        session.add_all([push, pull])
        await session.flush()
        on = date(2026, 12, 2)  # Wednesday
        session.add(
            ScheduleDay(crew_id=crew.id, weekday=on.weekday(), template_id=pull.id)
        )
        await session.commit()
        view = await today_view(
            session, user_id=user.id, crew_id=crew.id, on_date=on
        )
        assert view.mode == MODE_WEEKDAYS
        assert view.template.id == pull.id
        assert view.days == []
        # rotation positions are ignored
        push.rotation_position = 0
        await session.commit()
        view = await today_view(
            session, user_id=user.id, crew_id=crew.id, on_date=on
        )
        assert view.template.id == pull.id
    await engine.dispose()


@pytest.mark.asyncio
async def test_switch_to_rotation_seeds_order_and_reminder_days():
    engine, factory = _factory()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        user = User(
            telegram_id=4, display_name="Глеб", short_code="Г", onboarding_done=True
        )
        session.add(user)
        await session.flush()
        crew = Crew(name="Круг", kind=CrewKind.solo)
        session.add(crew)
        await session.flush()
        a = WorkoutTemplate(name="A", hashtag="a", crew_id=crew.id)
        b = WorkoutTemplate(name="B", hashtag="b", crew_id=crew.id)
        session.add_all([a, b])
        await session.flush()
        session.add(ScheduleDay(crew_id=crew.id, weekday=0, template_id=b.id))
        session.add(ScheduleDay(crew_id=crew.id, weekday=2, template_id=a.id))
        await session.commit()
        await set_schedule_mode(session, crew, "rotation", actor_user_id=user.id)
        await session.commit()
        assert crew.schedule_mode == MODE_ROTATION
        assert crew.reminder_weekdays == "0,2"
        rows = list(
            (
                await session.execute(
                    select(WorkoutTemplate)
                    .where(WorkoutTemplate.crew_id == crew.id)
                    .order_by(WorkoutTemplate.rotation_position)
                )
            )
            .scalars()
            .all()
        )
        assert [t.name for t in rows] == ["B", "A"]
        # weekday row is still there for switching back
        still = (
            await session.execute(
                select(ScheduleDay).where(ScheduleDay.crew_id == crew.id)
            )
        ).scalars().all()
        assert len(still) == 2
        await set_schedule_mode(session, crew, "weekdays", actor_user_id=user.id)
        await session.commit()
        on = date(2026, 11, 30)  # Monday
        view = await today_view(
            session, user_id=user.id, crew_id=crew.id, on_date=on
        )
        assert view.mode == MODE_WEEKDAYS
        assert view.template.name == "B"
    await engine.dispose()


@pytest.mark.asyncio
async def test_apply_draft_sets_rotation_without_touching_weekdays_drafts():
    engine, factory = _factory()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        user = User(
            telegram_id=5, display_name="Дина", short_code="Д", onboarding_done=True
        )
        session.add(user)
        await session.flush()
        crew = Crew(name="Черновик", kind=CrewKind.solo, schedule_mode=MODE_ROTATION)
        session.add(crew)
        await session.flush()
        live = await snapshot_live(session, crew.id)
        assert live["schedule_mode"] == MODE_ROTATION
        # old-style draft without the key must not flip the mode back
        bare = {"templates": [], "schedule": empty_schedule()}
        await apply_draft_dict(
            session, crew.id, bare, user.id, detail="bare", upsert_custom_archive=False
        )
        await session.commit()
        await session.refresh(crew)
        assert crew.schedule_mode == MODE_ROTATION

        draft = {
            "templates": [
                {
                    "key": "b",
                    "name": "B",
                    "hashtag": "b",
                    "exercises": [],
                },
                {
                    "key": "a",
                    "name": "A",
                    "hashtag": "a",
                    "exercises": [],
                },
            ],
            "schedule": empty_schedule(),
            "schedule_mode": "rotation",
            "reminder_weekdays": [1, 3],
        }
        diff = compute_diff(live, draft)
        assert any("ротация" in line or "Порядок" in line or "B" in line for line in diff["lines"])
        await apply_draft_dict(
            session,
            crew.id,
            draft,
            user.id,
            detail="rot",
            upsert_custom_archive=False,
        )
        await session.commit()
        await session.refresh(crew)
        assert crew.schedule_mode == MODE_ROTATION
        assert crew.reminder_weekdays == "1,3"
        names = list(
            (
                await session.execute(
                    select(WorkoutTemplate.name)
                    .where(WorkoutTemplate.crew_id == crew.id)
                    .order_by(WorkoutTemplate.rotation_position)
                )
            )
            .scalars()
            .all()
        )
        assert names == ["B", "A"]
        snapped = await snapshot_live(session, crew.id)
        assert snapped["schedule_mode"] == "rotation"
        assert [t["name"] for t in snapped["templates"]] == ["B", "A"]
        assert snapped["reminder_weekdays"] == [1, 3]
    await engine.dispose()


@pytest.mark.asyncio
async def test_ensure_positions_is_idempotent():
    engine, factory = _factory()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        crew = Crew(name="X", kind=CrewKind.solo)
        session.add(crew)
        await session.flush()
        session.add(WorkoutTemplate(name="Z", hashtag="z", crew_id=crew.id))
        session.add(WorkoutTemplate(name="Y", hashtag="y", crew_id=crew.id))
        await session.flush()
        await ensure_rotation_positions(session, crew.id)
        await ensure_rotation_positions(session, crew.id)
        await session.commit()
        rows = list(
            (
                await session.execute(
                    select(WorkoutTemplate)
                    .where(WorkoutTemplate.crew_id == crew.id)
                    .order_by(WorkoutTemplate.rotation_position)
                )
            )
            .scalars()
            .all()
        )
        assert [t.rotation_position for t in rows] == [0, 1]
    await engine.dispose()
