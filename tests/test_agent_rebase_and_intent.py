"""rebase_draft, compact_program, confirm intent, replace_exercise."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.agent.loop import _confirm_intent, _data_tool_intent, _edit_intent
from app.services.agent.tools import _replace_exercise
from app.services.program_proposal import compact_program, rebase_draft


def test_edit_intent_and_confirm():
    assert _edit_intent("замени присед на смит")
    assert _edit_intent("хочу вместо хаммера махи")
    assert not _edit_intent("как тебе программа?")
    hist = [
        {
            "role": "assistant",
            "content": "Можно заменить хаммер на махи — имеет смысл.",
        }
    ]
    assert _confirm_intent("давай", hist)
    assert _confirm_intent("го", hist)
    assert not _confirm_intent("давай", [{"role": "assistant", "content": "Привет!"}])
    assert not _confirm_intent("давай", [])


def test_data_tool_intent():
    assert _data_tool_intent("мой прогресс по груди")
    assert _data_tool_intent("история жима лёжа")
    assert _data_tool_intent("кто не голоснул?")
    assert not _data_tool_intent("как тебе программа?")
    assert not _data_tool_intent("замени махи на разведения")


def test_compact_program_shape():
    data = {
        "templates": [
            {
                "key": "id:1",
                "name": "День ног",
                "exercises": [
                    {
                        "key": "ex:1",
                        "name": "Жим",
                        "target_sets": 3,
                        "target_reps_min": 8,
                        "target_reps_max": 12,
                        "weight_step": 2.5,
                    }
                ],
            }
        ],
        "schedule": {"0": "id:1", "1": None},
    }
    compact = compact_program(data)
    assert compact["days"][0]["day_key"] == "id:1"
    assert compact["days"][0]["exercises"][0]["ex_key"] == "ex:1"
    assert "Жим" in compact["days"][0]["exercises"][0]["name"]
    assert compact["schedule"]["Пн"] == "День ног"
    assert compact["schedule"]["Вт"] is None


def test_rebase_keeps_concurrent_day_and_applies_agent_day():
    seed = {
        "templates": [
            {"key": "back", "name": "Спина", "exercises": [{"key": "a", "name": "Тяга"}]},
            {"key": "legs", "name": "Ноги", "exercises": [{"key": "b", "name": "Жим"}]},
        ],
        "schedule": {"0": "back", "1": "legs"},
    }
    # Agent only changed legs
    agent = {
        "templates": [
            {"key": "back", "name": "Спина", "exercises": [{"key": "a", "name": "Тяга"}]},
            {
                "key": "legs",
                "name": "Ноги",
                "exercises": [{"key": "c", "name": "Присед"}],
            },
        ],
        "schedule": {"0": "back", "1": "legs"},
    }
    # Concurrent amend already put махи on back
    current = {
        "templates": [
            {
                "key": "back",
                "name": "Спина",
                "exercises": [{"key": "m", "name": "Махи"}],
            },
            {"key": "legs", "name": "Ноги", "exercises": [{"key": "b", "name": "Жим"}]},
        ],
        "schedule": {"0": "back", "1": "legs"},
    }
    merged = rebase_draft(seed, agent, current)
    by_key = {t["key"]: t for t in merged["templates"]}
    assert by_key["back"]["exercises"][0]["name"] == "Махи"
    assert by_key["legs"]["exercises"][0]["name"] == "Присед"


@pytest.mark.asyncio
async def test_replace_exercise_keeps_position():
    draft_data = {
        "templates": [
            {
                "key": "d1",
                "name": "День",
                "exercises": [
                    {
                        "key": "e1",
                        "name": "Старое",
                        "position": 0,
                        "target_sets": 3,
                        "target_reps_min": 8,
                        "target_reps_max": 10,
                        "weight_step": 2.5,
                    },
                    {
                        "key": "e2",
                        "name": "Сосед",
                        "position": 1,
                        "target_sets": 3,
                        "target_reps_min": 8,
                        "target_reps_max": 10,
                        "weight_step": 2.5,
                    },
                ],
            }
        ],
        "schedule": {},
    }
    draft = SimpleNamespace(
        status="open",
        crew_id=1,
        draft_json="{}",
        updated_at=None,
    )
    ctx = SimpleNamespace(
        draft=draft,
        user=SimpleNamespace(id=1, active_crew_id=1),
        session=AsyncMock(),
        log=MagicMock(),
        actions_log=[],
    )
    saved: dict = {}

    def save(row, data):
        saved["data"] = data

    with (
        patch("app.services.agent.tools.draft_dict", return_value=draft_data),
        patch("app.services.agent.tools.save_draft_dict", side_effect=save),
        patch(
            "app.services.agent.tools.find_archive_for_name",
            new=AsyncMock(return_value=None),
        ),
    ):
        out = await _replace_exercise(
            ctx, {"ex_key": "e1", "name": "Новое", "sets": 4, "reps_min": 6, "reps_max": 8}
        )

    assert out["ok"] is True
    assert out["position"] == 0
    exs = saved["data"]["templates"][0]["exercises"]
    assert exs[0]["name"] == "Новое"
    assert exs[0]["position"] == 0
    assert exs[1]["name"] == "Сосед"
