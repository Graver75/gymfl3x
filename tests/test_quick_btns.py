"""GF_BTNS quick-reply parser tests."""

from app.services.agent.quick_btns import heuristic_buttons, parse_gf_btns, quick_replies_kb


def test_parse_gf_btns_strips_line():
    text = (
        "Можно убрать махи.\n"
        'GF_BTNS: [{"t":"Давай так","q":"давай так"},{"t":"Без махов","q":"а без махов?"}]'
    )
    clean, btns = parse_gf_btns(text)
    assert "GF_BTNS" not in clean
    assert "Можно убрать махи." in clean
    assert len(btns) == 2
    assert btns[0]["t"] == "Давай так"
    assert btns[1]["q"] == "а без махов?"


def test_parse_gf_btns_none():
    clean, btns = parse_gf_btns("Просто ответ без кнопок.")
    assert clean == "Просто ответ без кнопок."
    assert btns == []


def test_heuristic_suggest():
    btns = heuristic_buttons(
        reply_text="Предлагаю заменить махи на разведения.",
        question="убери махи",
        has_submitted_draft=False,
    )
    assert any(b["q"] == "давай так" for b in btns)


def test_heuristic_skip_after_draft():
    assert (
        heuristic_buttons(
            reply_text="Предлагаю замену.",
            question="замени",
            has_submitted_draft=True,
        )
        == []
    )


def test_quick_replies_kb_callback_shape():
    class _Row:
        def __init__(self, i: int, label: str):
            self.id = i
            self.label = label

    kb = quick_replies_kb([_Row(12, "Давай так"), _Row(13, "Прогресс")])
    assert kb is not None
    assert kb.inline_keyboard[0][0].callback_data == "ag:qb:12"
    assert kb.inline_keyboard[1][0].text == "Прогресс"
