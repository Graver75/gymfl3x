"""In group chat, open_draft must bind to the chat crew, not a new solo."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.agent.context import AgentContext
from app.services.agent.tools import _open_draft


@pytest.mark.asyncio
async def test_group_open_draft_ignores_new_program_name():
    user = SimpleNamespace(id=1, active_crew_id=99)
    ctx = AgentContext(
        session=AsyncMock(),
        user=user,
        default_crew_id=42,
        forbid_new_program=True,
    )
    fake_row = SimpleNamespace(id=7, crew_id=42, new_name=None)

    with (
        patch(
            "app.services.agent.tools.open_draft_for_crew",
            new=AsyncMock(return_value=fake_row),
        ) as open_crew,
        patch(
            "app.services.agent.tools.open_draft_new_program",
            new=AsyncMock(),
        ) as open_new,
        patch(
            "app.services.agent.tools.is_member",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "app.services.agent.tools.draft_dict",
            return_value={"templates": []},
        ),
    ):
        out = await _open_draft(
            ctx, {"new_program_name": "День ног супер"}
        )

    open_new.assert_not_called()
    open_crew.assert_awaited_once()
    assert open_crew.await_args.args[2] == 42
    assert out.get("ok") is True or out.get("crew_id") == 42 or "crew_id" in out
    assert ctx.draft is fake_row


@pytest.mark.asyncio
async def test_group_open_draft_defaults_to_chat_crew():
    user = SimpleNamespace(id=1, active_crew_id=99)  # active is solo, chat is 42
    ctx = AgentContext(
        session=AsyncMock(),
        user=user,
        default_crew_id=42,
        forbid_new_program=True,
    )
    fake_row = SimpleNamespace(id=8, crew_id=42, new_name=None)

    with (
        patch(
            "app.services.agent.tools.open_draft_for_crew",
            new=AsyncMock(return_value=fake_row),
        ) as open_crew,
        patch(
            "app.services.agent.tools.is_member",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "app.services.agent.tools.draft_dict",
            return_value={"templates": []},
        ),
    ):
        out = await _open_draft(ctx, {})

    assert open_crew.await_args.args[2] == 42
    assert out.get("crew_id") == 42


def test_resolve_crew_id_prefers_default():
    user = SimpleNamespace(id=1, active_crew_id=99)
    ctx = AgentContext(session=MagicMock(), user=user, default_crew_id=42)
    assert ctx.resolve_crew_id(None) == 42
    assert ctx.resolve_crew_id(7) == 7
