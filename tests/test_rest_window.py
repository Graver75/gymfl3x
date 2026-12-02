"""Rest is previous set finished → next set started, not the RPE tap."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.db.models import Difficulty, SessionSet
from app.services.history import _format_set_line
from app.services.rest import (
    countdown_remaining,
    note_set_finished,
    open_set_window,
    rest_between,
    rest_fields_for_part,
)
from app.services.workout_ui import rest_line


def _aware(minutes: int = 0) -> datetime:
    return datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc) + timedelta(minutes=minutes)


def test_rest_between_uses_finish_and_start_not_rating():
    finished = _aware(0)
    # Rating screen sits inside the gap and is not a separate clock.
    started = _aware(2)
    assert rest_between(finished, started) == 120
    # Naive UTC and aware UTC are the same instant.
    naive = finished.replace(tzinfo=None)
    assert rest_between(naive, started) == 120
    assert rest_between(None, started) is None
    assert rest_between(started, finished) is None


def test_countdown_subtracts_logging_and_rating():
    finished = _aware(0)
    # 40 s of weight taps + RPE already happened before the rest screen.
    now = finished + timedelta(seconds=40)
    assert countdown_remaining(finished, 90, now) == 50
    assert countdown_remaining(finished, 90, finished + timedelta(seconds=90)) == 0
    assert countdown_remaining(finished, 90, finished + timedelta(seconds=130)) == 0
    # A fresh 90 s must not start at the rating tap.
    assert countdown_remaining(finished, 90, now) != 90


def test_open_set_window_freezes_rest_and_ignores_partner_gap():
    prev = _aware(0).isoformat()
    now = _aware(0) + timedelta(seconds=75)
    logged = [{"set_number": 1, "reps": 8, "weight": 40}]
    window = open_set_window(
        {"set_finished_at": prev, "logged": logged},
        now,
        count_rest=True,
        anchor_finish=True,
    )
    assert window["rest_before_sec"] == 75
    assert window["set_finished_at"] == window["set_started_at"]
    assert window["logged"][0]["next_set_started_at"] == window["set_started_at"]
    # Weight nudges must not move the frozen rest.
    assert rest_line({"last_action_at": now.isoformat(), "rest_before_sec": 75}) == (
        "\n⏱ Отдых: 1:15"
    )
    assert rest_line({"last_action_at": now.isoformat()}) == ""

    partner = open_set_window(
        {"set_finished_at": prev, "logged": logged},
        now,
        count_rest=False,
        anchor_finish=False,
    )
    assert partner["rest_before_sec"] is None
    assert partner["set_finished_at"] is None
    assert "next_set_started_at" not in partner["logged"][0]


def test_timed_stop_is_the_finish_not_the_hold_screen():
    screen = _aware(0).isoformat()
    data = open_set_window(
        {},
        _aware(0),
        count_rest=True,
        anchor_finish=False,
    )
    data["set_started_at"] = screen
    assert data["set_finished_at"] is None
    # Reps confirm must not borrow the hold-screen open.
    assert note_set_finished(data, _aware(0) + timedelta(seconds=5))["set_finished_at"].endswith(
        "+00:00"
    )
    stopped = note_set_finished(
        data, _aware(0) + timedelta(seconds=45), force=True
    )
    assert "45" in stopped["set_finished_at"] or stopped["set_finished_at"] != screen


def test_history_shows_stored_rest_and_old_rows_stay_blank():
    fresh = SessionSet(
        session_id=1,
        exercise_name="Жим",
        reps=8,
        weight=40,
        sets_count=1,
        difficulty=Difficulty.normal,
        volume=320,
        set_number=2,
        drop_index=0,
        rest_sec=75,
    )
    old = SessionSet(
        session_id=1,
        exercise_name="Жим",
        reps=8,
        weight=40,
        sets_count=1,
        difficulty=Difficulty.normal,
        volume=320,
        set_number=1,
        drop_index=0,
    )
    assert "отдых 1:15" in _format_set_line(fresh)
    assert "отдых" not in _format_set_line(old)
    part = rest_fields_for_part({"set_finished_at": "2026-12-02T12:00:00+00:00", "rest_before_sec": 75})
    assert part["rest_sec"] == 75
    assert part["set_finished_at"].startswith("2026-12-02")
