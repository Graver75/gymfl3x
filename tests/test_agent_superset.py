"""Agent set_superset / clear_superset draft tools."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.agent.tools import (
    TOOLS_BY_NAME,
    _clear_superset,
    _parse_ex_keys,
    _set_superset,
)
from app.services.agent.drafts import draft_dict, save_draft_dict


def _draft(exercises: list[dict]) -> SimpleNamespace:
    data = {
        "templates": [
            {
                "key": "day1",
                "name": "День груди",
                "exercises": exercises,
            }
        ],
        "schedule": {},
    }
    row = SimpleNamespace(
        id=1,
        status="open",
        crew_id=1,
        draft_json=__import__("json").dumps(data, ensure_ascii=False),
        base_json="{}",
        seed_json=None,
        updated_at=None,
    )
    return row


def _ctx(draft: SimpleNamespace):
    ctx = SimpleNamespace(
        draft=draft,
        session=MagicMock(),
        user=SimpleNamespace(id=1, active_crew_id=1),
        log=MagicMock(),
        submitted_draft_id=None,
    )
    return ctx


def test_parse_ex_keys_variants():
    assert _parse_ex_keys({"ex_keys": ["a", "b", "a"]}) == ["a", "b"]
    assert _parse_ex_keys({"ex_key_a": "Жим", "ex_key_b": "Разводка"}) == [
        "Жим",
        "Разводка",
    ]
    assert _parse_ex_keys({"ex_keys": "a, b, c"}) == ["a", "b", "c"]


def test_tools_registered():
    assert "set_superset" in TOOLS_BY_NAME
    assert "clear_superset" in TOOLS_BY_NAME


@pytest.mark.asyncio
async def test_set_superset_links_and_reorders():
    draft = _draft(
        [
            {"key": "ex:a", "name": "Жим", "position": 0, "superset_pair_key": None},
            {"key": "ex:b", "name": "Тяга", "position": 1, "superset_pair_key": None},
            {
                "key": "ex:c",
                "name": "Разводка",
                "position": 2,
                "superset_pair_key": None,
            },
        ]
    )
    ctx = _ctx(draft)
    out = await _set_superset(
        ctx,
        {"ex_keys": ["Жим", "Разводка"], "pair_key": "chest_ss"},
    )
    assert out["ok"] is True
    assert out["pair_key"] == "chest_ss"
    assert out["count"] == 2
    data = draft_dict(draft)
    names = [ex["name"] for ex in data["templates"][0]["exercises"]]
    # Жим+Разводка together at anchor of Жим; Тяга after or shifted
    assert names[:2] == ["Жим", "Разводка"]
    assert data["templates"][0]["exercises"][0]["superset_pair_key"] == "chest_ss"
    assert data["templates"][0]["exercises"][1]["superset_pair_key"] == "chest_ss"
    assert data["templates"][0]["exercises"][2]["superset_pair_key"] is None


@pytest.mark.asyncio
async def test_set_superset_rejects_cross_day():
    data = {
        "templates": [
            {
                "key": "d1",
                "name": "A",
                "exercises": [
                    {"key": "ex:1", "name": "Жим", "position": 0},
                ],
            },
            {
                "key": "d2",
                "name": "B",
                "exercises": [
                    {"key": "ex:2", "name": "Присед", "position": 0},
                ],
            },
        ],
        "schedule": {},
    }
    draft = SimpleNamespace(
        id=1,
        status="open",
        crew_id=1,
        draft_json=__import__("json").dumps(data, ensure_ascii=False),
        base_json="{}",
        seed_json=None,
        updated_at=None,
    )
    out = await _set_superset(_ctx(draft), {"ex_key_a": "Жим", "ex_key_b": "Присед"})
    assert out["ok"] is False
    assert "одном дне" in (out.get("error") or "")


@pytest.mark.asyncio
async def test_clear_superset_drops_orphans():
    draft = _draft(
        [
            {
                "key": "ex:a",
                "name": "A",
                "position": 0,
                "superset_pair_key": "ss1",
            },
            {
                "key": "ex:b",
                "name": "B",
                "position": 1,
                "superset_pair_key": "ss1",
            },
            {
                "key": "ex:c",
                "name": "C",
                "position": 2,
                "superset_pair_key": None,
            },
        ]
    )
    out = await _clear_superset(_ctx(draft), {"ex_key": "A"})
    assert out["ok"] is True
    data = draft_dict(draft)
    # A cleared; B orphan also cleared
    assert data["templates"][0]["exercises"][0]["superset_pair_key"] is None
    assert data["templates"][0]["exercises"][1]["superset_pair_key"] is None


@pytest.mark.asyncio
async def test_find_superset_partner_cycles_three():
    from app.services.forearm_superset_migrate import find_superset_partner

    a = SimpleNamespace(id=1, template_id=10, position=0, superset_pair_key="g")
    b = SimpleNamespace(id=2, template_id=10, position=1, superset_pair_key="g")
    c = SimpleNamespace(id=3, template_id=10, position=2, superset_pair_key="g")
    session = MagicMock()

    class _Res:
        def scalars(self):
            return self

        def all(self):
            return [a, b, c]

    async def _execute(_q):
        return _Res()

    session.execute = _execute
    assert await find_superset_partner(session, a) is b
    assert await find_superset_partner(session, b) is c
    assert await find_superset_partner(session, c) is a
