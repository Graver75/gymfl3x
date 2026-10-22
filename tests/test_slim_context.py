"""Lean agent context: no year of sessions, calendar kept."""

import json

from app.services.agent.slim_context import slim_athlete, slim_group_payload


def _session(i: int, tpl_id: int) -> dict:
    return {
        "id": i,
        "date": f"2026-09-{i:02d}",
        "tpl": "Грудь" if tpl_id == 1 else "Ноги",
        "tpl_id": tpl_id,
        "sets_n": 9,
        "by_ex": [{"ex": "Жим", "parts": [{"kg": 80, "reps": 8}] * 3}],
    }


def _full() -> dict:
    return {
        "kind": "chat",
        "today": {"date": "2026-10-09", "tpl": "Грудь", "tpl_id": 1},
        "schedule": [{"wd": 4, "date": "2026-10-09", "tpl": "Грудь", "tpl_id": 1, "today": True}],
        "user": {"name": "Илья"},
        "adherence": {"last_7d": {"missed_on_schedule": 0}},
        "sessions": [_session(i, 1 if i % 2 else 2) for i in range(1, 29)],
        "exercise_state": [
            {"ex": f"Ex{i}", "ww": 50, "sw": 52.5, "last_reps": 8, "note": "x" * 100}
            for i in range(40)
        ],
        "standards": [{"ex": "Жим", "lvl": "x"}] * 10,
        "week_plans": [{"ex": "Жим", "sets": [1, 2, 3]}] * 20,
    }


def test_slim_athlete_drops_heavy_fields():
    full = _full()
    slim = slim_athlete(full)
    assert "sessions" not in slim
    assert "standards" not in slim
    assert "week_plans" not in slim
    assert slim["today"]["tpl"] == "Грудь"
    assert len(slim["exercise_state"]) == 25
    assert "note" not in slim["exercise_state"][0]
    assert slim["last_same_day"]["tpl"] == "Грудь"
    assert len(slim["last_sessions"]) == 3
    assert len(json.dumps(slim, ensure_ascii=False)) < len(json.dumps(full, ensure_ascii=False)) / 3


def test_slim_group_keeps_mentioned_sessions():
    full = _full()
    payload = {
        "kind": "chat_group",
        "athletes": [
            {**full, "name": "Илья", "speaker": True},
            {**full, "name": "Лагман", "speaker": False},
            {**full, "name": "Вася", "speaker": False},
        ],
    }
    out = slim_group_payload(payload, question="сравни меня с Лагманом")
    by_name = {a["name"]: a for a in out["athletes"]}
    assert "schedule" in by_name["Илья"]
    assert "sessions" not in by_name["Илья"]
    assert len(by_name["Лагман"]["sessions"]) == 4
    assert "sessions" not in by_name["Вася"]
