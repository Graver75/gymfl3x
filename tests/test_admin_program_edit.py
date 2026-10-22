"""Admin-chat program edit ops → draft."""

from __future__ import annotations

from app.services.agent.admin_program_edit import apply_ops, program_sig
from app.services.program_proposal import compute_diff, empty_schedule


def _snap() -> dict:
    exs = [
        {"key": f"id:{i}", "live_id": i, "name": n, "position": i - 1,
         "target_sets": 3, "target_reps_min": 8, "target_reps_max": 12,
         "weight_step": 2.5}
        for i, n in enumerate(
            ["Хаммер пуловер", "Верхняя тяга палка", "Трапеции", "Махи гантелями", "Скручивания"],
            start=1,
        )
    ]
    sched = empty_schedule()
    sched["0"] = "id:10"
    return {
        "templates": [{"key": "id:10", "live_id": 10, "name": "Спина", "hashtag": "spina", "exercises": exs}],
        "schedule": sched,
    }


def test_move_by_name_and_position():
    live = _snap()
    draft, errors = apply_ops(
        live, [{"op": "move_exercise", "ex_key": "махи", "position": 3}]
    )
    assert errors == []
    names = [e["name"] for e in draft["templates"][0]["exercises"]]
    assert names[2] == "Махи гантелями"
    assert [e["position"] for e in draft["templates"][0]["exercises"]] == [0, 1, 2, 3, 4]
    diff = compute_diff(live, draft)
    assert diff["exercises_reordered"]
    assert live["templates"][0]["exercises"][3]["name"] == "Махи гантелями"


def test_reorder_partial_keeps_rest():
    live = _snap()
    draft, errors = apply_ops(
        live, [{"op": "reorder", "day_key": "id:10", "order": ["id:5", "id:1"]}]
    )
    assert errors == []
    names = [e["name"] for e in draft["templates"][0]["exercises"]]
    assert names[:2] == ["Скручивания", "Хаммер пуловер"]
    assert len(names) == 5


def test_errors_and_sig():
    live = _snap()
    _, errors = apply_ops(live, [{"op": "remove_exercise", "ex_key": "жим"}])
    assert errors and "не найдено" in errors[0]
    assert program_sig(live) == program_sig(_snap())
