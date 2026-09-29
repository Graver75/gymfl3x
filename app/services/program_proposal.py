"""Crew program drafts: snapshot, diff, apply, group-chat blurb."""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    Crew,
    CrewChat,
    CrewKind,
    CrewMember,
    GroupChat,
    ScheduleDay,
    TemplateExercise,
    WorkoutTemplate,
)
from app.services.program_changelog import log_program_change

logger = logging.getLogger("gymflex.proposal")

OPEN_STATUSES = ("draft", "voting")
WEEKDAY_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
WEEKDAY_FULL = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)


def _kind_value(kind: object) -> str:
    return str(getattr(kind, "value", kind) or "")


def hashtag_from_name(name: str) -> str:
    words = re.findall(r"[0-9A-Za-zА-Яа-яЁё]+", name)
    tag = "".join(words).lower()
    return (tag or "шаблон")[:64]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def new_key(prefix: str = "new") -> str:
    return f"{prefix}:{uuid.uuid4().hex[:8]}"


def empty_schedule() -> dict[str, str | None]:
    return {str(i): None for i in range(7)}


def parse_draft(raw: str | None) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    templates = data.get("templates")
    if not isinstance(templates, list):
        templates = []
    sched = empty_schedule()
    incoming = data.get("schedule") if isinstance(data.get("schedule"), dict) else {}
    for i in range(7):
        key = str(i)
        val = incoming.get(key)
        sched[key] = val if isinstance(val, str) and val else None
    return {"templates": templates, "schedule": sched}


def dump_draft(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


def touch(row: Any) -> None:
    row.updated_at = _now()


def sets_label(ex: dict[str, Any]) -> str:
    step = float(ex.get("weight_step") or 2.5)
    return (
        f"{int(ex.get('target_sets') or 0)}×"
        f"{int(ex.get('target_reps_min') or 0)}-{int(ex.get('target_reps_max') or 0)}"
        f", шаг {step:g} кг"
    )


def template_by_key(draft: dict[str, Any], key: str | None) -> dict[str, Any] | None:
    if not key:
        return None
    for tpl in draft.get("templates") or []:
        if tpl.get("key") == key:
            return tpl
    return None


def template_name(draft: dict[str, Any], key: str | None) -> str:
    tpl = template_by_key(draft, key)
    if tpl is None:
        return "отдых"
    return str(tpl.get("name") or "шаблон")


def _ex_from_row(ex: TemplateExercise) -> dict[str, Any]:
    return {
        "key": f"id:{ex.id}",
        "live_id": ex.id,
        "name": ex.name,
        "machine_name": ex.machine_name,
        "muscle_groups": ex.muscle_groups,
        "superset_pair_key": ex.superset_pair_key,
        "bodyweight": bool(ex.bodyweight),
        "position": int(ex.position or 0),
        "target_sets": int(ex.target_sets or 3),
        "target_reps_min": int(ex.target_reps_min or 8),
        "target_reps_max": int(ex.target_reps_max or 12),
        "weight_step": float(ex.weight_step or 2.5),
    }


async def snapshot_live(session: AsyncSession, crew_id: int) -> dict[str, Any]:
    templates = (
        await session.execute(
            select(WorkoutTemplate)
            .where(WorkoutTemplate.crew_id == crew_id)
            .options(selectinload(WorkoutTemplate.exercises))
            .order_by(WorkoutTemplate.id)
        )
    ).scalars().all()
    days = (
        await session.execute(select(ScheduleDay).where(ScheduleDay.crew_id == crew_id))
    ).scalars().all()
    draft_templates: list[dict[str, Any]] = []
    for tpl in templates:
        exercises = sorted(tpl.exercises, key=lambda e: (e.position, e.id))
        draft_templates.append(
            {
                "key": f"id:{tpl.id}",
                "live_id": tpl.id,
                "name": tpl.name,
                "hashtag": tpl.hashtag,
                "exercises": [_ex_from_row(ex) for ex in exercises],
            }
        )
    known = {t["key"] for t in draft_templates}
    sched = empty_schedule()
    for day in days:
        key = f"id:{day.template_id}"
        wd = int(day.weekday)
        if key in known and 0 <= wd <= 6:
            sched[str(wd)] = key
    return {"templates": draft_templates, "schedule": sched}


async def active_group_for_crew(session: AsyncSession, crew_id: int) -> GroupChat | None:
    q = (
        select(GroupChat)
        .join(CrewChat, CrewChat.group_chat_id == GroupChat.id)
        .where(CrewChat.crew_id == crew_id, GroupChat.active.is_(True))
        .order_by(GroupChat.id.asc())
    )
    return (await session.execute(q)).scalars().first()


async def crew_member_rows(session: AsyncSession, crew_id: int) -> list[CrewMember]:
    q = (
        select(CrewMember)
        .where(CrewMember.crew_id == crew_id)
        .options(selectinload(CrewMember.user))
        .order_by(CrewMember.id.asc())
    )
    return list((await session.execute(q)).scalars().all())


async def can_offer_change(session: AsyncSession, crew_id: int | None) -> bool:
    if crew_id is None:
        return False
    crew = await session.get(Crew, crew_id)
    if crew is None or _kind_value(crew.kind) != CrewKind.group.value:
        return False
    if await active_group_for_crew(session, crew_id) is None:
        return False
    members = await crew_member_rows(session, crew_id)
    return any(m.user is not None for m in members)


async def open_proposal(session: AsyncSession, crew_id: int):
    from app.db.models import ProgramProposal

    q = (
        select(ProgramProposal)
        .where(
            ProgramProposal.crew_id == crew_id,
            ProgramProposal.status.in_(OPEN_STATUSES),
        )
        .order_by(ProgramProposal.id.asc())
        .limit(1)
    )
    return (await session.execute(q)).scalar_one_or_none()


def _targets_changed(old: dict[str, Any], new: dict[str, Any]) -> bool:
    if int(old.get("target_sets") or 0) != int(new.get("target_sets") or 0):
        return True
    if int(old.get("target_reps_min") or 0) != int(new.get("target_reps_min") or 0):
        return True
    if int(old.get("target_reps_max") or 0) != int(new.get("target_reps_max") or 0):
        return True
    return abs(float(old.get("weight_step") or 0) - float(new.get("weight_step") or 0)) > 1e-6


def _match_live_ex(live_list: list[dict[str, Any]], ex: dict[str, Any]) -> dict[str, Any] | None:
    for old in live_list:
        if ex.get("key") and old.get("key") == ex.get("key"):
            return old
    for old in live_list:
        if ex.get("live_id") and old.get("live_id") == ex.get("live_id"):
            return old
    return None


def compute_diff(live: dict[str, Any], draft: dict[str, Any]) -> dict[str, Any]:
    live_tpls = {t.get("key"): t for t in live.get("templates") or []}
    draft_tpls = list(draft.get("templates") or [])
    draft_keys = {t.get("key") for t in draft_tpls}
    lines: list[str] = []
    structured: dict[str, Any] = {
        "templates_added": [],
        "templates_removed": [],
        "templates_renamed": [],
        "exercises_added": [],
        "exercises_removed": [],
        "exercises_renamed": [],
        "exercises_targets": [],
        "exercises_reordered": [],
        "schedule": [],
    }
    for tpl in draft_tpls:
        key = tpl.get("key")
        name = str(tpl.get("name") or "")
        prev = live_tpls.get(key)
        if prev is None:
            structured["templates_added"].append({"name": name})
            lines.append(f"Шаблон «{name}» добавлен")
            for ex in tpl.get("exercises") or []:
                structured["exercises_added"].append(
                    {"template": name, "name": ex.get("name"), "sets": sets_label(ex)}
                )
                lines.append(f"В «{name}» добавлено «{ex.get('name')}» ({sets_label(ex)})")
            continue
        old_name = str(prev.get("name") or "")
        if old_name != name:
            structured["templates_renamed"].append({"before": old_name, "after": name})
            lines.append(f"Шаблон «{old_name}» переименован в «{name}»")
        live_ex = list(prev.get("exercises") or [])
        seen: set[int] = set()
        for ex in tpl.get("exercises") or []:
            old = _match_live_ex(live_ex, ex)
            if old is None:
                structured["exercises_added"].append(
                    {"template": name, "name": ex.get("name"), "sets": sets_label(ex)}
                )
                lines.append(f"В «{name}» добавлено «{ex.get('name')}» ({sets_label(ex)})")
                continue
            seen.add(id(old))
            if str(old.get("name") or "") != str(ex.get("name") or ""):
                structured["exercises_renamed"].append(
                    {"template": name, "before": old.get("name"), "after": ex.get("name")}
                )
                lines.append(f"«{old.get('name')}» в «{name}»: стало «{ex.get('name')}»")
            if _targets_changed(old, ex):
                structured["exercises_targets"].append(
                    {
                        "template": name,
                        "name": ex.get("name"),
                        "before": sets_label(old),
                        "after": sets_label(ex),
                    }
                )
                lines.append(
                    f"«{ex.get('name')}» в «{name}»: цели {sets_label(old)} → {sets_label(ex)}"
                )
            if int(old.get("position") or 0) != int(ex.get("position") or 0):
                structured["exercises_reordered"].append(
                    {
                        "template": name,
                        "name": ex.get("name"),
                        "before": int(old.get("position") or 0) + 1,
                        "after": int(ex.get("position") or 0) + 1,
                    }
                )
                lines.append(
                    f"«{ex.get('name')}» в «{name}»: порядок "
                    f"{int(old.get('position') or 0) + 1} → {int(ex.get('position') or 0) + 1}"
                )
        for old in live_ex:
            if id(old) in seen:
                continue
            structured["exercises_removed"].append({"template": name, "name": old.get("name")})
            lines.append(f"Из «{name}» убрано «{old.get('name')}»")

    for key, tpl in live_tpls.items():
        if key not in draft_keys:
            name = str(tpl.get("name") or "")
            structured["templates_removed"].append({"name": name})
            lines.append(f"Шаблон «{name}» удалён")

    live_sched = live.get("schedule") or empty_schedule()
    draft_sched = draft.get("schedule") or empty_schedule()
    for i in range(7):
        k = str(i)
        before_key = live_sched.get(k)
        after_key = draft_sched.get(k)
        if before_key == after_key:
            continue
        before = template_name(live, before_key)
        after = template_name(draft, after_key)
        day = WEEKDAY_FULL[i]
        structured["schedule"].append({"day": day, "before": before, "after": after})
        lines.append(f"{day.capitalize()}: «{before}» → «{after}»")

    structured["lines"] = lines
    return structured


def diff_is_empty(diff: dict[str, Any]) -> bool:
    return not bool(diff.get("lines"))


def fallback_blurb(crew_name: str, diff: dict[str, Any]) -> str:
    lines = [f"Предлагаю обновить программу тусовки «{crew_name}»."]
    changes = [str(x) for x in (diff.get("lines") or [])]
    lines.append("")
    if not changes:
        lines.append("Отличий от текущей программы нет.")
    else:
        for item in changes[:20]:
            lines.append(f"— {item}")
        if len(changes) > 20:
            lines.append(f"— и ещё {len(changes) - 20}")
    lines.append("")
    lines.append("Если все нажмут «Да», программа станет такой. Один «Нет» — оставляем как есть.")
    return "\n".join(lines).strip()


def clean_blurb(text: str | None) -> str:
    if not text:
        return ""
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = re.sub(r"(?is)^json\s*", "", raw).strip()
    if raw.startswith("{") and raw.endswith("}"):
        return ""
    raw = re.sub(r"(?im)^GF_NEXT:.*$", "", raw).strip()
    if len(raw) > 1500:
        raw = raw[:1499].rstrip() + "…"
    return raw


async def compose_blurb(
    *,
    crew_name: str,
    diff: dict[str, Any],
    change_log: list[dict[str, Any]],
    user_id: int | None,
    user_label: str | None,
) -> str:
    payload = {
        "crew": crew_name,
        "diff": {k: v for k, v in diff.items() if k != "lines"},
        "lines": diff.get("lines") or [],
        "change_log": change_log,
    }
    text = None
    try:
        from app.services.nn_client import request_coach

        text = await request_coach(
            kind="program_proposal",
            athlete=payload,
            user_id=user_id,
            user_label=user_label,
            max_tokens=700,
        )
    except Exception:
        logger.exception("program proposal LLM failed")
        text = None
    cleaned = clean_blurb(text)
    if cleaned:
        return cleaned
    return fallback_blurb(crew_name, diff)


def _bounds(draft: dict[str, Any], ti: int, ei: int | None = None) -> str | None:
    templates = draft.get("templates") or []
    if not (0 <= ti < len(templates)):
        return "Нет такого шаблона."
    if ei is not None:
        exercises = templates[ti].get("exercises") or []
        if not (0 <= ei < len(exercises)):
            return "Нет такого упражнения."
    return None


def add_template(draft: dict[str, Any], name: str) -> str | None:
    name = (name or "").strip()
    if len(name) < 2:
        return "Слишком короткое название."
    draft["templates"].append(
        {
            "key": new_key(),
            "live_id": None,
            "name": name[:128],
            "hashtag": hashtag_from_name(name),
            "exercises": [],
        }
    )
    return None


def rename_template(draft: dict[str, Any], ti: int, name: str) -> str | None:
    err = _bounds(draft, ti)
    if err:
        return err
    name = (name or "").strip()
    if len(name) < 2:
        return "Слишком короткое название."
    draft["templates"][ti]["name"] = name[:128]
    return None


def delete_template(draft: dict[str, Any], ti: int) -> str | None:
    err = _bounds(draft, ti)
    if err:
        return err
    key = draft["templates"][ti].get("key")
    draft["templates"].pop(ti)
    for k, val in list(draft["schedule"].items()):
        if val == key:
            draft["schedule"][k] = None
    return None


def add_exercise(
    draft: dict[str, Any],
    ti: int,
    name: str,
    sets: int,
    rmin: int,
    rmax: int,
    step: float,
    *,
    machine_name: str | None = None,
    muscle_groups: str | None = None,
    superset_pair_key: str | None = None,
    bodyweight: bool = False,
) -> str | None:
    err = _bounds(draft, ti)
    if err:
        return err
    name = (name or "").strip()
    if len(name) < 2:
        return "Слишком короткое название."
    exercises = draft["templates"][ti].setdefault("exercises", [])
    exercises.append(
        {
            "key": new_key("ex"),
            "live_id": None,
            "name": name[:128],
            "machine_name": (machine_name or None),
            "muscle_groups": muscle_groups,
            "superset_pair_key": superset_pair_key,
            "bodyweight": bool(bodyweight),
            "position": len(exercises),
            "target_sets": int(sets),
            "target_reps_min": int(rmin),
            "target_reps_max": int(rmax),
            "weight_step": float(step),
        }
    )
    return None


def rename_exercise(draft: dict[str, Any], ti: int, ei: int, name: str) -> str | None:
    err = _bounds(draft, ti, ei)
    if err:
        return err
    name = (name or "").strip()
    if len(name) < 2:
        return "Слишком короткое название."
    draft["templates"][ti]["exercises"][ei]["name"] = name[:128]
    return None


def delete_exercise(draft: dict[str, Any], ti: int, ei: int) -> str | None:
    err = _bounds(draft, ti, ei)
    if err:
        return err
    draft["templates"][ti]["exercises"].pop(ei)
    for i, ex in enumerate(draft["templates"][ti]["exercises"]):
        ex["position"] = i
    return None


def set_targets(
    draft: dict[str, Any],
    ti: int,
    ei: int,
    sets: int,
    rmin: int,
    rmax: int,
    step: float,
) -> str | None:
    err = _bounds(draft, ti, ei)
    if err:
        return err
    ex = draft["templates"][ti]["exercises"][ei]
    ex["target_sets"] = int(sets)
    ex["target_reps_min"] = int(rmin)
    ex["target_reps_max"] = int(rmax)
    ex["weight_step"] = float(step)
    return None


def set_day(draft: dict[str, Any], weekday: int, ti: int | None) -> str | None:
    if not (0 <= weekday <= 6):
        return "Нет такого дня."
    if ti is None:
        draft["schedule"][str(weekday)] = None
        return None
    err = _bounds(draft, ti)
    if err:
        return err
    draft["schedule"][str(weekday)] = draft["templates"][ti].get("key")
    return None


def parse_targets(text: str, *, default_step: float | None = None) -> tuple[int, int, int, float] | None:
    parts = (text or "").replace(",", ".").split()
    try:
        sets = int(parts[0])
        rmin = int(parts[1])
        rmax = int(parts[2]) if len(parts) > 2 else rmin
        if len(parts) > 3:
            step = float(parts[3])
        elif default_step is not None:
            step = float(default_step)
        else:
            step = 2.5
        if not (1 <= sets <= 20 and 1 <= rmin <= rmax <= 100 and 0 < step <= 100):
            return None
        return sets, rmin, rmax, step
    except (ValueError, IndexError):
        return None


def _same_targets(a: TemplateExercise, spec: dict[str, Any]) -> bool:
    return not _targets_changed(
        {
            "target_sets": a.target_sets,
            "target_reps_min": a.target_reps_min,
            "target_reps_max": a.target_reps_max,
            "weight_step": a.weight_step,
        },
        spec,
    )


async def _sync_exercises(
    session: AsyncSession,
    tpl: WorkoutTemplate,
    specs: list[dict[str, Any]],
    *,
    actor_user_id: int | None,
    crew_id: int,
) -> None:
    live = {ex.id: ex for ex in list(tpl.exercises)}
    seen: set[int] = set()
    for i, spec in enumerate(specs):
        lid = spec.get("live_id")
        ex = live.get(int(lid)) if lid else None
        if ex is None or ex.template_id != tpl.id:
            ex = TemplateExercise(
                template_id=tpl.id,
                name=str(spec.get("name") or "Упражнение")[:128],
                machine_name=spec.get("machine_name"),
                muscle_groups=spec.get("muscle_groups"),
                superset_pair_key=spec.get("superset_pair_key"),
                bodyweight=bool(spec.get("bodyweight")),
                position=i,
                target_sets=int(spec.get("target_sets") or 3),
                target_reps_min=int(spec.get("target_reps_min") or 8),
                target_reps_max=int(spec.get("target_reps_max") or 12),
                weight_step=float(spec.get("weight_step") or 2.5),
            )
            session.add(ex)
            await session.flush()
            await log_program_change(
                session,
                action="ex.add",
                actor_user_id=actor_user_id,
                exercise_name=ex.name,
                template_name=tpl.name,
                exercise_id=ex.id,
                template_id=tpl.id,
                detail=sets_label(spec),
                crew_id=crew_id,
            )
            continue
        seen.add(ex.id)
        new_name = str(spec.get("name") or ex.name)[:128]
        if ex.name != new_name:
            old_name = ex.name
            ex.name = new_name
            await log_program_change(
                session,
                action="ex.rename",
                actor_user_id=actor_user_id,
                exercise_name=new_name,
                template_name=tpl.name,
                exercise_id=ex.id,
                template_id=tpl.id,
                detail=f"{old_name} → {new_name}",
                crew_id=crew_id,
            )
        if not _same_targets(ex, spec):
            before = sets_label(
                {
                    "target_sets": ex.target_sets,
                    "target_reps_min": ex.target_reps_min,
                    "target_reps_max": ex.target_reps_max,
                    "weight_step": ex.weight_step,
                }
            )
            ex.target_sets = int(spec.get("target_sets") or 3)
            ex.target_reps_min = int(spec.get("target_reps_min") or 8)
            ex.target_reps_max = int(spec.get("target_reps_max") or 12)
            ex.weight_step = float(spec.get("weight_step") or 2.5)
            await log_program_change(
                session,
                action="ex.targets",
                actor_user_id=actor_user_id,
                exercise_name=ex.name,
                template_name=tpl.name,
                exercise_id=ex.id,
                template_id=tpl.id,
                detail=f"{before} → {sets_label(spec)}",
                crew_id=crew_id,
            )
        if int(ex.position or 0) != i:
            old_pos = int(ex.position or 0)
            ex.position = i
            await log_program_change(
                session,
                action="ex.reorder",
                actor_user_id=actor_user_id,
                exercise_name=ex.name,
                template_name=tpl.name,
                exercise_id=ex.id,
                template_id=tpl.id,
                detail=f"поз. {old_pos + 1}→{i + 1}",
                crew_id=crew_id,
            )
        else:
            ex.position = i
        ex.machine_name = spec.get("machine_name")
        ex.muscle_groups = spec.get("muscle_groups")
        ex.superset_pair_key = spec.get("superset_pair_key")
        ex.bodyweight = bool(spec.get("bodyweight"))
    for lid, ex in live.items():
        if lid in seen:
            continue
        await log_program_change(
            session,
            action="ex.remove",
            actor_user_id=actor_user_id,
            exercise_name=ex.name,
            template_name=tpl.name,
            exercise_id=ex.id,
            template_id=tpl.id,
            crew_id=crew_id,
        )
        await session.delete(ex)


async def apply_draft(session: AsyncSession, proposal: Any, actor_user_id: int | None) -> None:
    """Replace the crew's live program with the draft. Caller commits."""
    draft = parse_draft(proposal.draft_json)
    crew_id = int(proposal.crew_id)
    live_rows = (
        await session.execute(
            select(WorkoutTemplate)
            .where(WorkoutTemplate.crew_id == crew_id)
            .options(selectinload(WorkoutTemplate.exercises))
        )
    ).scalars().all()
    by_id = {t.id: t for t in live_rows}
    old_days = (
        await session.execute(select(ScheduleDay).where(ScheduleDay.crew_id == crew_id))
    ).scalars().all()
    old_sched: dict[int, tuple[int, str]] = {}
    for day in old_days:
        tpl = by_id.get(day.template_id)
        old_sched[int(day.weekday)] = (day.template_id, tpl.name if tpl else "?")

    key_to_row: dict[str, WorkoutTemplate] = {}
    kept: set[int] = set()
    for spec in draft["templates"]:
        live_id = spec.get("live_id")
        row = by_id.get(int(live_id)) if live_id else None
        if row is None or row.crew_id != crew_id:
            name = str(spec.get("name") or "Шаблон")[:128]
            row = WorkoutTemplate(
                name=name,
                hashtag=str(spec.get("hashtag") or hashtag_from_name(name))[:64],
                crew_id=crew_id,
            )
            session.add(row)
            await session.flush()
            await log_program_change(
                session,
                action="tpl.create",
                actor_user_id=actor_user_id,
                template_name=row.name,
                template_id=row.id,
                detail=f"#{row.hashtag}",
                crew_id=crew_id,
            )
        else:
            new_name = str(spec.get("name") or row.name)[:128]
            if row.name != new_name:
                old_name = row.name
                row.name = new_name
                await log_program_change(
                    session,
                    action="tpl.rename",
                    actor_user_id=actor_user_id,
                    template_name=new_name,
                    template_id=row.id,
                    detail=f"{old_name} → {new_name}",
                    crew_id=crew_id,
                )
        kept.add(row.id)
        key_to_row[str(spec.get("key"))] = row
        await _sync_exercises(
            session,
            row,
            list(spec.get("exercises") or []),
            actor_user_id=actor_user_id,
            crew_id=crew_id,
        )

    await session.execute(sa_delete(ScheduleDay).where(ScheduleDay.crew_id == crew_id))
    for tid, row in list(by_id.items()):
        if tid in kept:
            continue
        for ex in list(row.exercises):
            await log_program_change(
                session,
                action="ex.remove",
                actor_user_id=actor_user_id,
                exercise_name=ex.name,
                template_name=row.name,
                exercise_id=ex.id,
                template_id=row.id,
                crew_id=crew_id,
            )
        await log_program_change(
            session,
            action="tpl.delete",
            actor_user_id=actor_user_id,
            template_name=row.name,
            template_id=row.id,
            detail=f"#{row.hashtag}",
            crew_id=crew_id,
        )
        await session.delete(row)
    await session.flush()

    for wd in range(7):
        key = (draft.get("schedule") or {}).get(str(wd))
        new_row = key_to_row.get(key) if key else None
        old = old_sched.get(wd)
        old_name = old[1] if old else "rest"
        old_id = old[0] if old else None
        if new_row is None:
            if old is not None:
                await log_program_change(
                    session,
                    action="sched.clear",
                    actor_user_id=actor_user_id,
                    template_name=old_name,
                    template_id=old_id,
                    weekday=wd,
                    detail=f"{WEEKDAY_FULL[wd]}: {old_name} → rest",
                    crew_id=crew_id,
                )
            continue
        session.add(ScheduleDay(weekday=wd, template_id=new_row.id, crew_id=crew_id))
        if old_id != new_row.id:
            await log_program_change(
                session,
                action="sched.set",
                actor_user_id=actor_user_id,
                template_name=new_row.name,
                template_id=new_row.id,
                weekday=wd,
                detail=f"{WEEKDAY_FULL[wd]}: {old_name} → {new_row.name}",
                crew_id=crew_id,
            )

    try:
        stored = json.loads(proposal.diff_json or "{}")
        summary_lines = stored.get("lines") or []
    except json.JSONDecodeError:
        summary_lines = []
    detail = f"предложение #{proposal.id}"
    if summary_lines:
        detail = (detail + ": " + "; ".join(str(x) for x in summary_lines))[:2000]
    await log_program_change(
        session,
        action="proposal.approved",
        actor_user_id=actor_user_id,
        detail=detail,
        crew_id=crew_id,
    )
