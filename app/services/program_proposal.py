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
    UserExerciseState,
    UserExerciseWeekPlan,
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
    from app.services.rotation import normalize_mode, reminder_json_value

    out: dict[str, Any] = {"templates": templates, "schedule": sched}
    if "schedule_mode" in data:
        out["schedule_mode"] = normalize_mode(data.get("schedule_mode"))
    if "reminder_weekdays" in data:
        out["reminder_weekdays"] = reminder_json_value(data.get("reminder_weekdays"))
    return out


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
        "bodyweight": bool(ex.bodyweight) and not bool(getattr(ex, "timed", False)),
        "timed": bool(getattr(ex, "timed", False)),
        "position": int(ex.position or 0),
        "target_sets": int(ex.target_sets or 3),
        "target_reps_min": int(ex.target_reps_min or 8),
        "target_reps_max": int(ex.target_reps_max or 12),
        "weight_step": float(ex.weight_step or 2.5),
    }


async def snapshot_live(session: AsyncSession, crew_id: int) -> dict[str, Any]:
    templates = list(
        (
            await session.execute(
                select(WorkoutTemplate)
                .where(WorkoutTemplate.crew_id == crew_id)
                .options(selectinload(WorkoutTemplate.exercises))
                .order_by(WorkoutTemplate.id)
            )
        )
        .scalars()
        .all()
    )
    from app.services.rotation import (
        MODE_WEEKDAYS,
        json_from_column,
        normalize_mode,
    )

    crew = await session.get(Crew, crew_id)
    mode = normalize_mode(getattr(crew, "schedule_mode", None) if crew else None)
    templates.sort(
        key=lambda t: (
            t.rotation_position is None,
            t.rotation_position if t.rotation_position is not None else 0,
            t.id,
        )
    )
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
    payload: dict[str, Any] = {
        "templates": draft_templates,
        "schedule": sched,
        "schedule_mode": mode,
    }
    if crew is not None and mode != MODE_WEEKDAYS:
        payload["reminder_weekdays"] = json_from_column(
            getattr(crew, "reminder_weekdays", None)
        )
    elif crew is not None and getattr(crew, "reminder_weekdays", None) not in (None, ""):
        payload["reminder_weekdays"] = json_from_column(crew.reminder_weekdays)
    return payload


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
        .order_by(ProgramProposal.id.desc())
        .limit(1)
    )
    return (await session.execute(q)).scalar_one_or_none()


async def cancel_open_proposals(
    session: AsyncSession,
    crew_id: int,
    *,
    bot: Any | None = None,
    reason: str = "Заменено новым черновиком.",
    except_ids: set[int] | frozenset[int] | None = None,
) -> list[int]:
    """Cancel draft/voting proposals for crew; optionally disable old vote messages."""
    from app.db.models import ProgramProposal

    skip = except_ids or frozenset()
    rows = list(
        (
            await session.execute(
                select(ProgramProposal).where(
                    ProgramProposal.crew_id == crew_id,
                    ProgramProposal.status.in_(OPEN_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )
    now = datetime.now(timezone.utc)
    cancelled: list[int] = []
    for row in rows:
        if int(row.id) in skip:
            continue
        row.status = "cancelled"
        row.closed_at = now
        touch(row)
        cancelled.append(int(row.id))
        if (
            bot is not None
            and row.group_chat_id is not None
            and row.group_message_id is not None
        ):
            try:
                blurb = (row.blurb or "").strip()
                text = (
                    f"{blurb}\n\n—\n{reason}" if blurb else reason
                )
                await bot.edit_message_text(
                    text,
                    chat_id=row.group_chat_id,
                    message_id=row.group_message_id,
                    reply_markup=None,
                    parse_mode="HTML",
                )
            except Exception:
                logger.debug(
                    "cancel proposal message edit failed id=%s",
                    row.id,
                    exc_info=True,
                )
    return cancelled


async def load_proposal_votes(
    session: AsyncSession, proposal_id: int
) -> dict[int, str]:
    """Return user_id → yes|no|yes_stale."""
    from app.db.models import ProgramProposalVote

    rows = (
        await session.execute(
            select(ProgramProposalVote).where(
                ProgramProposalVote.proposal_id == proposal_id
            )
        )
    ).scalars().all()
    out: dict[int, str] = {}
    for r in rows:
        uid = int(r.user_id)
        vote = str(r.vote)
        if vote == "yes" and bool(getattr(r, "stale", False)):
            out[uid] = "yes_stale"
        else:
            out[uid] = vote
    return out


async def mark_votes_stale_on_amend(
    session: AsyncSession, proposal_id: int
) -> dict[str, int]:
    """Policy B: keep «Да» as stale (must reconfirm); drop «Нет»."""
    from app.db.models import ProgramProposalVote

    rows = list(
        (
            await session.execute(
                select(ProgramProposalVote).where(
                    ProgramProposalVote.proposal_id == proposal_id
                )
            )
        )
        .scalars()
        .all()
    )
    stale_n = 0
    cleared_no = 0
    for r in rows:
        if r.vote == "no":
            await session.delete(r)
            cleared_no += 1
        elif r.vote == "yes":
            r.stale = True
            stale_n += 1
    return {"stale": stale_n, "cleared_no": cleared_no}


def voters_from_members(members: list[CrewMember]) -> list[dict[str, Any]]:
    return [
        {"id": m.user.id, "name": m.user.display_name}
        for m in members
        if m.user is not None
    ]


UPDATE_NOTE = (
    "_Пакет обновлён — прошлые «Да» нужно подтвердить, «Нет» сброшены._"
)


def compact_program(data: dict[str, Any]) -> dict[str, Any]:
    """Short program view for tool results (keys + names + targets)."""
    days: list[dict[str, Any]] = []
    name_by_key: dict[str, str] = {}
    for t in data.get("templates") or []:
        key = str(t.get("key") or "")
        name = str(t.get("name") or "день")
        if key:
            name_by_key[key] = name
        exs = []
        for ex in t.get("exercises") or []:
            row = {
                "ex_key": ex.get("key"),
                "name": ex.get("name"),
                "sets": sets_label(ex),
            }
            ss = (ex.get("superset_pair_key") or "").strip()
            if ss:
                row["superset"] = ss
            exs.append(row)
        days.append({"day_key": key, "name": name, "exercises": exs})
    sched: dict[str, str | None] = {}
    raw_sched = data.get("schedule") or empty_schedule()
    for i in range(7):
        k = str(i)
        tkey = raw_sched.get(k)
        sched[WEEKDAY_SHORT[i]] = name_by_key.get(tkey) if tkey else None
    from app.services.rotation import MODE_ROTATION, normalize_mode

    mode = normalize_mode(data.get("schedule_mode"))
    out: dict[str, Any] = {"days": days, "schedule": sched, "schedule_mode": mode}
    if mode == MODE_ROTATION:
        out["rotation"] = [d["name"] for d in days]
        out["pointer"] = "per_user"
        out["rotation_note"] = (
            "Дни идут по кругу и не привязаны к дню недели. "
            "Следующий день у каждого атлета свой: после его последней "
            "начатой или завершённой тренировки, с переходом к первому дню."
        )
        if "reminder_weekdays" in data and data.get("reminder_weekdays") is not None:
            labels = []
            for day in data.get("reminder_weekdays") or []:
                try:
                    labels.append(WEEKDAY_SHORT[int(day)])
                except (TypeError, ValueError, IndexError):
                    continue
            out["reminder_weekdays"] = labels
            out["schedule_role"] = "reminders"
        else:
            out["reminder_weekdays"] = "каждый день"
            out["schedule_role"] = "reminders"
    return out


def rebase_draft(
    seed: dict[str, Any],
    agent: dict[str, Any],
    current: dict[str, Any],
) -> dict[str, Any]:
    """Apply agent's edits (seed→agent) onto concurrent current proposal draft."""
    import copy

    def _norm(obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)

    result = copy.deepcopy(current)
    seed_tpls = {t.get("key"): t for t in (seed.get("templates") or []) if t.get("key")}
    agent_tpls = {t.get("key"): t for t in (agent.get("templates") or []) if t.get("key")}
    # Drop templates agent removed (were in seed, gone in agent)
    result["templates"] = [
        t
        for t in (result.get("templates") or [])
        if not (
            t.get("key") in seed_tpls
            and t.get("key") not in agent_tpls
        )
    ]
    cur_keys = {t.get("key") for t in result["templates"]}
    for key, atpl in agent_tpls.items():
        stpl = seed_tpls.get(key)
        changed = stpl is None or _norm(stpl) != _norm(atpl)
        if not changed:
            continue
        if key in cur_keys:
            for i, t in enumerate(result["templates"]):
                if t.get("key") == key:
                    result["templates"][i] = copy.deepcopy(atpl)
                    break
        else:
            result["templates"].append(copy.deepcopy(atpl))
            cur_keys.add(key)
    seed_sched = seed.get("schedule") or empty_schedule()
    agent_sched = agent.get("schedule") or empty_schedule()
    cur_sched = result.setdefault("schedule", empty_schedule())
    for i in range(7):
        k = str(i)
        if agent_sched.get(k) != seed_sched.get(k):
            cur_sched[k] = agent_sched.get(k)
    from app.services.rotation import rebase_schedule_fields

    rebase_schedule_fields(seed, agent, result)
    return result


async def refresh_voting_message(
    bot: Any,
    proposal: Any,
    *,
    votes: dict[int, str],
    note: str | None = None,
) -> None:
    """Edit the group vote message in place; keep keyboard when no closing footer."""
    if proposal.group_chat_id is None or proposal.group_message_id is None:
        return
    from app.handlers.proposal import _voters, render_post
    from app.keyboards import proposal_vote_kb

    voters = _voters(proposal.voter_ids_json)
    blurb = (proposal.blurb or "").strip()
    if note:
        blurb = f"{blurb}\n\n{note}" if blurb else note
    text = render_post(blurb, voters, votes)
    try:
        await bot.edit_message_text(
            text,
            chat_id=proposal.group_chat_id,
            message_id=proposal.group_message_id,
            reply_markup=proposal_vote_kb(proposal.id),
            parse_mode="HTML",
        )
    except Exception:
        logger.debug(
            "refresh voting message failed id=%s",
            getattr(proposal, "id", None),
            exc_info=True,
        )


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

    from app.services.rotation import diff_schedule_changes

    for line, row in diff_schedule_changes(live, draft):
        structured["schedule"].append(row)
        lines.append(line)

    structured["lines"] = lines
    return structured


def diff_is_empty(diff: dict[str, Any]) -> bool:
    return not bool(diff.get("lines"))


def fallback_blurb(crew_name: str, diff: dict[str, Any]) -> str:
    from app.services.program_diff_format import format_vote_blurb

    # Markdown markers — render_post → coach_html turns them into Telegram HTML
    return format_vote_blurb(crew_name, diff, html=False)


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
    timed: bool = False,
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
            "bodyweight": bool(bodyweight) and not bool(timed),
            "timed": bool(timed),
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


async def _purge_exercise_children(
    session: AsyncSession, exercise_ids: list[int]
) -> None:
    """Drop non-null FK children before deleting exercises (SQLite ORM SET NULL bug)."""
    ids = [int(x) for x in exercise_ids if x]
    if not ids:
        return
    await session.execute(
        sa_delete(UserExerciseState).where(UserExerciseState.exercise_id.in_(ids))
    )
    await session.execute(
        sa_delete(UserExerciseWeekPlan).where(
            UserExerciseWeekPlan.exercise_id.in_(ids)
        )
    )
    await session.flush()


_EX_META_FIELDS = ("machine_name", "muscle_groups", "superset_pair_key", "bodyweight", "timed")
_EX_BOOL_FIELDS = frozenset({"bodyweight", "timed"})
_EX_TARGET_FIELDS = ("target_sets", "target_reps_min", "target_reps_max", "weight_step")


def _norm_field(field: str, value: Any) -> Any:
    if field in _EX_BOOL_FIELDS:
        return bool(value)
    if field in _EX_TARGET_FIELDS:
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return value
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _draft_changed(
    spec: dict[str, Any], base_ex: dict[str, Any] | None, fields: tuple[str, ...]
) -> bool:
    """True if the draft edited any of `fields` vs the snapshot it was opened from."""
    if base_ex is None:
        return True
    return any(
        _norm_field(f, spec.get(f)) != _norm_field(f, base_ex.get(f)) for f in fields
    )


def _base_exercises_by_live_id(base: dict[str, Any] | None) -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    for tpl in (base or {}).get("templates") or []:
        for ex in tpl.get("exercises") or []:
            lid = ex.get("live_id")
            if lid:
                try:
                    out[int(lid)] = ex
                except (TypeError, ValueError):
                    continue
    return out


async def _sync_exercises(
    session: AsyncSession,
    tpl: WorkoutTemplate,
    specs: list[dict[str, Any]],
    *,
    actor_user_id: int | None,
    crew_id: int,
    base_by_live: dict[int, dict[str, Any]] | None = None,
) -> None:
    # Avoid async lazy-load during flush (MissingGreenlet on fresh templates)
    if "exercises" not in tpl.__dict__:
        await session.refresh(tpl, attribute_names=["exercises"])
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
                bodyweight=bool(spec.get("bodyweight")) and not bool(spec.get("timed")),
                timed=bool(spec.get("timed")),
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
        base_ex = (base_by_live or {}).get(int(ex.id))
        new_name = str(spec.get("name") or ex.name)[:128]
        if base_ex is not None and not _draft_changed(spec, base_ex, ("name",)):
            new_name = ex.name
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
        targets_edited = _draft_changed(spec, base_ex, _EX_TARGET_FIELDS)
        if targets_edited and not _same_targets(ex, spec):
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
        for field in _EX_META_FIELDS:
            # Drafts opened before the timed flag omit the key. Leaving it
            # out must not turn a hold back into reps.
            if field == "timed" and "timed" not in spec:
                continue
            if not _draft_changed(spec, base_ex, (field,)):
                continue
            value = spec.get(field)
            if field in _EX_BOOL_FIELDS:
                setattr(ex, field, bool(value))
            else:
                setattr(ex, field, value)
        if bool(getattr(ex, "timed", False)):
            ex.bodyweight = False
    removed = [ex for lid, ex in live.items() if lid not in seen]
    if removed:
        await _purge_exercise_children(session, [ex.id for ex in removed])
    for ex in removed:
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


async def apply_draft_dict(
    session: AsyncSession,
    crew_id: int,
    draft: dict[str, Any],
    actor_user_id: int | None,
    *,
    detail: str | None = None,
    upsert_custom_archive: bool = True,
    base: dict[str, Any] | None = None,
) -> None:
    """Replace the crew's live program with the draft dict. Caller commits.

    With `base` (snapshot the draft was opened from), exercise fields the draft
    did not edit keep their current live values instead of the stale snapshot.
    """
    base_by_live = _base_exercises_by_live_id(base) if base else None
    draft = parse_draft(dump_draft(draft) if isinstance(draft, dict) else (draft or "{}"))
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

    if upsert_custom_archive and actor_user_id is not None:
        from app.services.archive import upsert_archive_for_actor

        for tpl_spec in draft.get("templates") or []:
            for ex in tpl_spec.get("exercises") or []:
                if not ex.get("custom"):
                    continue
                try:
                    await upsert_archive_for_actor(
                        session,
                        str(ex.get("name") or "Упражнение"),
                        actor_user_id=actor_user_id,
                        is_superadmin=False,
                        machine_name=ex.get("machine_name"),
                        muscle_groups=ex.get("muscle_groups"),
                        bodyweight=bool(ex.get("bodyweight")) and not bool(ex.get("timed")),
                        timed=bool(ex.get("timed")),
                        overwrite_timed="timed" in ex,
                        target_sets=int(ex.get("target_sets") or 3),
                        target_reps_min=int(ex.get("target_reps_min") or 8),
                        target_reps_max=int(ex.get("target_reps_max") or 12),
                        weight_step=float(ex.get("weight_step") or 2.5),
                    )
                except Exception:
                    logger.debug("custom archive upsert skipped", exc_info=True)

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
            base_by_live=base_by_live,
        )

    await session.execute(sa_delete(ScheduleDay).where(ScheduleDay.crew_id == crew_id))
    for tid, row in list(by_id.items()):
        if tid in kept:
            continue
        doomed = list(row.exercises)
        if doomed:
            await _purge_exercise_children(session, [ex.id for ex in doomed])
        for ex in doomed:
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

    from app.services.rotation import apply_schedule_fields

    await apply_schedule_fields(
        session,
        crew_id,
        draft,
        key_to_row,
        actor_user_id=actor_user_id,
    )

    log_detail = (detail or "agent.apply")[:2000]
    action = (
        "proposal.approved"
        if detail and "предложение" in detail
        else "agent.apply"
    )
    await log_program_change(
        session,
        action=action,
        actor_user_id=actor_user_id,
        detail=log_detail,
        crew_id=crew_id,
    )


async def apply_draft(session: AsyncSession, proposal: Any, actor_user_id: int | None) -> None:
    """Replace the crew's live program with the proposal draft. Caller commits."""
    draft = parse_draft(proposal.draft_json)
    try:
        stored = json.loads(proposal.diff_json or "{}")
        summary_lines = stored.get("lines") or []
    except json.JSONDecodeError:
        summary_lines = []
    detail = f"предложение #{proposal.id}"
    if summary_lines:
        detail = (detail + ": " + "; ".join(str(x) for x in summary_lines))[:2000]
    await apply_draft_dict(
        session,
        int(proposal.crew_id),
        draft,
        actor_user_id,
        detail=detail,
        upsert_custom_archive=False,
    )


async def force_close_proposal(
    session: AsyncSession,
    proposal_id: int,
    *,
    accept: bool,
    actor_user_id: int,
    admin_label: str = "админ",
) -> dict[str, Any]:
    """Admin force: accept+apply or reject a voting proposal. Caller commits."""
    from sqlalchemy import text

    from app import ui_copy as ui
    from app.db.models import ProgramProposal, ProgramProposalVote

    await session.execute(
        text(
            "UPDATE program_proposals SET status='closing' "
            "WHERE id=:id AND status='voting'"
        ),
        {"id": int(proposal_id)},
    )
    proposal = (
        await session.execute(
            select(ProgramProposal)
            .where(ProgramProposal.id == int(proposal_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if proposal is None or proposal.status != "closing":
        return {"ok": False, "error": "Голосование не активно или уже закрыто."}

    vote_rows = list(
        (
            await session.execute(
                select(ProgramProposalVote).where(
                    ProgramProposalVote.proposal_id == int(proposal_id)
                )
            )
        )
        .scalars()
        .all()
    )
    votes = await load_proposal_votes(session, int(proposal_id))
    label = (admin_label or "админ").strip() or "админ"
    now = datetime.now(timezone.utc)
    if accept:
        await apply_draft(session, proposal, actor_user_id)
        proposal.status = "accepted"
        proposal.closed_at = now
        touch(proposal)
        footer = ui.b(f"Принято админом ({ui.esc(label)}) — программу обновили.")
    else:
        proposal.status = "rejected"
        proposal.closed_at = now
        touch(proposal)
        footer = ui.b(
            f"Отклонено админом ({ui.esc(label)}). Живая программа без изменений."
        )
    return {
        "ok": True,
        "status": proposal.status,
        "proposal_id": int(proposal.id),
        "crew_id": int(proposal.crew_id),
        "footer": footer,
        "votes": votes,
        "vote_n": len(vote_rows),
        "group_chat_id": proposal.group_chat_id,
        "group_message_id": proposal.group_message_id,
        "blurb": proposal.blurb,
        "voter_ids_json": proposal.voter_ids_json,
    }


async def cancel_proposal_id(
    session: AsyncSession,
    proposal_id: int,
    *,
    reason: str = "Снято админом.",
) -> dict[str, Any]:
    """Cancel one open draft/voting proposal without applying. Caller commits."""
    from app.db.models import ProgramProposal

    proposal = await session.get(ProgramProposal, int(proposal_id))
    if proposal is None:
        return {"ok": False, "error": "Предложение не найдено."}
    if proposal.status not in OPEN_STATUSES:
        return {"ok": False, "error": f"Статус уже «{proposal.status}»."}
    proposal.status = "cancelled"
    proposal.closed_at = datetime.now(timezone.utc)
    touch(proposal)
    return {
        "ok": True,
        "proposal_id": int(proposal.id),
        "crew_id": int(proposal.crew_id),
        "reason": reason,
        "group_chat_id": proposal.group_chat_id,
        "group_message_id": proposal.group_message_id,
        "blurb": proposal.blurb,
    }
