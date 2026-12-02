"""Group apply amends the open vote in place; stale yes votes (policy B)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.db.models import CrewKind
from app.services.agent.apply import apply_agent_draft


def _draft_row(**kwargs):
    base = {
        "id": 9,
        "status": "submitted",
        "crew_id": 1,
        "new_name": None,
        "draft_json": '{"templates":[{"key":"t1","name":"День ног","exercises":[{"name":"Жим"}]}],"schedule":{}}',
        "base_json": '{"templates":[{"key":"t1","name":"День ног","exercises":[]}],"schedule":{}}',
        "seed_json": '{"templates":[{"key":"t1","name":"День ног","exercises":[]}],"schedule":{}}',
        "updated_at": None,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_group_apply_amends_open_vote_marks_stale():
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    user = SimpleNamespace(id=1)
    draft = _draft_row()
    existing = SimpleNamespace(
        id=7,
        status="voting",
        crew_id=1,
        group_chat_id=-100,
        group_message_id=6941,
        draft_json='{"templates":[{"key":"t1","name":"День ног","exercises":[]}],"schedule":{}}',
        diff_json=None,
        blurb="old",
        author_user_id=2,
        voter_ids_json=None,
        updated_at=None,
    )
    bot = AsyncMock()
    member = SimpleNamespace(
        user=SimpleNamespace(id=1, display_name="Илья"),
    )
    chat = SimpleNamespace(chat_id=-100)
    agent_data = {
        "templates": [
            {
                "key": "t1",
                "name": "День ног",
                "exercises": [{"name": "Жим", "target_sets": 3}],
            }
        ],
        "schedule": {},
    }

    with (
        patch(
            "app.services.program_vote.is_program_vote_enabled",
            new=AsyncMock(return_value=True),
        ),
        patch("app.services.agent.apply.draft_dict", return_value=agent_data),
        patch(
            "app.services.agent.apply.base_dict",
            return_value={
                "templates": [{"key": "t1", "name": "День ног", "exercises": []}],
                "schedule": {},
            },
        ),
        patch(
            "app.services.agent.apply.seed_dict",
            return_value={
                "templates": [{"key": "t1", "name": "День ног", "exercises": []}],
                "schedule": {},
            },
        ),
        patch(
            "app.services.agent.apply.parse_draft",
            return_value={
                "templates": [{"key": "t1", "name": "День ног", "exercises": []}],
                "schedule": {},
            },
        ),
        patch(
            "app.services.agent.apply.rebase_draft",
            return_value=agent_data,
        ) as rebase,
        patch(
            "app.services.agent.apply.snapshot_live",
            new=AsyncMock(
                return_value={
                    "templates": [{"key": "t1", "name": "День ног", "exercises": []}],
                    "schedule": {},
                }
            ),
        ),
        patch(
            "app.services.agent.apply.compute_diff",
            return_value={
                "lines": ["added"],
                "exercises_added": [{"template": "День ног", "name": "Жим"}],
            },
        ),
        patch("app.services.agent.apply.diff_is_empty", return_value=False),
        patch(
            "app.services.agent.apply.get_crew",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    id=1, name='ООО "Лагман"', kind=CrewKind.group.value
                )
            ),
        ),
        patch(
            "app.services.agent.apply.crew_member_rows",
            new=AsyncMock(return_value=[member]),
        ),
        patch(
            "app.services.agent.apply.active_group_for_crew",
            new=AsyncMock(return_value=chat),
        ),
        patch(
            "app.services.agent.apply.open_proposal",
            new=AsyncMock(return_value=existing),
        ),
        patch(
            "app.services.agent.apply.cancel_open_proposals",
            new=AsyncMock(return_value=[]),
        ) as cancel,
        patch(
            "app.services.agent.apply.mark_votes_stale_on_amend",
            new=AsyncMock(return_value={"stale": 1, "cleared_no": 0}),
        ),
        patch(
            "app.services.agent.apply.load_proposal_votes",
            new=AsyncMock(return_value={1: "yes_stale"}),
        ),
        patch(
            "app.services.agent.apply.refresh_voting_message",
            new=AsyncMock(),
        ) as refresh,
        patch("app.services.agent.apply.fallback_blurb", return_value="new blurb"),
        patch("app.services.agent.apply.dump_draft", return_value='{"ok":1}'),
    ):
        result = await apply_agent_draft(session, draft, user, bot=bot)

    assert result["ok"] is True
    assert result["mode"] == "group_vote_amend"
    assert result["proposal_id"] == 7
    assert result["votes_stale"] == 1
    assert existing.blurb == "new blurb"
    assert existing.draft_json == '{"ok":1}'
    assert draft.status == "applied"
    cancel.assert_awaited()
    assert cancel.await_args.kwargs.get("except_ids") == {7}
    rebase.assert_called_once()
    refresh.assert_awaited()
    assert refresh.await_args.kwargs["votes"] == {1: "yes_stale"}
    assert refresh.await_args.kwargs["note"]
    bot.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_group_apply_sends_new_when_no_open_vote():
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    user = SimpleNamespace(id=1)
    draft = _draft_row()
    bot = AsyncMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=99))
    member = SimpleNamespace(user=SimpleNamespace(id=1, display_name="Илья"))
    chat = SimpleNamespace(chat_id=-100)
    captured: dict = {}

    def capture_add(row):
        captured["proposal"] = row

    session.add.side_effect = capture_add

    with (
        patch(
            "app.services.program_vote.is_program_vote_enabled",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "app.services.agent.apply.draft_dict",
            return_value={
                "templates": [
                    {"key": "t1", "name": "День ног", "exercises": [{"name": "Жим"}]}
                ],
                "schedule": {},
            },
        ),
        patch(
            "app.services.agent.apply.base_dict",
            return_value={"templates": [], "schedule": {}},
        ),
        patch(
            "app.services.agent.apply.compute_diff",
            return_value={"lines": ["x"]},
        ),
        patch("app.services.agent.apply.diff_is_empty", return_value=False),
        patch(
            "app.services.agent.apply.get_crew",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    id=1, name="Тусовка", kind=CrewKind.group.value
                )
            ),
        ),
        patch(
            "app.services.agent.apply.crew_member_rows",
            new=AsyncMock(return_value=[member]),
        ),
        patch(
            "app.services.agent.apply.active_group_for_crew",
            new=AsyncMock(return_value=chat),
        ),
        patch(
            "app.services.agent.apply.open_proposal",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.services.agent.apply.cancel_open_proposals",
            new=AsyncMock(return_value=[]),
        ),
        patch("app.services.agent.apply.fallback_blurb", return_value="blurb"),
        patch("app.services.agent.apply.dump_draft", return_value="{}"),
        patch("app.handlers.proposal.render_post", return_value="post"),
        patch("app.keyboards.proposal_vote_kb", return_value=None),
    ):
        result = await apply_agent_draft(session, draft, user, bot=bot)

    assert result["ok"] is True
    assert result["mode"] == "group_vote"
    assert captured["proposal"].status == "voting"
    assert captured["proposal"].group_message_id == 99
    bot.send_message.assert_awaited()


@pytest.mark.asyncio
async def test_group_apply_direct_when_vote_disabled():
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    user = SimpleNamespace(id=1, display_name="Илья", short_code="И")
    draft = _draft_row()
    bot = AsyncMock()
    chat = SimpleNamespace(chat_id=-100)
    agent_data = {
        "templates": [
            {"key": "t1", "name": "День ног", "exercises": [{"name": "Жим"}]}
        ],
        "schedule": {},
    }

    with (
        patch(
            "app.services.program_vote.is_program_vote_enabled",
            new=AsyncMock(return_value=False),
        ),
        patch("app.services.agent.apply.draft_dict", return_value=agent_data),
        patch(
            "app.services.agent.apply.base_dict",
            return_value={"templates": [], "schedule": {}},
        ),
        patch(
            "app.services.agent.apply.compute_diff",
            return_value={"lines": ["added Жим"]},
        ),
        patch("app.services.agent.apply.diff_is_empty", return_value=False),
        patch(
            "app.services.agent.apply.get_crew",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    id=1, name="Тусовка", kind=CrewKind.group.value
                )
            ),
        ),
        patch(
            "app.services.agent.apply.cancel_open_proposals",
            new=AsyncMock(return_value=[]),
        ) as cancel,
        patch(
            "app.services.agent.apply.apply_draft_dict",
            new=AsyncMock(),
        ) as apply_live,
        patch(
            "app.services.program_update_notify.active_group_for_crew",
            new=AsyncMock(return_value=chat),
        ),
    ):
        result = await apply_agent_draft(session, draft, user, bot=bot)

    assert result["ok"] is True
    assert result["mode"] == "group_direct"
    assert draft.status == "applied"
    cancel.assert_awaited()
    apply_live.assert_awaited()
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[0] == -100
    body = bot.send_message.await_args.args[1]
    assert "Автор: Илья" in body
    assert "Голосование выкл." in body
    assert result["notice_html"] == body
    assert result["notice_inplace"] is False
