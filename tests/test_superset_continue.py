"""Superset after a set: same exercise again, or leave the pair for this workout."""

from __future__ import annotations

import time
from datetime import date
from types import SimpleNamespace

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
from app.handlers.workout import _resolve_grip_switch, leave_superset, next_set, rest_controls
from app.keyboards import after_set_kb
from app.services.live_timers import remaining_seconds, rest_clock_anchor
from app.services.progression import format_session_exercise
from app.services.workout_ui import remember_superset_exit, superset_is_off
from app import ui_copy as ui


def _callbacks(markup) -> list[str]:
    return [btn.callback_data for row in markup.inline_keyboard for btn in row]


def _label(markup, callback_data: str) -> str:
    for row in markup.inline_keyboard:
        for btn in row:
            if btn.callback_data == callback_data:
                return btn.text
    raise AssertionError(callback_data)


def test_superset_keyboard_offers_partner_same_set_and_exit():
    kb = after_set_kb(
        3,
        1,
        grip_switch_label="→ Тяга блока",
        grip_switch_cb="wo:grip:9",
        rest_label="1:05",
        show_time_fix=True,
    )
    data = _callbacks(kb)
    assert data.index("wo:rest:-") < data.index("wo:grip:9")
    assert data.index("wo:grip:9") < data.index("wo:more") < data.index("wo:ss:off")
    assert "wo:rest:ready" in data
    assert "wo:rest:skip" in data
    assert "wo:drop" in data and "wo:exdone" in data and "wo:undo" in data
    assert "wo:thold:fix" in data
    assert _label(kb, "wo:grip:9") == "→ Тяга блока"
    assert "Ещё подход этого" in _label(kb, "wo:more")
    assert "(1/3)" in _label(kb, "wo:more")
    assert _label(kb, "wo:ss:off") == ui.BTN_SS_LEAVE


def test_plain_after_set_stays_unchanged():
    kb = after_set_kb(4, 4)
    data = _callbacks(kb)
    assert "wo:more" in data
    assert "wo:ss:off" not in data
    assert "wo:grip:" not in "".join(data)
    assert _label(kb, "wo:more") == ui.BTN_MORE_SET


def test_exit_flag_is_session_only_and_normalized():
    off = remember_superset_exit(None, "  Chest   SS ")
    assert off == ["chest ss"]
    assert remember_superset_exit(off, "CHEST SS") == ["chest ss"]
    both = remember_superset_exit(off, "forearm_grip")
    assert both == ["chest ss", "forearm_grip"]
    assert superset_is_off({"superset_off": both}, "Forearm_Grip")
    assert not superset_is_off({"superset_off": both}, "shoulders")
    assert not superset_is_off({}, "chest ss")


def test_rest_clock_anchor_keeps_remaining():
    started = time.time() - 25
    box = {"kind": "rest", "started": started, "total": 90}
    anchor = rest_clock_anchor(box)
    assert anchor is not None
    got_started, total = anchor
    assert got_started == started
    assert total == 90
    assert remaining_seconds(got_started, total) == remaining_seconds(started, 90)
    assert 60 <= remaining_seconds(got_started, total) <= 65
    assert rest_clock_anchor({"kind": "hold", "started": started, "total": 90}) is None
    assert rest_clock_anchor({"kind": "rest", "started": started, "total": 10}) is None
    assert rest_clock_anchor(None) is None


class _State:
    def __init__(self, data: dict):
        self.data = dict(data)

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)


class _Sess:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        yield s
    await engine.dispose()


async def _pair(session: AsyncSession):
    user = User(telegram_id=3, display_name="A", short_code="A", onboarding_done=True)
    session.add(user)
    await session.flush()
    tpl = WorkoutTemplate(name="Грудь", hashtag="chest")
    session.add(tpl)
    await session.flush()
    press = TemplateExercise(
        template_id=tpl.id,
        name="Жим",
        position=0,
        superset_pair_key="chest ss",
        target_sets=3,
    )
    fly = TemplateExercise(
        template_id=tpl.id,
        name="Разводка",
        position=1,
        superset_pair_key="chest ss",
        target_sets=3,
    )
    curl = TemplateExercise(
        template_id=tpl.id,
        name="Сгибания",
        position=2,
        superset_pair_key="arms",
        target_sets=3,
    )
    hammer = TemplateExercise(
        template_id=tpl.id,
        name="Молот",
        position=3,
        superset_pair_key="arms",
        target_sets=3,
    )
    session.add_all([press, fly, curl, hammer])
    ws = WorkoutSession(
        user_id=user.id,
        template_id=tpl.id,
        session_date=date(2026, 12, 2),
        status=SessionStatus.active,
    )
    session.add(ws)
    await session.flush()
    row = SessionSet(
        session_id=ws.id,
        exercise_id=press.id,
        exercise_name="Жим",
        reps=8,
        weight=40,
        sets_count=1,
        difficulty=Difficulty.normal,
        volume=320,
        set_number=1,
        drop_index=0,
    )
    session.add(row)
    await session.commit()
    return press, fly, curl, row


async def test_left_pair_hides_partner_and_keeps_sets(session: AsyncSession):
    press, fly, curl, row = await _pair(session)
    summary = format_session_exercise([row])
    label, cb = await _resolve_grip_switch(session, {"exercise_id": press.id})
    assert cb == f"wo:grip:{fly.id}"
    assert label.startswith("→ ")

    off = remember_superset_exit(None, press.superset_pair_key)
    hidden, hidden_cb = await _resolve_grip_switch(
        session, {"exercise_id": press.id, "superset_off": off}
    )
    assert (hidden, hidden_cb) == (None, None)
    other_label, other_cb = await _resolve_grip_switch(
        session, {"exercise_id": curl.id, "superset_off": off}
    )
    assert other_cb is not None
    assert other_label.startswith("→ ")

    await session.refresh(press)
    await session.refresh(row)
    assert press.superset_pair_key == "chest ss"
    assert row.reps == 8 and row.weight == 40
    assert format_session_exercise([row]) == summary == "40×8"


async def test_rest_ready_opens_partner_until_the_pair_is_left(monkeypatch):
    events: list[object] = []

    async def flush(_callback, _state, partner_id):
        events.append(("partner", partner_id))

    async def resolve_grip(_session, data):
        if superset_is_off(data, "chest ss"):
            return None, None
        return "→ Разводка", "wo:grip:9"

    async def same_exercise(*_args, **_kwargs):
        events.append("same")

    monkeypatch.setattr("app.handlers.workout._flush_logged_and_open_partner", flush)
    monkeypatch.setattr("app.handlers.workout._resolve_grip_switch", resolve_grip)
    monkeypatch.setattr("app.handlers.workout.next_set", same_exercise)
    monkeypatch.setattr("app.handlers.workout.SessionLocal", lambda: _Sess())

    class _Cb:
        data = "wo:rest:ready"
        message = SimpleNamespace()
        from_user = SimpleNamespace(id=1, full_name="A")

        async def answer(self, *_args, **_kwargs):
            return None

    paired = _State({"exercise_id": 1, "logged": [{"set_number": 1, "reps": 8}]})
    await rest_controls(_Cb(), paired)
    assert events == [("partner", 9)]

    events.clear()
    left = _State({"exercise_id": 1, "superset_off": ["chest ss"]})
    await rest_controls(_Cb(), left)
    assert events == ["same"]


async def test_more_set_does_not_open_partner(monkeypatch):
    events: list[str] = []

    async def flush(*_args, **_kwargs):
        events.append("partner")

    async def resolve_grip(*_args, **_kwargs):
        events.append("grip")
        return "→ Разводка", "wo:grip:9"

    async def resolve_exercise(*_args, **_kwargs):
        events.append("exercise")
        return SimpleNamespace(name="Жим", id=1)

    async def get_user(*_args, **_kwargs):
        raise RuntimeError("same-exercise")

    monkeypatch.setattr("app.handlers.workout._flush_logged_and_open_partner", flush)
    monkeypatch.setattr("app.handlers.workout._resolve_grip_switch", resolve_grip)
    monkeypatch.setattr("app.handlers.workout.resolve_exercise", resolve_exercise)
    monkeypatch.setattr("app.handlers.workout.get_or_create_user", get_user)
    monkeypatch.setattr("app.handlers.workout.SessionLocal", lambda: _Sess())

    state = _State(
        {
            "logged": [
                {"set_number": 1, "drop_index": 0, "weight": 40, "reps": 8},
            ],
            "current_set": 1,
            "exercise_id": 1,
            "superset_off": [],
        }
    )
    callback = SimpleNamespace(
        message=SimpleNamespace(),
        from_user=SimpleNamespace(id=1, full_name="A"),
    )
    with pytest.raises(RuntimeError, match="same-exercise"):
        await next_set(callback, state)
    assert events == ["exercise"]
    assert state.data["logged"][0]["reps"] == 8


async def test_leave_superset_keeps_log_and_rest_anchor(monkeypatch):
    started = time.time() - 20
    shown: dict = {}

    async def show(_target, _state, **kwargs):
        shown.update(kwargs)

    async def resolve_exercise(*_args, **_kwargs):
        return SimpleNamespace(name="Жим", id=1, superset_pair_key="chest ss")

    def live_box(_chat_id, _user_id):
        return {"kind": "rest", "started": started, "total": 90}

    monkeypatch.setattr("app.handlers.workout._show_after_set", show)
    monkeypatch.setattr("app.handlers.workout.resolve_exercise", resolve_exercise)
    monkeypatch.setattr("app.handlers.workout.SessionLocal", lambda: _Sess())
    monkeypatch.setattr("app.services.live_timers.live_box", live_box)

    logged = [{"set_number": 1, "drop_index": 0, "weight": 40, "reps": 8}]
    state = _State({"logged": logged, "exercise_id": 1, "session_id": 4})
    answers: list[str] = []

    class _Cb:
        message = SimpleNamespace(chat=SimpleNamespace(id=5))
        from_user = SimpleNamespace(id=7)

        async def answer(self, text="", **_kwargs):
            answers.append(text)

    await leave_superset(_Cb(), state)
    assert state.data["superset_off"] == ["chest ss"]
    assert state.data["logged"] == logged
    assert shown["with_rest"] is True
    assert shown["rest_started_at"] == started
    assert shown["rest_total_override"] == 90
    assert shown["edit"] is True
    assert "обычный режим" in answers[-1]
    assert "подход" in answers[-1]
