"""Excel workbook builder + history sets sheet."""

from __future__ import annotations

import io
from datetime import date, timedelta

import pytest
from openpyxl import load_workbook
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import (
    Base,
    Difficulty,
    SessionSet,
    SessionStatus,
    User,
    WorkoutSession,
)
from app.services.agent.tools import ALWAYS_ON_TOOLS, TOOLS_BY_NAME
from app.services.excel_export import (
    HISTORY_SET_HEADERS,
    UNKNOWN_MUSCLE,
    HistoryData,
    SessionRow,
    SetRow,
    build_history_workbook,
    build_workbook,
    history_sets_sheet,
    muscle_split,
    normalize_filename,
    progress_series,
    summary_top,
    weekly_attendance,
)


def test_export_excel_always_on():
    assert "export_excel" in ALWAYS_ON_TOOLS
    assert "export_excel" in TOOLS_BY_NAME


def test_normalize_filename():
    assert normalize_filename("foo").endswith(".xlsx")
    assert normalize_filename("bar.xlsx") == "bar.xlsx"


def test_build_workbook_multi_sheet_is_xlsx():
    data = build_workbook(
        [
            {
                "name": "A",
                "headers": ["x", "y"],
                "rows": [[1, 2], [3, 4]],
            },
            {
                "name": "Подходы",
                "headers": ["kg", "reps"],
                "rows": [[60.0, 8]],
            },
        ]
    )
    assert data[:2] == b"PK"  # zip/xlsx magic
    assert len(data) > 100


def test_build_workbook_empty_raises():
    with pytest.raises(ValueError):
        build_workbook([])


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        yield s
    await engine.dispose()


@pytest.mark.asyncio
async def test_history_sets_sheet_flat(session: AsyncSession):
    u = User(
        telegram_id=7,
        display_name="Test",
        short_code="Te",
        onboarding_done=True,
    )
    session.add(u)
    await session.flush()
    ws = WorkoutSession(
        user_id=u.id,
        session_date=date(2026, 10, 1),
        status=SessionStatus.finished,
    )
    session.add(ws)
    await session.flush()
    session.add(
        SessionSet(
            session_id=ws.id,
            exercise_name="Жим",
            reps=8,
            weight=60.0,
            sets_count=1,
            difficulty=Difficulty.normal,
            volume=480.0,
            set_number=1,
            rpe_1_10=7,
        )
    )
    await session.commit()

    sheet = await history_sets_sheet(session, u.id)
    assert sheet["name"] == "Подходы"
    assert sheet["headers"] == HISTORY_SET_HEADERS
    assert sheet["headers"][0] == "Дата"
    assert len(sheet["rows"]) == 1
    row = sheet["rows"][0]
    assert row[0] == "2026-10-01"
    assert row[3] == "Жим"
    assert row[5] == 60.0
    assert row[6] == 8
    assert row[8] == "Нормально"


def _ses(sid: int, day: date, sets: list[SetRow], **kw) -> SessionRow:
    return SessionRow(id=sid, day=day, template="A", sets=sets, **kw)


def _set(ex: str, kg: float, reps: int, muscle: str = "Грудь", n: int = 1) -> SetRow:
    return SetRow(
        exercise=ex,
        set_number=n,
        weight=kg,
        reps=reps,
        volume=kg * reps,
        difficulty="normal",
        muscle=muscle,
    )


def test_progress_best_e1rm_per_session():
    sessions = [
        _ses(1, date(2026, 9, 1), [_set("Жим", 60, 10, n=1), _set("Жим", 70, 3, n=2)]),
        _ses(2, date(2026, 9, 8), [_set("Жим", 65, 8)]),
        _ses(3, date(2026, 9, 8), [_set("Разовое", 10, 10)]),
    ]
    prog = progress_series(sessions)
    assert [p.name for p in prog] == ["Жим"]
    pts = prog[0].points
    assert pts[0].best_e1rm == 80.0  # 60*(1+10/30)=80 > 70*(1+3/30)=77
    assert pts[0].max_weight == 70
    assert pts[1].day == date(2026, 9, 8)
    assert not prog[0].bodyweight
    from app.services.excel_export import progress_singles

    singles = progress_singles(sessions)
    assert singles == [["Разовое", date(2026, 9, 8), 10.0, 13.3, 10]]


def test_progress_includes_all_exercises_not_just_top8():
    sessions = []
    for i in range(10):
        name = f"Упр{i}"
        for w in range(2):
            sessions.append(
                _ses(i * 10 + w, date(2026, 9, 1) + timedelta(days=w * 7 + i), [_set(name, 40 + i, 8)])
            )
    prog = progress_series(sessions)
    assert len(prog) == 10


def test_progress_bodyweight_flag():
    sessions = [
        _ses(1, date(2026, 9, 1), [_set("Подтягивания", 0, 8)]),
        _ses(2, date(2026, 9, 3), [_set("Подтягивания", 0, 10)]),
    ]
    prog = progress_series(sessions)
    assert prog[0].bodyweight
    assert summary_top(prog)[0][3] == 10


def test_weekly_attendance_fills_gaps():
    sessions = [
        _ses(1, date(2026, 9, 2), [_set("Жим", 50, 5)]),
        _ses(2, date(2026, 9, 3), [_set("Жим", 50, 5)]),
        _ses(3, date(2026, 9, 23), [_set("Жим", 50, 5)]),
    ]
    weeks = weekly_attendance(sessions)
    assert [w[0] for w in weeks] == [
        date(2026, 8, 31),
        date(2026, 9, 7),
        date(2026, 9, 14),
        date(2026, 9, 21),
    ]
    assert [w[1] for w in weeks] == [2, 0, 0, 1]
    assert weeks[1][3] == 0.0


def test_muscle_split_unknown_last_and_recent_window():
    sessions = [
        _ses(1, date(2026, 10, 10), [_set("Жим", 50, 5), _set("X", 10, 10, muscle=UNKNOWN_MUSCLE)]),
        _ses(2, date(2026, 6, 1), [_set("Жим", 50, 5), _set("Жим", 50, 5)]),
    ]
    split = muscle_split(sessions, today=date(2026, 10, 12))
    assert split[0]["muscle"] == "Грудь"
    assert split[0]["sets_all"] == 3
    assert split[0]["sets_recent"] == 1
    assert split[-1]["muscle"] == UNKNOWN_MUSCLE
    assert round(sum(r["share"] for r in split)) == 100


def _wb_user() -> User:
    return User(id=1, telegram_id=1, display_name="Тест", short_code="Te", onboarding_done=True)


def test_history_workbook_sheets_and_charts():
    sessions = [
        _ses(i, date(2026, 9, 1) + timedelta(days=3 * i), [_set("Жим", 50 + i, 8), _set("Присед", 80, 5, muscle="Квадрицепс")])
        for i in range(5)
    ]
    data = build_history_workbook(_wb_user(), HistoryData(sessions=sessions))
    wb = load_workbook(io.BytesIO(data))
    assert wb.sheetnames == ["Сводка", "Прогресс", "Посещаемость", "Мышцы", "Тренировки", "Подходы"]
    assert wb["Подходы"]["A1"].value == "Дата"
    assert wb["Подходы"].max_row == 11
    assert wb["Тренировки"].max_row == 6

    from app.services import excel_export as ee

    captured = {}
    orig = ee.Workbook

    class _Spy(orig):  # type: ignore[misc,valid-type]
        def save(self, f):
            captured.update({ws.title: len(ws._charts) for ws in self.worksheets})
            return super().save(f)

    ee.Workbook = _Spy
    try:
        build_history_workbook(
            _wb_user(),
            HistoryData(sessions=sessions, body_weight=[(date(2026, 9, 1), 80.0), (date(2026, 9, 9), 79.5)]),
        )
    finally:
        ee.Workbook = orig
    assert captured["Прогресс"] == 2
    assert captured["Посещаемость"] == 2
    assert captured["Мышцы"] == 2
    assert captured["Вес тела"] == 1


def test_charts_have_value_labels():
    from app.services import excel_export as ee

    sessions = [
        _ses(i, date(2026, 9, 1) + timedelta(days=7 * i), [_set("Жим", 50 + i, 8)])
        for i in range(3)
    ]
    charts = {}
    orig = ee.Workbook

    class _Spy(orig):  # type: ignore[misc,valid-type]
        def save(self, f):
            for ws in self.worksheets:
                charts[ws.title] = list(ws._charts)
            return super().save(f)

    ee.Workbook = _Spy
    try:
        build_history_workbook(
            _wb_user(),
            HistoryData(
                sessions=sessions,
                body_weight=[(date(2026, 9, 1), 80.0), (date(2026, 9, 15), 79.0)],
            ),
        )
    finally:
        ee.Workbook = orig

    prog = charts["Прогресс"][0]
    assert prog.series[-1].dLbls is not None
    assert prog.series[-1].dLbls.showVal is True
    att = charts["Посещаемость"][0]
    assert att.series[0].dLbls.showVal is True
    pie = charts["Мышцы"][0]
    assert pie.dataLabels.showPercent is True
    assert pie.dataLabels.showCatName is True
    bw = charts["Вес тела"][0]
    assert bw.series[0].dLbls.showVal is True


def test_history_workbook_empty_raises():
    with pytest.raises(ValueError):
        build_history_workbook(_wb_user(), HistoryData(sessions=[]))
