"""Agent draft card formatting."""

from app.handlers.agent import format_agent_diff_html
from app.services.program_diff_format import format_vote_blurb


def test_hides_reorders_when_add_remove_present():
    diff = {
        "exercises_removed": [{"template": "День спины", "name": "Хаммер плечи"}],
        "exercises_added": [
            {
                "template": "День спины",
                "name": "Махи гантелями",
                "sets": "3×12-15, шаг 1 кг",
            }
        ],
        "exercises_reordered": [
            {"template": "День спины", "name": "Молоточки", "before": 5, "after": 4},
            {"template": "День спины", "name": "Трапеции", "before": 7, "after": 6},
        ],
        "lines": ["noise"],
    }
    html = format_agent_diff_html(diff)
    assert "День спины" in html
    assert "убрать" in html
    assert "добавить" in html
    assert "Хаммер" in html
    assert "Махи" in html
    assert "порядок" not in html.lower() or "Молоточки" not in html
    assert "Молоточки" not in html


def test_shows_reorders_when_only_change():
    diff = {
        "exercises_reordered": [
            {"template": "День спины", "name": "Молоточки", "before": 5, "after": 2},
        ],
    }
    html = format_agent_diff_html(diff)
    assert "порядок" in html.lower()
    assert "Молоточки" in html


def test_vote_blurb_groups_by_day():
    diff = {
        "exercises_removed": [
            {"template": "День ног", "name": "Обабочка"},
            {"template": "День ног", "name": "Икры"},
        ],
        "exercises_added": [
            {
                "template": "День ног",
                "name": "Приседания в Смите",
                "sets": "3×8-12, шаг 2.5 кг",
            }
        ],
    }
    text = format_vote_blurb('ООО "Лагман"', diff, html=False)
    assert "День ног" in text
    assert "Приседания в Смите" in text
    assert "убрать" in text
    assert "добавить" in text
    # no noisy «в День ног» on every line
    assert text.count("в «День ног»") == 0
