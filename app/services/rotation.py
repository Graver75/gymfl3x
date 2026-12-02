"""Rotation schedule: ordered workout days, independent of the weekday.

Pointer choice
--------------
The next day is **per user**, including on a shared / group program.
The cycle (A → B → C → A) is the same for every member, but the position
is the day after that member's own last started or finished session
(``sessions`` rows, status active or finished). A skipped session does not
advance the cycle. Nothing is stored on the crew: two people on one program
can sit on different letters. A manual pick starts that template and thereby
becomes the new anchor, so the following day is the one after the pick.

``Crew.schedule_mode`` is ``weekdays`` (default, unchanged) or ``rotation``.
``Crew.reminder_weekdays`` is optional and used only in rotation mode:
NULL = remind every calendar day, "" = no automatic reminders,
"0,2,4" = only those weekdays (0 = Monday). The weekday ``schedule`` rows
stay in place so switching back to weekdays restores the old map; they do
not choose the rotation template.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    Crew,
    ScheduleDay,
    SessionStatus,
    WorkoutSession,
    WorkoutTemplate,
)

MODE_WEEKDAYS = "weekdays"
MODE_ROTATION = "rotation"
MODE_LABELS = {
    MODE_WEEKDAYS: "по дням недели",
    MODE_ROTATION: "ротация",
}


def normalize_mode(value: object | None) -> str:
    raw = str(value or "").strip().lower()
    if raw in {MODE_ROTATION, "rotate", "ротация"}:
        return MODE_ROTATION
    return MODE_WEEKDAYS


def _day_ints(raw: object) -> list[int]:
    if isinstance(raw, (list, tuple, set)):
        parts = list(raw)
    else:
        parts = str(raw).replace(";", ",").split(",")
    out: list[int] = []
    for part in parts:
        try:
            day = int(str(part).strip())
        except (TypeError, ValueError):
            continue
        if 0 <= day <= 6 and day not in out:
            out.append(day)
    return sorted(out)


def reminder_json_value(raw: object | None) -> list[int] | None:
    """Draft/JSON form: None = every day, [] = no weekdays, else sorted days."""
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if text.lower() in {"all", "*", "every", "каждый"}:
            return None
        if text == "":
            return []
        return _day_ints(text)
    if isinstance(raw, (list, tuple, set)):
        return _day_ints(raw)
    return None


def column_from_json(value: object | None) -> str | None:
    """DB column: NULL every day, '' none, '0,2,4' those days."""
    days = reminder_json_value(value) if not isinstance(value, list) else value
    if isinstance(value, list):
        days = _day_ints(value)
    if days is None:
        return None
    if not days:
        return ""
    return ",".join(str(d) for d in days)


def json_from_column(raw: str | None) -> list[int] | None:
    if raw is None:
        return None
    if str(raw).strip() == "":
        return []
    return _day_ints(raw)


def reminder_allows(raw: str | None, weekday: int) -> bool:
    days = json_from_column(raw)
    if days is None:
        return True
    return int(weekday) in days


def next_rotation_index(ordered_ids: list[int], last_template_id: int | None) -> int:
    """Index of the day after ``last_template_id``, wrapping. Unknown → first."""
    if not ordered_ids:
        return 0
    if last_template_id is None or last_template_id not in ordered_ids:
        return 0
    return (ordered_ids.index(int(last_template_id)) + 1) % len(ordered_ids)


def seed_rotation_order(
    weekday_template_ids: list[tuple[int, int]], all_ids: list[int]
) -> list[int]:
    """Weekday order (Mon→Sun, first assignment wins), then leftover ids."""
    ordered: list[int] = []
    for _weekday, template_id in sorted(weekday_template_ids, key=lambda row: row[0]):
        if template_id not in ordered:
            ordered.append(int(template_id))
    for template_id in all_ids:
        if int(template_id) not in ordered:
            ordered.append(int(template_id))
    return ordered


def rotation_names(data: dict[str, Any]) -> list[str]:
    return [str(t.get("name") or "") for t in (data.get("templates") or [])]


def rotation_keys(data: dict[str, Any]) -> list[object]:
    return [t.get("key") for t in (data.get("templates") or [])]


def reorder_templates(draft: dict[str, Any], indices: list[int]) -> str | None:
    templates = list(draft.get("templates") or [])
    if sorted(indices) != list(range(len(templates))):
        return "Нужен полный порядок всех дней ротации."
    draft["templates"] = [templates[i] for i in indices]
    return None


@dataclass
class TodayView:
    mode: str
    template: WorkoutTemplate | None
    days: list[WorkoutTemplate]
    in_progress: bool
    reminder_today: bool


def _sort_templates(rows: list[WorkoutTemplate]) -> list[WorkoutTemplate]:
    return sorted(
        rows,
        key=lambda t: (
            t.rotation_position is None,
            t.rotation_position if t.rotation_position is not None else 0,
            t.id,
        ),
    )


async def ordered_rotation_templates(
    session: AsyncSession, crew_id: int | None
) -> list[WorkoutTemplate]:
    if crew_id is None:
        return []
    rows = list(
        (
            await session.execute(
                select(WorkoutTemplate)
                .where(WorkoutTemplate.crew_id == crew_id)
                .options(selectinload(WorkoutTemplate.exercises))
            )
        )
        .scalars()
        .all()
    )
    return _sort_templates(rows)


async def crew_mode(session: AsyncSession, crew_id: int | None) -> str:
    if crew_id is None:
        return MODE_WEEKDAYS
    crew = await session.get(Crew, crew_id)
    if crew is None:
        return MODE_WEEKDAYS
    return normalize_mode(getattr(crew, "schedule_mode", None))


async def _schedule_pairs(
    session: AsyncSession, crew_id: int
) -> list[tuple[int, int]]:
    rows = (
        await session.execute(
            select(ScheduleDay.weekday, ScheduleDay.template_id).where(
                ScheduleDay.crew_id == crew_id
            )
        )
    ).all()
    return [(int(wd), int(tid)) for wd, tid in rows]


async def ensure_rotation_positions(session: AsyncSession, crew_id: int) -> None:
    """Give every template a dense rotation_position. First call follows weekdays."""
    rows = list(
        (
            await session.execute(
                select(WorkoutTemplate).where(WorkoutTemplate.crew_id == crew_id)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return
    if all(t.rotation_position is not None for t in rows):
        for i, tpl in enumerate(_sort_templates(rows)):
            tpl.rotation_position = i
        return
    placed = [t for t in rows if t.rotation_position is not None]
    if not placed:
        order = seed_rotation_order(
            await _schedule_pairs(session, crew_id),
            [t.id for t in sorted(rows, key=lambda t: t.id)],
        )
        by_id = {t.id: t for t in rows}
        for i, tid in enumerate(order):
            by_id[tid].rotation_position = i
        return
    next_pos = max(int(t.rotation_position or 0) for t in placed) + 1
    for tpl in sorted(
        (t for t in rows if t.rotation_position is None), key=lambda t: t.id
    ):
        tpl.rotation_position = next_pos
        next_pos += 1


async def set_schedule_mode(
    session: AsyncSession,
    crew: Crew,
    mode: str,
    *,
    actor_user_id: int | None = None,
) -> str:
    """Switch crew mode. Weekday rows are kept. Rotation seeds order + reminders."""
    from app.services.program_changelog import log_program_change

    new_mode = normalize_mode(mode)
    old_mode = normalize_mode(getattr(crew, "schedule_mode", None))
    if new_mode == MODE_ROTATION:
        await ensure_rotation_positions(session, crew.id)
        if crew.reminder_weekdays is None and old_mode != MODE_ROTATION:
            pairs = await _schedule_pairs(session, crew.id)
            days = sorted({wd for wd, _tid in pairs})
            if days:
                crew.reminder_weekdays = ",".join(str(d) for d in days)
    if old_mode != new_mode:
        crew.schedule_mode = new_mode
        await log_program_change(
            session,
            action="sched.mode",
            actor_user_id=actor_user_id,
            detail=f"{MODE_LABELS[old_mode]} → {MODE_LABELS[new_mode]}",
            crew_id=crew.id,
        )
    else:
        crew.schedule_mode = new_mode
    return new_mode


async def move_rotation_day(
    session: AsyncSession, crew_id: int, template_id: int, delta: int
) -> str | None:
    rows = await ordered_rotation_templates(session, crew_id)
    ids = [t.id for t in rows]
    if template_id not in ids:
        return "Нет такого дня."
    index = ids.index(template_id)
    target = index + int(delta)
    if target < 0 or target >= len(ids):
        return None
    ids[index], ids[target] = ids[target], ids[index]
    by_id = {t.id: t for t in rows}
    for pos, tid in enumerate(ids):
        by_id[tid].rotation_position = pos
    return None


async def append_rotation_position(session: AsyncSession, template: WorkoutTemplate) -> None:
    """Put a newly created template at the end of the cycle."""
    if template.crew_id is None:
        template.rotation_position = 0
        return
    await ensure_rotation_positions(session, template.crew_id)
    rows = list(
        (
            await session.execute(
                select(WorkoutTemplate.rotation_position).where(
                    WorkoutTemplate.crew_id == template.crew_id,
                    WorkoutTemplate.id != template.id,
                )
            )
        )
        .scalars()
        .all()
    )
    nums = [int(p) for p in rows if p is not None]
    template.rotation_position = (max(nums) + 1) if nums else 0


async def last_anchor_template_id(
    session: AsyncSession, user_id: int, template_ids: list[int]
) -> int | None:
    if not template_ids:
        return None
    row = (
        await session.execute(
            select(WorkoutSession.template_id)
            .where(
                WorkoutSession.user_id == user_id,
                WorkoutSession.template_id.in_(template_ids),
                WorkoutSession.status.in_(
                    (SessionStatus.active, SessionStatus.finished)
                ),
            )
            .order_by(WorkoutSession.started_at.desc(), WorkoutSession.id.desc())
            .limit(1)
        )
    ).first()
    if row is None or row[0] is None:
        return None
    return int(row[0])


async def next_rotation_template(
    session: AsyncSession, *, user_id: int, crew_id: int | None
) -> WorkoutTemplate | None:
    days = await ordered_rotation_templates(session, crew_id)
    if not days:
        return None
    ids = [t.id for t in days]
    last_id = await last_anchor_template_id(session, user_id, ids)
    return days[next_rotation_index(ids, last_id)]


async def active_crew_template(
    session: AsyncSession, *, user_id: int, crew_id: int | None
) -> WorkoutTemplate | None:
    row = (
        await session.execute(
            select(WorkoutSession)
            .where(
                WorkoutSession.user_id == user_id,
                WorkoutSession.status == SessionStatus.active,
                WorkoutSession.template_id.is_not(None),
            )
            .order_by(WorkoutSession.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None or row.template_id is None:
        return None
    tpl = (
        await session.execute(
            select(WorkoutTemplate)
            .where(WorkoutTemplate.id == row.template_id)
            .options(selectinload(WorkoutTemplate.exercises))
        )
    ).scalar_one_or_none()
    if tpl is None:
        return None
    if crew_id is not None and tpl.crew_id != crew_id:
        return None
    return tpl


async def today_view(
    session: AsyncSession,
    *,
    user_id: int,
    crew_id: int | None,
    on_date: date,
) -> TodayView:
    """Weekdays: existing weekday map (including one-day override).

    Rotation: the in-progress template if this user already started one,
    otherwise the next day in their personal cycle.
    """
    from app.services.reminders import get_template_for_weekday

    mode = await crew_mode(session, crew_id)
    if mode != MODE_ROTATION:
        tpl = await get_template_for_weekday(
            session, on_date.weekday(), crew_id=crew_id, on_date=on_date
        )
        return TodayView(
            mode=MODE_WEEKDAYS,
            template=tpl,
            days=[],
            in_progress=False,
            reminder_today=tpl is not None,
        )
    crew = await session.get(Crew, crew_id) if crew_id is not None else None
    days = await ordered_rotation_templates(session, crew_id)
    reminder = reminder_allows(
        getattr(crew, "reminder_weekdays", None) if crew else None,
        on_date.weekday(),
    )
    active = await active_crew_template(session, user_id=user_id, crew_id=crew_id)
    if active is not None:
        return TodayView(
            mode=MODE_ROTATION,
            template=active,
            days=days,
            in_progress=True,
            reminder_today=reminder,
        )
    nxt = await next_rotation_template(session, user_id=user_id, crew_id=crew_id)
    return TodayView(
        mode=MODE_ROTATION,
        template=nxt,
        days=days,
        in_progress=False,
        reminder_today=reminder,
    )


async def adherence_weekdays(session: AsyncSession, crew_id: int | None) -> set[int]:
    """Weekdays used for streaks. Rotation prefers the reminder filter.

    When reminders are every day (NULL) and a weekday map still exists,
    streaks keep using that map so switching to rotation does not turn
    attendance into a 7-day obligation. An explicit reminder list wins.
    """
    if crew_id is None:
        return set()
    scheduled = {
        int(w)
        for w in (
            await session.execute(
                select(ScheduleDay.weekday).where(ScheduleDay.crew_id == crew_id)
            )
        )
        .scalars()
        .all()
    }
    crew = await session.get(Crew, crew_id)
    if crew is None or normalize_mode(crew.schedule_mode) != MODE_ROTATION:
        return scheduled
    parsed = json_from_column(crew.reminder_weekdays)
    if parsed is None:
        return scheduled
    return set(parsed)


def diff_schedule_lines(live: dict[str, Any], draft: dict[str, Any]) -> list[str]:
    """Extra diff lines for mode, reminder days and rotation order."""
    return [row[0] for row in diff_schedule_changes(live, draft)]


def diff_schedule_changes(
    live: dict[str, Any], draft: dict[str, Any]
) -> list[tuple[str, dict[str, str]]]:
    """(line, schedule-row) pairs so vote cards show mode and circle order."""
    changes: list[tuple[str, dict[str, str]]] = []
    live_mode = normalize_mode(live.get("schedule_mode"))
    draft_mode = normalize_mode(draft.get("schedule_mode"))
    if live_mode != draft_mode:
        line = f"Режим расписания: {MODE_LABELS[live_mode]} → {MODE_LABELS[draft_mode]}"
        changes.append(
            (
                line,
                {
                    "day": "режим",
                    "before": MODE_LABELS[live_mode],
                    "after": MODE_LABELS[draft_mode],
                },
            )
        )
    live_rem = live.get("reminder_weekdays") if "reminder_weekdays" in live else None
    draft_rem = draft.get("reminder_weekdays") if "reminder_weekdays" in draft else None
    if live_rem != draft_rem and (
        live_mode == MODE_ROTATION or draft_mode == MODE_ROTATION
    ):
        before = _reminder_label(live_rem)
        after = _reminder_label(draft_rem)
        changes.append(
            (
                f"Дни напоминаний: {before} → {after}",
                {"day": "напоминания", "before": before, "after": after},
            )
        )
    if (live_mode == MODE_ROTATION or draft_mode == MODE_ROTATION) and rotation_names(
        live
    ) != rotation_names(draft):
        before = " → ".join(rotation_names(live)) or "—"
        after = " → ".join(rotation_names(draft)) or "—"
        changes.append(
            (
                f"Порядок ротации: {after}",
                {"day": "ротация", "before": before, "after": after},
            )
        )
    return changes


def _reminder_label(value: object | None) -> str:
    from app.services.reminders import WEEKDAY_NAMES

    days = reminder_json_value(value) if not isinstance(value, list) else value
    if isinstance(value, list):
        days = _day_ints(value)
    if days is None:
        return "каждый день"
    if not days:
        return "нет"
    return ", ".join(WEEKDAY_NAMES[d] for d in days)


def rebase_schedule_fields(
    seed: dict[str, Any], agent: dict[str, Any], result: dict[str, Any]
) -> None:
    """Copy mode / reminder / template order when the agent actually changed them."""
    if normalize_mode(agent.get("schedule_mode")) != normalize_mode(
        seed.get("schedule_mode")
    ):
        result["schedule_mode"] = normalize_mode(agent.get("schedule_mode"))
    if ("reminder_weekdays" in agent or "reminder_weekdays" in seed) and agent.get(
        "reminder_weekdays"
    ) != seed.get("reminder_weekdays"):
        if "reminder_weekdays" in agent:
            result["reminder_weekdays"] = agent.get("reminder_weekdays")
    if rotation_keys(agent) != rotation_keys(seed):
        by_key: dict[object, dict[str, Any]] = {}
        for tpl in result.get("templates") or []:
            by_key[tpl.get("key")] = tpl
        ordered: list[dict[str, Any]] = []
        used: set[object] = set()
        for key in rotation_keys(agent):
            tpl = by_key.get(key)
            if tpl is not None and key not in used:
                ordered.append(tpl)
                used.add(key)
        for tpl in result.get("templates") or []:
            key = tpl.get("key")
            if key not in used:
                ordered.append(tpl)
                used.add(key)
        result["templates"] = ordered


async def apply_schedule_fields(
    session: AsyncSession,
    crew_id: int,
    draft: dict[str, Any],
    key_to_row: dict[str, WorkoutTemplate],
    *,
    actor_user_id: int | None,
) -> None:
    """Persist mode, optional reminder filter and rotation order from a draft."""
    from app.services.program_changelog import log_program_change

    crew = await session.get(Crew, crew_id)
    if crew is None:
        return
    if "schedule_mode" in draft:
        new_mode = normalize_mode(draft.get("schedule_mode"))
        old_mode = normalize_mode(crew.schedule_mode)
        if old_mode != new_mode:
            crew.schedule_mode = new_mode
            await log_program_change(
                session,
                action="sched.mode",
                actor_user_id=actor_user_id,
                detail=f"{MODE_LABELS[old_mode]} → {MODE_LABELS[new_mode]}",
                crew_id=crew_id,
            )
        else:
            crew.schedule_mode = new_mode
    if "reminder_weekdays" in draft:
        crew.reminder_weekdays = column_from_json(draft.get("reminder_weekdays"))
    applied_mode = (
        normalize_mode(draft.get("schedule_mode"))
        if "schedule_mode" in draft
        else normalize_mode(crew.schedule_mode)
    )
    if applied_mode == MODE_ROTATION:
        for index, spec in enumerate(draft.get("templates") or []):
            row = key_to_row.get(str(spec.get("key")))
            if row is not None:
                row.rotation_position = index
