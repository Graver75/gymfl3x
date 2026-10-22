"""Admin-tunable allowlists of agent tools per place (chat / group / admin)."""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AppSetting
from app.services.agent.tools import READ_ONLY_TOOLS, Tool, all_tools

logger = logging.getLogger("gymflex.agent.tool_policy")

PLACES: tuple[str, ...] = ("chat", "chat_group", "chat_admin")

PLACE_LABELS_RU: dict[str, str] = {
    "chat": "Личка",
    "chat_group": "Группа",
    "chat_admin": "Админ-чат",
}

SETTING_PREFIX = "agent_tools_"

ATHLETE_PLACES: frozenset[str] = frozenset({"chat", "chat_group"})


def setting_key(place: str) -> str:
    return f"{SETTING_PREFIX}{place}"


def catalog_for(place: str) -> list[Tool]:
    if place == "chat_admin":
        from app.services.agent.admin_tools import ADMIN_TOOLS

        return list(ADMIN_TOOLS)
    if place in ATHLETE_PLACES:
        return all_tools()
    return []


def catalog_names(place: str) -> set[str]:
    return {t.name for t in catalog_for(place)}


def default_enabled(place: str) -> set[str]:
    return catalog_names(place)


def _parse_names(raw: str | None, *, valid: set[str]) -> set[str] | None:
    """Return parsed ∩ valid, or None if missing/invalid → use defaults."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return set()
    try:
        data = json.loads(text)
    except Exception:
        logger.warning("tool_policy: bad JSON, using defaults")
        return None
    if not isinstance(data, list):
        return None
    out: set[str] = set()
    for item in data:
        name = str(item or "").strip()
        if name and name in valid:
            out.add(name)
    return out


async def get_enabled(session: AsyncSession, place: str) -> set[str]:
    if place not in PLACES:
        return set()
    valid = catalog_names(place)
    row = await session.get(AppSetting, setting_key(place))
    if row is None:
        return set(default_enabled(place))
    parsed = _parse_names(row.value, valid=valid)
    if parsed is None:
        return set(default_enabled(place))
    return parsed


async def is_customized(session: AsyncSession, place: str) -> bool:
    row = await session.get(AppSetting, setting_key(place))
    return row is not None


def resolve_allowed(
    place: str,
    enabled: set[str] | frozenset[str],
    *,
    allow_mutate: bool,
) -> set[str]:
    """Final tool set for one agent turn."""
    base = set(enabled) & catalog_names(place)
    if place == "chat_admin":
        return base
    if place in ATHLETE_PLACES:
        if allow_mutate:
            return base
        return base & set(READ_ONLY_TOOLS)
    return set()


def _dump_names(names: set[str]) -> str:
    return json.dumps(sorted(names), ensure_ascii=False)


async def set_enabled(session: AsyncSession, place: str, names: set[str]) -> set[str]:
    """Persist an explicit allowlist (snapshot)."""
    if place not in PLACES:
        raise ValueError(f"unknown place: {place}")
    valid = catalog_names(place)
    cleaned = {n for n in names if n in valid}
    key = setting_key(place)
    row = await session.get(AppSetting, key)
    payload = _dump_names(cleaned)
    if row is None:
        session.add(AppSetting(key=key, value=payload))
    else:
        row.value = payload
    await session.flush()
    return cleaned


async def set_tool_enabled(
    session: AsyncSession,
    place: str,
    name: str,
    on: bool,
) -> set[str]:
    """Toggle one tool; first toggle materializes current effective set into DB."""
    if place not in PLACES:
        raise ValueError(f"unknown place: {place}")
    valid = catalog_names(place)
    if name not in valid:
        raise ValueError(f"unknown tool {name!r} for {place}")
    current = await get_enabled(session, place)
    if on:
        current.add(name)
    else:
        current.discard(name)
    return await set_enabled(session, place, current)


async def reset_place(session: AsyncSession, place: str) -> None:
    """Delete override → code defaults on next get_enabled."""
    if place not in PLACES:
        raise ValueError(f"unknown place: {place}")
    row = await session.get(AppSetting, setting_key(place))
    if row is not None:
        await session.delete(row)
        await session.flush()


def place_from_kind(kind: str) -> str:
    if kind == "chat_admin":
        return "chat_admin"
    if kind == "chat_group":
        return "chat_group"
    return "chat"


def place_stats(enabled: set[str], place: str) -> dict[str, Any]:
    total = len(catalog_names(place))
    on = len(enabled & catalog_names(place))
    return {"enabled": on, "total": total, "custom": None}
