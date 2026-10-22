"""Eval intents + P2/P3 helpers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.agent.loop import _confirm_intent, _edit_intent
from app.services.agent.payload_trim import trim_chat_group_payload
from app.services.agent.tools import READ_ONLY_TOOLS, TOOLS_BY_NAME


EVAL_CASES = [
    ("замени хаммер на махи", True, False),
    ("добавь разгибания в день ног", True, False),
    ("как тебе программа?", False, False),
    ("какой у меня прогресс в жиме?", False, False),
    ("давай", False, True),  # confirm needs history
    ("го", False, True),
    ("хочу вместо приседа смит", True, False),
]


@pytest.mark.parametrize("q,edit,confirm", EVAL_CASES)
def test_eval_intent_matrix(q, edit, confirm):
    assert _edit_intent(q) is edit
    hist = [
        {
            "role": "assistant",
            "content": "Предлагаю заменить хаммер на махи — имеет смысл.",
        }
    ]
    if confirm:
        assert _confirm_intent(q, hist) is True
    else:
        # non-confirm phrases should not flip via empty history
        if not edit:
            assert _confirm_intent(q, []) is False


def test_p3_tools_registered():
    for name in (
        "edit_draft",
        "withdraw_vote_change",
        "revert_last_change",
        "override_today",
        "replace_today_exercise",
        "get_progress_summary",
        "log_set",
        "replace_exercise",
        "get_vote_status",
    ):
        assert name in TOOLS_BY_NAME
        assert TOOLS_BY_NAME[name].handler is not None
    assert "get_progress_summary" in READ_ONLY_TOOLS
    assert "edit_draft" not in READ_ONLY_TOOLS


def test_trim_keeps_full_crew():
    payload = {
        "kind": "chat_group",
        "athletes": [
            {"name": "Илья", "speaker": True, "sessions": [1, 2, 3]},
            {"name": "Петрович", "speaker": False, "sessions": [1]},
            {"name": "Наиль", "speaker": False, "sessions": [1]},
            {"name": "Максим", "speaker": False, "sessions": [1]},
            {"name": "Руслан", "speaker": False, "sessions": [1]},
        ],
    }
    out = trim_chat_group_payload(payload, question="как у Наиля дела?", max_athletes=3)
    names = [a["name"] for a in out["athletes"]]
    assert names == ["Илья", "Петрович", "Наиль", "Максим", "Руслан"]
    assert out["_athletes_trimmed"] is False
    assert out["_athletes_total"] == 5


@pytest.mark.asyncio
async def test_edit_draft_batch_calls_ops():
    from app.services.agent.p3_tools import edit_draft

    ctx = SimpleNamespace(
        draft=SimpleNamespace(status="open"),
        log=MagicMock(),
        actions_log=[],
        session=AsyncMock(),
        user=SimpleNamespace(id=1),
    )
    with patch(
        "app.services.agent.tools._add_exercise",
        new=AsyncMock(return_value={"ok": True, "ex_key": "e1"}),
    ) as add, patch(
        "app.services.agent.tools._replace_exercise",
        new=AsyncMock(return_value={"ok": True, "ex_key": "e2"}),
    ) as repl:
        out = await edit_draft(
            ctx,
            {
                "ops": [
                    {"op": "add_exercise", "day_key": "d", "name": "Жим"},
                    {"op": "replace_exercise", "ex_key": "x", "name": "Махи"},
                ]
            },
        )
    assert out["ok"] is True
    assert out["applied"] == 2
    add.assert_awaited()
    repl.assert_awaited()
