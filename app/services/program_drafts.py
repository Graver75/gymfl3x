"""Named program variants and a group choice vote.

A draft is a full program (same JSON as a proposal) that does not touch the
live crew program until someone applies it or a choice vote picks it.

Choice vote rules, aligned with the existing yes/no vote:
- The roster is frozen at launch: every crew member must vote.
- Each person picks exactly one option (they may change it until the vote closes).
- As soon as everyone has voted and one option is strictly ahead, it wins.
- Deadline is 48 hours. If the deadline passes before the whole roster has voted,
  the vote expires and the live program stays. A partial vote never applies.
- A tie (everyone voted, no unique leader) stays open so people can switch.
  If the deadline hits during a tie, the vote closes and the program stays.
- The winner replaces the live program. The previous program is saved as an
  archived draft (source=history) so it can be viewed and copied later.
- «Оставить текущую» is an option that wins without rewriting the program.

The admin yes/no toggle does not gate this vote. That toggle is for a single
change proposal. A choice between variants always uses the roster rules above.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import ui_copy as ui
from app.db.models import (
    Crew,
    CrewKind,
    ProgramChoiceBallot,
    ProgramChoiceVote,
    ProgramDraft,
    User,
)
from app.services.program_changelog import log_program_change
from app.services.program_proposal import (
    WEEKDAY_SHORT,
    apply_draft_dict,
    crew_member_rows,
    dump_draft,
    empty_schedule,
    hashtag_from_name,
    new_key,
    parse_draft,
    snapshot_live,
    template_name,
    voters_from_members,
)

logger = logging.getLogger("gymflex.drafts")

KEEP_KEY = "keep"
CHOICE_VOTE_HOURS = 48
CHOICE_REMINDER_HOURS = 24

OPEN_DRAFT = "open"
SOURCE_MANUAL = "manual"
SOURCE_COACH = "coach"
SOURCE_HISTORY = "history"

_WEEKDAY_INDEX = {
    "0": 0,
    "1": 1,
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "пн": 0,
    "вт": 1,
    "ср": 2,
    "чт": 3,
    "пт": 4,
    "сб": 5,
    "вс": 6,
    "понедельник": 0,
    "вторник": 1,
    "среда": 2,
    "четверг": 3,
    "пятница": 4,
    "суббота": 5,
    "воскресенье": 6,
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}

_SOURCE_RU = {
    SOURCE_MANUAL: "вручную",
    SOURCE_COACH: "тренер",
    SOURCE_HISTORY: "история",
}

_STATUS_RU = {
    "open": "открыт",
    "applied": "выбран",
    "archived": "в истории",
    "deleted": "удалён",
    "closing": "закрывается",
    "expired": "срок вышел",
    "tied": "ничья",
    "cancelled": "снят",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _kind_value(kind: object) -> str:
    return str(getattr(kind, "value", kind) or "")


def source_label(source: str | None) -> str:
    return _SOURCE_RU.get(str(source or ""), str(source or ""))


def status_label(status: str | None) -> str:
    return _STATUS_RU.get(str(status or ""), str(status or ""))


def user_can_edit(draft: ProgramDraft, user: User) -> bool:
    if draft.status != OPEN_DRAFT:
        return False
    if getattr(user, "is_admin", False):
        return True
    return draft.author_user_id is not None and int(draft.author_user_id) == int(user.id)


def detach_live_ids(data: dict[str, Any]) -> dict[str, Any]:
    """Copy a program dict so apply on another crew creates new rows."""
    out = parse_draft(dump_draft(data))
    for tpl in out["templates"]:
        tpl["live_id"] = None
        for ex in tpl.get("exercises") or []:
            if isinstance(ex, dict):
                ex["live_id"] = None
    return out


def _weekday_index(raw: object) -> int | None:
    key = str(raw or "").strip().casefold()
    if not key:
        return None
    return _WEEKDAY_INDEX.get(key)


def normalize_coach_program(raw: Any) -> dict[str, Any]:
    """Turn a coach tool payload into the draft JSON used everywhere else."""
    if not isinstance(raw, dict):
        raise ValueError("program должен быть объектом с templates и schedule.")
    body = raw.get("program") if isinstance(raw.get("program"), dict) else raw
    incoming = body.get("templates")
    if incoming is None:
        incoming = body.get("days")
    if not isinstance(incoming, list):
        raise ValueError("Нужен список templates (дни и упражнения).")
    templates: list[dict[str, Any]] = []
    name_to_key: dict[str, str] = {}
    for spec in incoming:
        if not isinstance(spec, dict):
            continue
        name = str(spec.get("name") or spec.get("title") or "").strip()
        if len(name) < 2:
            continue
        key = str(spec.get("key") or "").strip() or new_key("day")
        name_to_key[name.casefold()] = key
        exercises: list[dict[str, Any]] = []
        for ex in spec.get("exercises") or []:
            if not isinstance(ex, dict):
                continue
            ename = str(ex.get("name") or "").strip()
            if len(ename) < 2:
                continue
            try:
                sets = int(ex.get("target_sets") or ex.get("sets") or 3)
                rmin = int(
                    ex.get("target_reps_min")
                    or ex.get("reps_min")
                    or ex.get("reps")
                    or 8
                )
                rmax = int(ex.get("target_reps_max") or ex.get("reps_max") or rmin)
                step = float(ex.get("weight_step") or ex.get("step") or 2.5)
            except (TypeError, ValueError):
                sets, rmin, rmax, step = 3, 8, 12, 2.5
            if rmax < rmin:
                rmax = rmin
            ss = ex.get("superset_pair_key") or ex.get("superset")
            exercises.append(
                {
                    "key": str(ex.get("key") or "").strip() or new_key("ex"),
                    "live_id": None,
                    "name": ename[:128],
                    "machine_name": ex.get("machine_name") or None,
                    "muscle_groups": ex.get("muscle_groups"),
                    "superset_pair_key": (str(ss).strip() if ss else None) or None,
                    "bodyweight": bool(ex.get("bodyweight")),
                    "position": len(exercises),
                    "target_sets": sets,
                    "target_reps_min": rmin,
                    "target_reps_max": rmax,
                    "weight_step": step,
                }
            )
        templates.append(
            {
                "key": key,
                "live_id": None,
                "name": name[:128],
                "hashtag": str(spec.get("hashtag") or hashtag_from_name(name))[:64],
                "exercises": exercises,
            }
        )
    known = {t["key"] for t in templates}
    rotation = body.get("rotation") or body.get("day_order")
    if isinstance(rotation, list) and rotation and templates:
        by_key = {t["key"]: t for t in templates}
        by_name = {str(t["name"]).casefold(): t for t in templates}
        ordered: list[dict[str, Any]] = []
        used: set[str] = set()
        for item in rotation:
            token = str(item or "").strip()
            if not token:
                continue
            tpl = by_key.get(token) or by_name.get(token.casefold())
            if tpl is None or tpl["key"] in used:
                continue
            ordered.append(tpl)
            used.add(tpl["key"])
        for tpl in templates:
            if tpl["key"] not in used:
                ordered.append(tpl)
        templates = ordered
    sched = empty_schedule()
    raw_sched = body.get("schedule") or {}
    if isinstance(raw_sched, list):
        mapped: dict[str, Any] = {}
        for item in raw_sched:
            if not isinstance(item, dict):
                continue
            day = item.get("weekday") if item.get("weekday") is not None else item.get("day")
            mapped[str(day)] = item.get("template") or item.get("name")
        raw_sched = mapped
    if isinstance(raw_sched, dict):
        for key, val in raw_sched.items():
            wd = _weekday_index(key)
            if wd is None:
                continue
            if val is None or str(val).strip().casefold() in {"", "rest", "отдых", "none", "null"}:
                sched[str(wd)] = None
                continue
            token = str(val).strip()
            if token in known:
                sched[str(wd)] = token
            else:
                sched[str(wd)] = name_to_key.get(token.casefold())
    from app.services.rotation import MODE_ROTATION, normalize_mode

    out: dict[str, Any] = {"templates": templates, "schedule": sched}
    mode_raw = body.get("schedule_mode", body.get("mode"))
    if mode_raw not in (None, ""):
        out["schedule_mode"] = normalize_mode(mode_raw)
    if "reminder_weekdays" in body:
        out["reminder_weekdays"] = _reminder_from_coach(body.get("reminder_weekdays"))
    elif out.get("schedule_mode") == MODE_ROTATION:
        seeded = sorted(int(k) for k, val in sched.items() if val)
        if seeded:
            out["reminder_weekdays"] = seeded
    return out


def _reminder_from_coach(raw: object) -> list[int] | None:
    """None = every day, [] = no automatic reminders, else weekday numbers."""
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip().casefold()
        if text in {"", "каждый день", "каждый", "all", "*", "every"}:
            return None
        if text in {"нет", "none", "выключены", "без", "[]"}:
            return []
        parts = [part.strip() for part in text.replace(";", ",").split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        return None
    days: list[int] = []
    for part in parts:
        if isinstance(part, int):
            day = part
        else:
            token = str(part).strip().casefold()
            if token in _WEEKDAY_INDEX:
                day = _WEEKDAY_INDEX[token]
            else:
                try:
                    day = int(token)
                except ValueError:
                    continue
        if 0 <= day <= 6 and day not in days:
            days.append(day)
    return sorted(days)


def draft_has_days(data: dict[str, Any]) -> bool:
    return bool(data.get("templates"))


async def create_program_draft(
    session: AsyncSession,
    *,
    crew_id: int,
    author_user_id: int | None,
    name: str,
    source: str,
    data: dict[str, Any],
    status: str = OPEN_DRAFT,
) -> ProgramDraft:
    if source not in {SOURCE_MANUAL, SOURCE_COACH, SOURCE_HISTORY}:
        raise ValueError(f"unknown draft source: {source}")
    label = (name or "").strip()[:128]
    if len(label) < 1:
        raise ValueError("empty draft name")
    row = ProgramDraft(
        crew_id=int(crew_id),
        author_user_id=author_user_id,
        name=label,
        source=source,
        status=status,
        draft_json=dump_draft(parse_draft(dump_draft(data))),
        version=1,
        updated_at=_now(),
    )
    session.add(row)
    await session.flush()
    return row


async def next_variant_name(session: AsyncSession, crew_id: int) -> str:
    rows = (
        await session.execute(
            select(ProgramDraft.id).where(
                ProgramDraft.crew_id == crew_id,
                ProgramDraft.status == OPEN_DRAFT,
            )
        )
    ).all()
    return f"Вариант {len(rows) + 1}"


async def get_program_draft(session: AsyncSession, draft_id: int) -> ProgramDraft | None:
    q = (
        select(ProgramDraft)
        .where(ProgramDraft.id == int(draft_id))
        .options(selectinload(ProgramDraft.author), selectinload(ProgramDraft.crew))
    )
    return (await session.execute(q)).scalar_one_or_none()


async def list_program_drafts(
    session: AsyncSession,
    crew_id: int,
    *,
    statuses: tuple[str, ...] = (OPEN_DRAFT,),
    limit: int = 20,
) -> list[ProgramDraft]:
    q = (
        select(ProgramDraft)
        .where(
            ProgramDraft.crew_id == int(crew_id),
            ProgramDraft.status.in_(statuses),
        )
        .options(selectinload(ProgramDraft.author))
        .order_by(ProgramDraft.id.desc())
        .limit(int(limit))
    )
    return list((await session.execute(q)).scalars().all())


async def rename_program_draft(
    session: AsyncSession, draft: ProgramDraft, name: str
) -> str | None:
    if draft.status != OPEN_DRAFT:
        return "Этот вариант уже закрыт."
    label = (name or "").strip()
    if len(label) < 2:
        return "Слишком короткое название."
    draft.name = label[:128]
    draft.updated_at = _now()
    return None


async def save_draft_data(session: AsyncSession, draft: ProgramDraft, data: dict[str, Any]) -> None:
    draft.draft_json = dump_draft(data)
    draft.updated_at = _now()
    await session.flush()


async def duplicate_from_live(
    session: AsyncSession,
    *,
    crew_id: int,
    author_user_id: int | None,
    name: str | None = None,
) -> ProgramDraft:
    live = await snapshot_live(session, crew_id)
    label = (name or "").strip() or await next_variant_name(session, crew_id)
    return await create_program_draft(
        session,
        crew_id=crew_id,
        author_user_id=author_user_id,
        name=label,
        source=SOURCE_MANUAL,
        data=live,
    )


async def duplicate_program_draft(
    session: AsyncSession,
    source: ProgramDraft,
    *,
    author_user_id: int | None,
    name: str | None = None,
    crew_id: int | None = None,
) -> ProgramDraft:
    if source.status == "deleted":
        raise ValueError("deleted")
    target = int(crew_id if crew_id is not None else source.crew_id)
    data = parse_draft(source.draft_json)
    if target != int(source.crew_id or 0):
        data = detach_live_ids(data)
    label = (name or "").strip() or f"{source.name} · копия"
    return await create_program_draft(
        session,
        crew_id=target,
        author_user_id=author_user_id,
        name=label[:128],
        source=SOURCE_MANUAL,
        data=data,
    )


async def draft_in_open_vote(session: AsyncSession, draft_id: int) -> bool:
    rows = (
        await session.execute(
            select(ProgramChoiceVote).where(ProgramChoiceVote.status == "open")
        )
    ).scalars().all()
    needle = int(draft_id)
    for vote in rows:
        for opt in parse_options(vote.options_json):
            if opt.get("draft_id") == needle:
                return True
    return False


async def delete_program_draft(session: AsyncSession, draft: ProgramDraft) -> str | None:
    if draft.status != OPEN_DRAFT:
        return "Удалить можно только открытый вариант."
    if await draft_in_open_vote(session, int(draft.id)):
        return "Вариант участвует в выборе. Дождись конца или сними голосование."
    draft.status = "deleted"
    draft.updated_at = _now()
    return None


async def _archive_live(
    session: AsyncSession,
    crew_id: int,
    actor_user_id: int | None,
    *,
    title: str,
) -> ProgramDraft:
    live = await snapshot_live(session, crew_id)
    row = await create_program_draft(
        session,
        crew_id=crew_id,
        author_user_id=actor_user_id,
        name=(title or "Было")[:128],
        source=SOURCE_HISTORY,
        data=live,
        status="archived",
    )
    await log_program_change(
        session,
        action="draft.archive",
        actor_user_id=actor_user_id,
        crew_id=crew_id,
        detail=f"#{row.id} {row.name}"[:2000],
    )
    return row


async def apply_program_draft_to_crew(
    session: AsyncSession,
    draft: ProgramDraft,
    target_crew_id: int,
    actor_user_id: int | None,
    *,
    user: User | None = None,
    allow_group: bool = False,
) -> dict[str, Any]:
    """Apply a variant onto a crew. Group apply is the posted-card «Принять» button.

    schedule_mode travels with the draft through apply_draft_dict.
    Without allow_group, a group crew still goes through a choice vote.
    """
    if draft.status == "deleted":
        return {"ok": False, "error": "Черновик удалён."}
    data = parse_draft(draft.draft_json)
    if not draft_has_days(data):
        return {"ok": False, "error": "В варианте нет дней."}
    target = await session.get(Crew, int(target_crew_id))
    if target is None:
        return {"ok": False, "error": "Программа не найдена."}
    if _kind_value(target.kind) != CrewKind.solo.value and not allow_group:
        return {
            "ok": False,
            "error": "В тусовке вариант выбирают голосованием, не кнопкой «применить».",
        }
    if int(draft.crew_id or 0) != int(target_crew_id):
        data = detach_live_ids(data)
    stamp = _now().strftime("%d.%m %H:%M")
    archive = await _archive_live(
        session,
        int(target_crew_id),
        actor_user_id,
        title=f"Было до «{draft.name}» · {stamp}",
    )
    await apply_draft_dict(
        session,
        int(target_crew_id),
        data,
        actor_user_id,
        detail=f"черновик #{draft.id} «{draft.name}»"[:2000],
        upsert_custom_archive=False,
    )
    if int(draft.crew_id or 0) == int(target_crew_id) and draft.status == OPEN_DRAFT:
        draft.status = "applied"
        draft.updated_at = _now()
    await log_program_change(
        session,
        action="draft.applied",
        actor_user_id=actor_user_id,
        crew_id=int(target_crew_id),
        detail=f"вариант #{draft.id} «{draft.name}»; архив #{archive.id}"[:2000],
    )
    if user is not None and _kind_value(target.kind) == CrewKind.solo.value:
        from app.services.crew import set_active_program

        await set_active_program(session, user, int(target_crew_id))
    return {
        "ok": True,
        "crew_id": int(target_crew_id),
        "archive_id": int(archive.id),
        "message": f"Программа «{target.name}» заменена вариантом «{draft.name}». Прошлая — в истории.",
    }


def parse_options(raw: str | None) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict) or not item.get("key"):
            continue
        draft_id = item.get("draft_id")
        try:
            draft_id_i = int(draft_id) if draft_id is not None else None
        except (TypeError, ValueError):
            draft_id_i = None
        snap = item.get("draft_json")
        out.append(
            {
                "key": str(item["key"])[:32],
                "draft_id": draft_id_i,
                "label": str(item.get("label") or "Вариант")[:128],
                "draft_json": snap if isinstance(snap, str) else None,
            }
        )
    return out


def parse_voters(raw: str | None) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if isinstance(item, dict) and item.get("id") is not None:
            out.append({"id": int(item["id"]), "name": str(item.get("name") or "участник")})
    return out


@dataclass
class ChoiceDecision:
    action: str  # wait | apply | tie | expire
    winner_key: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    waiting: int = 0


def decide_choice(
    voter_ids: list[int],
    ballots: dict[int, str],
    option_keys: list[str],
    *,
    now: datetime,
    deadline: datetime | None,
) -> ChoiceDecision:
    """Roster quorum, unique leader, or deadline without a full roster."""
    allowed = set(option_keys)
    cast: dict[int, str] = {}
    for uid in voter_ids:
        key = ballots.get(int(uid))
        if key in allowed:
            cast[int(uid)] = key
    counts = {key: 0 for key in option_keys}
    for key in cast.values():
        counts[key] = counts.get(key, 0) + 1
    waiting = len(voter_ids) - len(cast)
    all_voted = bool(voter_ids) and waiting == 0
    best = max(counts.values()) if counts else 0
    leaders = [key for key, n in counts.items() if n == best and n > 0]
    unique = leaders[0] if len(leaders) == 1 else None
    if all_voted and unique:
        return ChoiceDecision("apply", unique, counts, 0)
    past = False
    if deadline is not None:
        left = _aware(deadline)
        right = _aware(now)
        past = bool(left and right and right >= left)
    if past:
        if all_voted and not unique:
            return ChoiceDecision("tie", None, counts, 0)
        return ChoiceDecision("expire", None, counts, waiting)
    if all_voted and not unique:
        return ChoiceDecision("tie", None, counts, waiting)
    return ChoiceDecision("wait", None, counts, waiting)


def _fmt_deadline(dt: datetime | None) -> str:
    aware = _aware(dt)
    if aware is None:
        return "—"
    try:
        from app.config import get_settings

        tz = ZoneInfo(get_settings().timezone)
    except Exception:
        tz = timezone.utc
    return aware.astimezone(tz).strftime("%d.%m %H:%M")


def choice_footer(vote: ProgramChoiceVote, winner_label: str | None = None) -> str:
    status = vote.status
    if status == "open":
        return (
            "Каждый выбирает один вариант. Программа сменится, только когда "
            "проголосуют все из списка. Прошлая программа останется в истории."
        )
    if status == "applied" and vote.winner_key == KEEP_KEY:
        return "Оставили текущую программу."
    if status == "applied":
        name = winner_label or "вариант"
        return f"Выбран «{name}». Прошлая программа сохранена в истории черновиков."
    if status == "expired":
        return "Срок вышел, проголосовали не все. Программа не изменилась."
    if status == "tied":
        return "Срок вышел, ничья. Программа не изменилась."
    if status == "cancelled":
        return "Голосование снято. Программа не изменилась."
    if status == "closing":
        return "Закрываю выбор…"
    return ""


def render_choice_html(vote: ProgramChoiceVote, ballots: dict[int, str]) -> str:
    options = parse_options(vote.options_json)
    voters = parse_voters(vote.voter_ids_json)
    counts: dict[str, list[str]] = {opt["key"]: [] for opt in options}
    waiting: list[str] = []
    for voter in voters:
        name = ui.esc(voter["name"])
        choice = ballots.get(int(voter["id"]))
        if choice in counts:
            counts[choice].append(name)
        else:
            waiting.append(name)
    lines = [
        f"🗳 {ui.b('Выбор программы')}",
        f"До {_fmt_deadline(vote.deadline_at)} — если проголосуют не все, программа не меняется.",
        "",
    ]
    winner_label = None
    for index, opt in enumerate(options, 1):
        mark = " ✅" if vote.winner_key and vote.winner_key == opt["key"] else ""
        names = ", ".join(counts.get(opt["key"]) or []) or "—"
        lines.append(f"{index}. {ui.b(opt['label'])}{mark} — {names}")
        if vote.winner_key == opt["key"]:
            winner_label = opt["label"]
    if vote.status == "open" and waiting:
        lines.append(f"⏳ Ждут — {', '.join(waiting)}")
    elif vote.status == "open":
        lines.append("Ничья — можно сменить голос, пока нет одного лидера.")
    footer = choice_footer(vote, winner_label)
    if footer:
        lines.extend(["", f"<i>{ui.esc(footer)}</i>"])
    text = "\n".join(lines)
    return text if len(text) <= 4000 else text[:3999] + "…"


def _loaded_author_name(draft: ProgramDraft) -> str:
    from sqlalchemy import inspect as sa_inspect

    unloaded = set(sa_inspect(draft).unloaded)
    if "author" in unloaded:
        return ""
    author = draft.author
    if author is None:
        return ""
    return author.display_name or author.short_code or ""


def format_draft_card(draft: ProgramDraft, data: dict[str, Any] | None = None) -> str:
    body = data if data is not None else parse_draft(draft.draft_json)
    author = _loaded_author_name(draft)
    lines = [
        f"🗂 {ui.b(draft.name)}",
        f"{source_label(draft.source)}"
        + (f" · {ui.esc(author)}" if author else "")
        + f" · {status_label(draft.status)}",
        "<i>Живая программа не меняется, пока вариант не выберут или не применят.</i>",
        "",
        ui.b("Дни"),
    ]
    templates = body.get("templates") or []
    if not templates:
        lines.append("· пока пусто")
    for index, tpl in enumerate(templates, 1):
        n = len(tpl.get("exercises") or [])
        lines.append(f"{index}. {ui.esc(tpl.get('name') or 'день')} — {n} упр.")
    from app.services.rotation import MODE_ROTATION, normalize_mode

    rotation = normalize_mode(body.get("schedule_mode")) == MODE_ROTATION
    if rotation:
        order = " → ".join(ui.esc(tpl.get("name") or "день") for tpl in templates) or "—"
        lines.extend(
            [
                "",
                ui.b("Ротация"),
                order,
                "<i>По кругу, у каждого свой следующий день. Ниже — дни напоминаний и запасной недельный график.</i>",
            ]
        )
    lines.append("")
    lines.append(ui.b("Напоминания") if rotation else ui.b("График"))
    for i in range(7):
        key = (body.get("schedule") or {}).get(str(i))
        lines.append(f"{WEEKDAY_SHORT[i]} — {ui.esc(template_name(body, key))}")
    text = "\n".join(lines)
    return text if len(text) <= 4000 else text[:3999] + "…"


def format_day(data: dict[str, Any], ti: int) -> str:
    templates = data.get("templates") or []
    if not (0 <= ti < len(templates)):
        return "Нет такого дня."
    tpl = templates[ti]
    lines = [ui.b(tpl.get("name") or "День"), ""]
    exercises = tpl.get("exercises") or []
    if not exercises:
        lines.append("Упражнений пока нет.")
    for i, ex in enumerate(exercises, 1):
        step = float(ex.get("weight_step") or 2.5)
        lines.append(
            f"{i}. {ui.esc(ex.get('name'))} — "
            f"{int(ex.get('target_sets') or 0)}×"
            f"{int(ex.get('target_reps_min') or 0)}–"
            f"{int(ex.get('target_reps_max') or 0)}, шаг {step:g} кг"
        )
    return "\n".join(lines)


async def load_ballots(session: AsyncSession, vote_id: int) -> dict[int, str]:
    rows = (
        await session.execute(
            select(ProgramChoiceBallot).where(ProgramChoiceBallot.vote_id == int(vote_id))
        )
    ).scalars().all()
    return {int(row.user_id): str(row.option_key) for row in rows}


async def cancel_open_choice_votes(
    session: AsyncSession, crew_id: int
) -> list[ProgramChoiceVote]:
    rows = list(
        (
            await session.execute(
                select(ProgramChoiceVote).where(
                    ProgramChoiceVote.crew_id == int(crew_id),
                    ProgramChoiceVote.status == "open",
                )
            )
        )
        .scalars()
        .all()
    )
    now = _now()
    for row in rows:
        row.status = "cancelled"
        row.closed_at = now
        row.updated_at = now
    return rows


async def open_choice_vote(session: AsyncSession, crew_id: int) -> ProgramChoiceVote | None:
    q = (
        select(ProgramChoiceVote)
        .where(
            ProgramChoiceVote.crew_id == int(crew_id),
            ProgramChoiceVote.status == "open",
        )
        .order_by(ProgramChoiceVote.id.desc())
        .limit(1)
    )
    return (await session.execute(q)).scalar_one_or_none()


async def start_choice_vote(
    session: AsyncSession,
    *,
    crew_id: int,
    author_user_id: int | None,
    draft_ids: list[int],
    include_keep: bool,
) -> tuple[ProgramChoiceVote | None, str | None, list[ProgramChoiceVote]]:
    crew = await session.get(Crew, int(crew_id))
    if crew is None:
        return None, "Тусовка не найдена.", []
    if _kind_value(crew.kind) != CrewKind.group.value:
        return None, "Выбор между вариантами — для программы тусовки.", []
    members = await crew_member_rows(session, int(crew_id))
    voters = voters_from_members(members)
    if not voters:
        return None, "В тусовке некому голосовать.", []
    unique_ids: list[int] = []
    for raw in draft_ids:
        try:
            did = int(raw)
        except (TypeError, ValueError):
            continue
        if did not in unique_ids:
            unique_ids.append(did)
    options: list[dict[str, Any]] = []
    for did in unique_ids:
        row = await get_program_draft(session, did)
        if row is None or row.status != OPEN_DRAFT or int(row.crew_id or 0) != int(crew_id):
            return None, "В выборе только открытые варианты этой тусовки.", []
        data = parse_draft(row.draft_json)
        if not draft_has_days(data):
            return None, f"В «{row.name}» ещё нет дней.", []
        options.append(
            {
                "key": f"d{int(row.id)}"[:32],
                "draft_id": int(row.id),
                "label": row.name[:128],
                "draft_json": dump_draft(data),
            }
        )
    if include_keep:
        options.append(
            {
                "key": KEEP_KEY,
                "draft_id": None,
                "label": "Оставить текущую",
                "draft_json": None,
            }
        )
    if len(options) < 2:
        return None, "Нужно минимум два варианта или «оставить текущую».", []
    keys = [opt["key"] for opt in options]
    if len(keys) != len(set(keys)):
        return None, "Варианты повторяются.", []
    cancelled = await cancel_open_choice_votes(session, int(crew_id))
    vote = ProgramChoiceVote(
        crew_id=int(crew_id),
        author_user_id=author_user_id,
        status="open",
        options_json=json.dumps(options, ensure_ascii=False),
        voter_ids_json=json.dumps(voters, ensure_ascii=False),
        deadline_at=_now() + timedelta(hours=CHOICE_VOTE_HOURS),
        updated_at=_now(),
    )
    session.add(vote)
    await session.flush()
    return vote, None, cancelled


async def cast_choice_ballot(
    session: AsyncSession,
    vote_id: int,
    user_id: int,
    option_key: str,
) -> dict[str, Any]:
    vote = await session.get(ProgramChoiceVote, int(vote_id))
    if vote is None:
        return {"ok": False, "error": "Голосование не найдено."}
    if vote.status != "open":
        return {"ok": False, "error": "Голосование уже закрыто.", "status": vote.status}
    voters = parse_voters(vote.voter_ids_json)
    if int(user_id) not in {int(v["id"]) for v in voters}:
        return {
            "ok": False,
            "error": "Голосовать могут только участники тусовки на момент старта.",
        }
    keys = {opt["key"] for opt in parse_options(vote.options_json)}
    if option_key not in keys:
        return {"ok": False, "error": "Нет такого варианта."}
    existing = (
        await session.execute(
            select(ProgramChoiceBallot).where(
                ProgramChoiceBallot.vote_id == int(vote_id),
                ProgramChoiceBallot.user_id == int(user_id),
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        session.add(
            ProgramChoiceBallot(
                vote_id=int(vote_id),
                user_id=int(user_id),
                option_key=option_key,
            )
        )
    else:
        existing.option_key = option_key
    vote.updated_at = _now()
    await session.flush()
    return {"ok": True, "vote_id": int(vote.id)}


async def _claim_open_vote(session: AsyncSession, vote: ProgramChoiceVote) -> bool:
    res = await session.execute(
        update(ProgramChoiceVote)
        .where(ProgramChoiceVote.id == int(vote.id), ProgramChoiceVote.status == "open")
        .values(status="closing")
    )
    if int(res.rowcount or 0) != 1:
        return False
    vote.status = "closing"
    return True


async def _apply_winner(
    session: AsyncSession,
    vote: ProgramChoiceVote,
    winner_key: str,
    *,
    now: datetime,
) -> dict[str, Any]:
    options = parse_options(vote.options_json)
    opt = next((item for item in options if item["key"] == winner_key), None)
    if opt is None:
        vote.status = "expired"
        vote.closed_at = now
        return {"ok": False, "error": "Вариант выбора пропал."}
    label = str(opt["label"])
    if winner_key == KEEP_KEY:
        vote.status = "applied"
        vote.winner_key = KEEP_KEY
        vote.closed_at = now
        vote.updated_at = now
        await log_program_change(
            session,
            action="choice.kept",
            actor_user_id=vote.author_user_id,
            crew_id=int(vote.crew_id),
            detail=f"выбор #{vote.id}: оставили текущую",
        )
        return {"ok": True, "kept": True, "label": label}
    data = parse_draft(opt.get("draft_json") or "")
    if not draft_has_days(data):
        vote.status = "expired"
        vote.closed_at = now
        vote.updated_at = now
        return {"ok": False, "error": "В выбранном варианте нет дней."}
    stamp = now.strftime("%d.%m %H:%M")
    archive = await _archive_live(
        session,
        int(vote.crew_id),
        vote.author_user_id,
        title=f"Было до выбора #{vote.id} · {stamp}",
    )
    await apply_draft_dict(
        session,
        int(vote.crew_id),
        data,
        vote.author_user_id,
        detail=f"выбор #{vote.id}: {label}"[:2000],
        upsert_custom_archive=False,
    )
    draft_id = opt.get("draft_id")
    if draft_id:
        row = await session.get(ProgramDraft, int(draft_id))
        snap = opt.get("draft_json") or ""
        if row is not None and row.status == OPEN_DRAFT and (row.draft_json or "") == snap:
            row.status = "applied"
            row.updated_at = now
    vote.status = "applied"
    vote.winner_key = winner_key
    vote.closed_at = now
    vote.updated_at = now
    await log_program_change(
        session,
        action="choice.applied",
        actor_user_id=vote.author_user_id,
        crew_id=int(vote.crew_id),
        detail=f"выбор #{vote.id}: {label}; архив #{archive.id}"[:2000],
    )
    return {"ok": True, "kept": False, "label": label, "archive_id": int(archive.id)}


def _vote_payload(
    vote: ProgramChoiceVote,
    ballots: dict[int, str],
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    options = parse_options(vote.options_json)
    payload: dict[str, Any] = {
        "ok": True,
        "vote_id": int(vote.id),
        "status": vote.status,
        "closed": vote.status != "open",
        "winner_key": vote.winner_key,
        "chat_id": vote.group_chat_id,
        "message_id": vote.group_message_id,
        "text": render_choice_html(vote, ballots),
        "option_labels": [(i, opt["label"]) for i, opt in enumerate(options)],
    }
    if extra:
        payload.update(extra)
    return payload


async def finalize_choice_vote(
    session: AsyncSession,
    vote_id: int,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Apply, expire, or leave open. Safe to call after every ballot and on the hour."""
    now = now or _now()
    vote = await session.get(ProgramChoiceVote, int(vote_id))
    if vote is None:
        return {"ok": False, "error": "Голосование не найдено."}
    ballots = await load_ballots(session, int(vote.id))
    if vote.status != "open":
        return _vote_payload(vote, ballots)
    voters = parse_voters(vote.voter_ids_json)
    options = parse_options(vote.options_json)
    decision = decide_choice(
        [int(v["id"]) for v in voters],
        ballots,
        [opt["key"] for opt in options],
        now=now,
        deadline=vote.deadline_at,
    )
    should_close = decision.action == "apply" or (
        decision.action in {"tie", "expire"} and decision.action != "wait"
    )
    # A tie before the deadline stays open so people can change votes.
    deadline = _aware(vote.deadline_at)
    moment = _aware(now)
    past = bool(deadline and moment and moment >= deadline)
    if decision.action == "tie" and not past:
        should_close = False
    if decision.action == "wait":
        should_close = False
    if not should_close:
        return _vote_payload(
            vote,
            ballots,
            extra={"decision": decision.action, "waiting": decision.waiting, "counts": decision.counts},
        )
    if not await _claim_open_vote(session, vote):
        await session.refresh(vote)
        ballots = await load_ballots(session, int(vote.id))
        return _vote_payload(vote, ballots, extra={"decision": "busy"})
    if decision.action == "apply" and decision.winner_key:
        applied = await _apply_winner(session, vote, decision.winner_key, now=now)
        extra = {"decision": "apply", **applied}
    elif decision.action == "tie":
        vote.status = "tied"
        vote.closed_at = now
        vote.updated_at = now
        extra = {"decision": "tie", "kept": True}
    else:
        vote.status = "expired"
        vote.closed_at = now
        vote.updated_at = now
        extra = {"decision": "expire", "kept": True}
    await session.flush()
    return _vote_payload(vote, ballots, extra=extra)


async def finalize_open_choice_votes(
    session: AsyncSession, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    now = now or _now()
    ids = list(
        (
            await session.execute(
                select(ProgramChoiceVote.id).where(ProgramChoiceVote.status == "open")
            )
        )
        .scalars()
        .all()
    )
    closed: list[dict[str, Any]] = []
    for vote_id in ids:
        result = await finalize_choice_vote(session, int(vote_id), now=now)
        if result.get("closed"):
            closed.append(result)
    return closed


async def cancel_choice_vote(
    session: AsyncSession, vote_id: int, user: User
) -> tuple[ProgramChoiceVote | None, str | None]:
    vote = await session.get(ProgramChoiceVote, int(vote_id))
    if vote is None or vote.status != "open":
        return None, "Голосование уже закрыто."
    if int(user.id) != int(vote.author_user_id or 0) and not getattr(user, "is_admin", False):
        return None, "Снять выбор может автор."
    vote.status = "cancelled"
    vote.closed_at = _now()
    vote.updated_at = _now()
    return vote, None


async def tick_choice_votes(bot: Any) -> None:
    """Hourly: close due choice votes and remind people who have not voted."""
    from app.db.models import RecapSent
    from app.db.session import SessionLocal

    try:
        async with SessionLocal() as session:
            closed = await finalize_open_choice_votes(session)
            await session.commit()
        for item in closed:
            chat_id = item.get("chat_id")
            message_id = item.get("message_id")
            text = item.get("text")
            if not chat_id or not message_id or not text:
                continue
            try:
                await bot.edit_message_text(
                    text,
                    chat_id=int(chat_id),
                    message_id=int(message_id),
                    reply_markup=None,
                )
            except Exception:
                logger.debug("choice vote close edit failed", exc_info=True)

        now = _now()
        cutoff = now - timedelta(hours=CHOICE_REMINDER_HOURS)
        async with SessionLocal() as session:
            rows = list(
                (
                    await session.execute(
                        select(ProgramChoiceVote).where(
                            ProgramChoiceVote.status == "open",
                            ProgramChoiceVote.group_chat_id.is_not(None),
                            ProgramChoiceVote.group_message_id.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            for vote in rows:
                created = _aware(vote.created_at)
                if created is None or created > cutoff:
                    continue
                deadline = _aware(vote.deadline_at)
                if deadline is not None and now >= deadline:
                    continue
                ballots = await load_ballots(session, int(vote.id))
                voters = parse_voters(vote.voter_ids_json)
                waiting = [v["name"] for v in voters if int(v["id"]) not in ballots]
                if not waiting:
                    continue
                kind = f"cv:{int(vote.id)}"[:32]
                day = now.date()
                already = (
                    await session.execute(
                        select(RecapSent).where(
                            RecapSent.chat_id == int(vote.group_chat_id),
                            RecapSent.recap_date == day,
                            RecapSent.kind == kind,
                        )
                    )
                ).scalar_one_or_none()
                if already:
                    continue
                names = ", ".join(waiting[:8])
                if len(waiting) > 8:
                    names += f" и ещё {len(waiting) - 8}"
                text = (
                    "🗳 Выбор программы всё ещё открыт.\n"
                    f"Ждём: {names}.\n"
                    "Нужны голоса всех, иначе программа не изменится."
                )
                try:
                    await bot.send_message(
                        int(vote.group_chat_id),
                        text,
                        reply_to_message_id=int(vote.group_message_id),
                    )
                except Exception:
                    logger.debug("choice vote ping failed", exc_info=True)
                    try:
                        await bot.send_message(int(vote.group_chat_id), text)
                    except Exception:
                        logger.debug("choice vote ping plain failed", exc_info=True)
                        continue
                session.add(
                    RecapSent(
                        chat_id=int(vote.group_chat_id),
                        recap_date=day,
                        kind=kind,
                    )
                )
                await session.commit()
    except Exception:
        logger.exception("choice vote tick failed")
