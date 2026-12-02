"""Structural program change log for program_review AI context."""

from __future__ import annotations

from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import ProgramChangeLog, User

# How many latest entries go into AI payload and admin card.
CHANGE_LOG_LIMIT = 10

ACTION_LABELS: dict[str, str] = {
    "ex.add": "упр. добавлено",
    "ex.remove": "упр. удалено",
    "ex.rename": "упр. переименовано",
    "ex.machine": "тренажёр",
    "ex.muscles": "группы мышц",
    "ex.targets": "цели (сеты/репы/шаг)",
    "ex.pair": "суперсет-пара",
    "ex.bodyweight": "свой/внешний вес",
    "ex.timed": "на время",
    "ex.reorder": "порядок",
    "ex.move": "перенос в шаблон",
    "sched.set": "день → шаблон",
    "sched.clear": "день → rest",
    "tpl.create": "шаблон создан",
    "tpl.delete": "шаблон удалён",
    "tpl.rename": "шаблон переименован",
    "proposal.approved": "согласовано предложение",
    "draft.applied": "вариант применён",
    "draft.archive": "программа в истории",
    "choice.applied": "выбор варианта",
    "choice.kept": "оставили текущую",
}


def action_label(action: str) -> str:
    return ACTION_LABELS.get(action, action)


async def log_program_change(
    session: AsyncSession,
    *,
    action: str,
    actor_user_id: int | None = None,
    exercise_name: str | None = None,
    template_name: str | None = None,
    weekday: int | None = None,
    exercise_id: int | None = None,
    template_id: int | None = None,
    detail: str | None = None,
    crew_id: int | None = None,
) -> ProgramChangeLog:
    if crew_id is None and template_id is not None:
        from app.db.models import WorkoutTemplate

        tpl = await session.get(WorkoutTemplate, template_id)
        if tpl is not None:
            crew_id = tpl.crew_id
    row = ProgramChangeLog(
        action=action[:40],
        actor_user_id=actor_user_id,
        crew_id=crew_id,
        exercise_name=(exercise_name[:128] if exercise_name else None),
        template_name=(template_name[:128] if template_name else None),
        weekday=weekday,
        exercise_id=exercise_id,
        template_id=template_id,
        detail=(detail[:2000] if detail else None),
    )
    session.add(row)
    return row


def change_to_dict(row: ProgramChangeLog) -> dict[str, Any]:
    actor: User | None = getattr(row, "actor", None)
    at = row.created_at.isoformat() if row.created_at else None
    return {
        "at": at,
        "action": row.action,
        "label": action_label(row.action),
        "ex": row.exercise_name,
        "tpl": row.template_name,
        "wd": row.weekday,
        "detail": row.detail,
        "actor": (actor.display_name if actor else None),
    }


def format_change_line(item: dict[str, Any], *, with_at: bool = True) -> str:
    """One human-readable line for admin card / debugging."""
    parts: list[str] = []
    if with_at and item.get("at"):
        parts.append(_short_date(str(item["at"])))
    label = item.get("label") or action_label(str(item.get("action") or ""))
    parts.append(label)
    if item.get("ex"):
        parts.append(f"«{item['ex']}»")
    if item.get("tpl"):
        parts.append(f"[{item['tpl']}]")
    if item.get("wd") is not None:
        parts.append(f"wd={item['wd']}")
    if item.get("detail"):
        parts.append(str(item["detail"]))
    return " · ".join(parts)


def _short_date(at: str) -> str:
    """2026-09-23T15:00:00+03:00 → 23.09"""
    try:
        date_part = at.split("T", 1)[0]
        _y, m, d = date_part.split("-")
        return f"{d}.{m}"
    except ValueError:
        return at[:10]


# Athlete-facing verbs on the Program card
_CARD_VERBS: dict[str, str] = {
    "ex.add": "добавлено",
    "ex.remove": "убрано",
    "ex.rename": "переименовано",
    "ex.machine": "тренажёр",
    "ex.muscles": "мышцы",
    "ex.targets": "цели",
    "ex.pair": "суперсет",
    "ex.bodyweight": "нагрузка",
    "ex.timed": "на время",
    "ex.reorder": "порядок",
    "ex.move": "перенесено",
    "sched.set": "день",
    "sched.clear": "день → rest",
    "tpl.create": "шаблон",
    "tpl.delete": "шаблон удалён",
    "tpl.rename": "шаблон",
}


def _card_detail_short(detail: str | None) -> str:
    if not detail:
        return ""
    # Drop parenthetical notes like "(вместо суперсета…)"
    # Keep "old → new" intact so targets/rename show the new value.
    return detail.split("(")[0].strip()


# Athlete-facing: hide bulk/admin noise
_HIDE_DETAIL_PREFIXES = (
    "archive catalog seed:",
)

# What athletes see under Program → Changes (structure of their days)
_ATHLETE_ACTIONS = frozenset(
    {
        "ex.add",
        "ex.remove",
        "ex.rename",
        "ex.move",
        "ex.reorder",
        "ex.targets",
        "sched.set",
        "sched.clear",
        "tpl.create",
        "tpl.delete",
        "tpl.rename",
    }
)

# Fetch extra rows so seed/muscle noise does not eat the whole LIMIT window
_ATHLETE_FETCH_CAP = 100


def _is_noise_change(item: dict[str, Any]) -> bool:
    detail = str(item.get("detail") or "")
    detail_l = detail.lower()
    if any(detail.startswith(p) for p in _HIDE_DETAIL_PREFIXES):
        return True
    # Muscle/archive seed lines look like "… (seed, 1)"
    if "(seed" in detail_l:
        return True
    # Bulk machine backfill from catalog sync: "→ Life Fitness … (1 экз.)"
    if "экз." in detail_l or detail.lstrip().startswith(("→", "->")):
        return True
    action = str(item.get("action") or "")
    if action and action not in _ATHLETE_ACTIONS:
        return True
    return False


def format_changelog_html(items: list[dict[str, Any]]) -> str:
    """Standalone HTML view of recent program edits (newest first)."""
    from app import ui_copy as ui

    # Caller should already pass athlete-filtered items; keep a safety net.
    items = [i for i in items if not _is_noise_change(i)]
    if not items:
        return (
            f"{ui.ICO_HISTORY} {ui.b(ui.BTN_PROGRAM_CHANGES)}\n\n"
            "Пока правок программы не было."
        )

    ordered = list(reversed(items))
    lines: list[str] = [
        f"{ui.ICO_HISTORY} {ui.b(ui.BTN_PROGRAM_CHANGES)}",
        "<i>Последние правки структуры программы</i>",
    ]

    prev_header: str | None = None
    for item in ordered:
        day = _short_date(str(item.get("at") or "")) if item.get("at") else ""
        tpl = (item.get("tpl") or "").strip()
        header = f"{day} · {tpl}" if day and tpl else (day or tpl or "правка")
        if header != prev_header:
            lines.append("")
            lines.append(ui.b(header))
            prev_header = header

        verb = _CARD_VERBS.get(str(item.get("action") or ""), item.get("label") or "правка")
        ex = item.get("ex")
        detail = _card_detail_short(
            item.get("detail") if isinstance(item.get("detail"), str) else None
        )
        if ex:
            bit = f"· {ui.esc(verb)} «{ui.esc(ex)}»"
            if detail and str(item.get("action")) in {"ex.add", "ex.targets", "ex.rename"}:
                bit += f" — {ui.esc(detail)}"
            lines.append(bit)
        elif detail:
            lines.append(f"· {ui.esc(verb)}: {ui.esc(detail)}")
        else:
            lines.append(f"· {ui.esc(verb)}")

    return "\n".join(lines)


async def list_program_changes(
    session: AsyncSession,
    *,
    limit: int = CHANGE_LOG_LIMIT,
    crew_id: int | None = None,
    athlete_facing: bool = False,
) -> list[dict[str, Any]]:
    """Recent changes for one crew only. Empty if crew_id unknown — never leaks others.

    With athlete_facing=True, over-fetches then drops seed/admin noise so a burst of
    muscle/machine seed rows cannot empty the Program → Changes screen.
    """
    if crew_id is None:
        return []
    want = max(1, min(limit, 100))
    fetch_n = min(_ATHLETE_FETCH_CAP, max(want * 10, want)) if athlete_facing else want
    q = (
        select(ProgramChangeLog)
        .options(selectinload(ProgramChangeLog.actor))
        .where(ProgramChangeLog.crew_id == crew_id)
        .order_by(desc(ProgramChangeLog.id))
        .limit(fetch_n)
    )
    rows = list((await session.execute(q)).scalars().all())
    items = [change_to_dict(r) for r in rows]
    if athlete_facing:
        items = [i for i in items if not _is_noise_change(i)]
        items = items[:want]
    # Chronological for AI / format_changelog_html (oldest of the window first)
    items.reverse()
    return items
