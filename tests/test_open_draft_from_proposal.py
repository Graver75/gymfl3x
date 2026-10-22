"""open_draft continues from open voting proposal, not bare live."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.agent.drafts import open_draft_for_crew


@pytest.mark.asyncio
async def test_open_draft_seeds_from_pending_proposal():
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()

    live = {
        "templates": [{"key": "id:1", "name": "День ног", "exercises": []}],
        "schedule": [{"weekday": 5, "template_key": None}],
    }
    pending_draft = {
        "templates": [
            {
                "key": "id:1",
                "name": "День ног",
                "exercises": [
                    {"key": "new:1", "name": "Приседания со штангой"},
                ],
            }
        ],
        "schedule": [{"weekday": 5, "template_key": "id:1"}],
    }
    pending = SimpleNamespace(draft_json="PENDING_JSON")

    captured: dict = {}

    def capture_add(row):
        captured["row"] = row

    session.add.side_effect = capture_add

    with (
        patch(
            "app.services.agent.drafts.discard_open_drafts",
            new=AsyncMock(return_value=0),
        ),
        patch(
            "app.services.agent.drafts.snapshot_live",
            new=AsyncMock(return_value=live),
        ),
        patch(
            "app.services.program_proposal.open_proposal",
            new=AsyncMock(return_value=pending),
        ),
        patch(
            "app.services.program_proposal.parse_draft",
            side_effect=lambda raw: pending_draft if raw == "PENDING_JSON" else live,
        ),
        patch(
            "app.services.agent.drafts.dump_draft",
            side_effect=lambda d: "DRAFT:" + d["templates"][0]["exercises"][0]["name"]
            if d.get("templates") and d["templates"][0].get("exercises")
            else "LIVE",
        ),
    ):
        row = await open_draft_for_crew(session, user_id=1, crew_id=1)

    assert "Приседания со штангой" in row.draft_json
    assert row.base_json == "LIVE"
    assert row.seed_json == row.draft_json
    assert row.crew_id == 1


@pytest.mark.asyncio
async def test_open_draft_uses_live_when_no_proposal():
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    live = {"templates": [{"key": "id:1", "name": "День ног", "exercises": []}], "schedule": []}

    with (
        patch(
            "app.services.agent.drafts.discard_open_drafts",
            new=AsyncMock(return_value=0),
        ),
        patch(
            "app.services.agent.drafts.snapshot_live",
            new=AsyncMock(return_value=live),
        ),
        patch(
            "app.services.program_proposal.open_proposal",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.services.agent.drafts.dump_draft",
            return_value="LIVE_ONLY",
        ),
    ):
        row = await open_draft_for_crew(session, user_id=1, crew_id=1)

    assert row.draft_json == "LIVE_ONLY"
    assert row.base_json == "LIVE_ONLY"
    assert row.seed_json == "LIVE_ONLY"
