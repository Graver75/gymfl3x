"""Draft key helpers."""

from app.services.agent.keys import exercise_index, find_exercise, template_index
from app.services.program_proposal import add_exercise, add_template, empty_schedule


def _draft():
    d = {"templates": [], "schedule": empty_schedule()}
    add_template(d, "Грудь")
    add_template(d, "Спина")
    add_exercise(d, 0, "Жим", 3, 8, 12, 2.5)
    add_exercise(d, 0, "Разводка", 3, 10, 15, 2.5)
    return d


def test_template_index():
    d = _draft()
    k0 = d["templates"][0]["key"]
    assert template_index(d, k0) == 0
    assert template_index(d, "missing") is None


def test_exercise_index_and_find():
    d = _draft()
    day = d["templates"][0]["key"]
    ex = d["templates"][0]["exercises"][1]["key"]
    assert exercise_index(d, day, ex) == (0, 1)
    found = find_exercise(d, ex)
    assert found is not None
    assert found[2]["name"] == "Разводка"


def test_resolve_by_human_name():
    d = _draft()
    assert template_index(d, "Грудь") == 0
    assert template_index(d, "«Спина»") == 1
    found = find_exercise(d, "Жим")
    assert found is not None and found[0] == 0
    assert exercise_index(d, "Грудь", "Разводка") == (0, 1)
