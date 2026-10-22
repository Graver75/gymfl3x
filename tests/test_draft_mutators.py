"""Draft mutators via tool helpers (pure dict)."""

from app.services.agent.keys import find_exercise, template_index
from app.services.program_proposal import (
    add_exercise,
    add_template,
    compute_diff,
    diff_is_empty,
    empty_schedule,
    set_day,
    set_targets,
)


def test_build_and_diff():
    live = {"templates": [], "schedule": empty_schedule()}
    draft = {"templates": [], "schedule": empty_schedule()}
    add_template(draft, "Грудь")
    ti = 0
    add_exercise(draft, ti, "Жим лёжа", 4, 6, 8, 2.5)
    set_day(draft, 0, ti)
    set_day(draft, 2, ti)
    diff = compute_diff(live, draft)
    assert not diff_is_empty(diff)
    assert any("Жим" in str(x) for x in diff["lines"])
    day_key = draft["templates"][0]["key"]
    assert template_index(draft, day_key) == 0
    ex_key = draft["templates"][0]["exercises"][0]["key"]
    found = find_exercise(draft, ex_key)
    assert found is not None
    set_targets(draft, 0, 0, 5, 5, 5, 2.5)
    assert draft["templates"][0]["exercises"][0]["target_sets"] == 5
