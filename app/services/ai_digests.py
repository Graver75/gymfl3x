"""Scheduled / batched AI digests (session_group, week personal+group)."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.db.models import (
    GroupChat,
    SessionStatus,
    User,
    WorkoutSession,
    WorkoutTemplate,
)
from app.db.session import SessionLocal
from app.services.coach_context import build_coach_context
from app.services.nn_client import NnStatus, get_nn_status, request_coach
from app.services.reminders import (
    WEEKDAY_NAMES,
    _already_sent,
    _mark_sent,
)
from app import ui_copy as ui

logger = logging.getLogger("gymflex.ai_digests")


def _dest(user: User) -> str:
    d = (getattr(user, "ai_dest", None) or "both").strip().lower()
    return d if d in {"dm", "group", "both"} else "both"


def wants_session_dm(user: User) -> bool:
    return bool(getattr(user, "ai_session_enabled", True)) and _dest(user) in {
        "dm",
        "both",
    }


def wants_session_group(user: User) -> bool:
    return bool(getattr(user, "ai_session_enabled", True)) and _dest(user) in {
        "group",
        "both",
    }


def wants_week_dm(user: User) -> bool:
    return bool(getattr(user, "ai_week_enabled", True)) and _dest(user) in {
        "dm",
        "both",
    }


def wants_week_group(user: User) -> bool:
    return bool(getattr(user, "ai_week_enabled", True)) and _dest(user) in {
        "group",
        "both",
    }


async def _finished_today(
    session: AsyncSession, day: date, template_id: int
) -> list[WorkoutSession]:
    result = await session.execute(
        select(WorkoutSession)
        .where(
            WorkoutSession.session_date == day,
            WorkoutSession.template_id == template_id,
            WorkoutSession.status == SessionStatus.finished,
        )
        .options(
            selectinload(WorkoutSession.user),
            selectinload(WorkoutSession.sets),
        )
    )
    return list(result.scalars().all())


async def build_session_group_payload(
    session: AsyncSession,
    *,
    day: date,
    template: WorkoutTemplate,
    athletes: list[User],
    fact_recap: str,
) -> dict[str, Any]:
    """Multi-athlete JSON for session_group LLM call."""
    finished = await _finished_today(session, day, template.id)
    by_user = {ws.user_id: ws for ws in finished}
    rows: list[dict[str, Any]] = []
    new_weights: list[dict[str, Any]] = []
    set_lines: dict[str, dict[str, dict[str, str]]] = {}
    from app.services.recap import _sets_brief, progress_vs_prev_same_template

    for user in athletes:
        ws = by_user.get(user.id)
        ctx = await build_coach_context(
            session,
            user.id,
            kind="session",
            focus_session_id=ws.id if ws else None,
        )
        progress = None
        if ws is not None:
            progress = await progress_vs_prev_same_template(
                session,
                user_id=user.id,
                template_id=template.id,
                current=ws,
            )
            prev_by_name = {
                lift["name"]: lift.get("prev_sets")
                for lift in (progress or {}).get("lifts") or []
            }
            by_ex: dict[str, list] = defaultdict(list)
            for s in ws.sets:
                by_ex[s.exercise_name].append(s)
            set_lines[user.display_name] = {
                ex: {
                    "today": _sets_brief(sets)["sets"],
                    "was_now": _was_now_line(
                        prev_by_name.get(ex), _sets_brief(sets)["sets"]
                    ),
                }
                for ex, sets in by_ex.items()
            }
            for lift in (progress or {}).get("lifts") or []:
                nw = lift.get("new_working_weight")
                if nw:
                    new_weights.append(
                        {
                            "name": user.display_name,
                            "exercise": lift.get("name"),
                            "from_kg": nw["from_kg"],
                            "to_kg": nw["to_kg"],
                            "prev_sets": lift.get("prev_sets"),
                            "cur_sets": lift.get("cur_sets"),
                        }
                    )
        rows.append(
            {
                "name": user.display_name,
                "code": user.short_code,
                "user": _public_user(ctx.get("user")),
                "sessions": ctx.get("sessions"),
                "exercise_state": ctx.get("exercise_state"),
                "focus": ctx.get("focus"),
                "plan_adherence": ctx.get("plan_adherence"),
                "plan_calibration": ctx.get("plan_calibration"),
                "standards": ctx.get("standards"),
                "progress_vs_prev": progress,
                # Sensitive: model may adapt advice, must NEVER quote in group text
                "private_notes": ctx.get("memory") or [],
            }
        )
    return {
        "kind": "session_group",
        "date": day.isoformat(),
        "template": template.name,
        "hashtag": template.hashtag,
        "fact_recap": fact_recap[:3500],
        "new_working_weights": new_weights,
        "head_to_head": _head_to_head(athletes, by_user),
        "athletes": rows,
        SET_REFS_KEY: set_lines,
    }


SET_REFS_KEY = "_set_lines"
_INLINE_REF_RE = re.compile(r"\{([^{}|]+)\|([^{}]+)\}")
_SETS_ONLY_RE = re.compile(r"^[\s\d.,×x·+↘→\-–—()]*$")
_BOLD_LINE_RE = re.compile(r"^\s*\*\*(.+?)\*\*\s*(.*)$")


_PERSONAL_USER_KEYS = {"body_kg", "height_cm", "age", "sex", "gender", "birth_year"}


def _public_user(user: Any) -> Any:
    """Group chat: no body metrics or demographics in the model's input."""
    if not isinstance(user, dict):
        return user
    return {k: v for k, v in user.items() if k not in _PERSONAL_USER_KEYS}


def _was_now_line(prev_sets: str | None, cur_sets: str | None) -> str:
    cur = cur_sets or "—"
    return f"{prev_sets} → {cur}" if prev_sets else f"{cur} · первый раз"


def pop_set_refs(payload: dict[str, Any]) -> dict[str, dict[str, dict[str, str]]]:
    """Remove bot-rendered set lines from the payload before it goes to the model."""
    return payload.pop(SET_REFS_KEY, None) or {}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("ё", "е").lower()).strip(" *·—-:")


def _pick(key: str, options: list[str]) -> str | None:
    """Exact normalized match, else the single option containing / contained in key."""
    k = _norm(key)
    if not k:
        return None
    by_norm = {_norm(o): o for o in options}
    if k in by_norm:
        return by_norm[k]
    hits = [o for n, o in by_norm.items() if k in n or n in k]
    if len(hits) == 1:
        return hits[0]
    first = k.split(" ")[0]
    hits = [o for n, o in by_norm.items() if n.split(" ")[0] == first]
    return hits[0] if len(hits) == 1 else None


_PAIR_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*[×x]\s*(\d+)")


def _pairs(text: str) -> set[tuple[float, int]]:
    return {(float(kg.replace(",", ".")), int(r)) for kg, r in _PAIR_RE.findall(text or "")}


def _pairs_ok(text: str, people: list[dict[str, dict[str, str]]]) -> bool:
    """Every kg×reps the model wrote must exist in the given athletes' real sets."""
    claimed = _pairs(text)
    if not claimed:
        return True
    known: set[tuple[float, int]] = set()
    for exercises in people:
        for v in exercises.values():
            known |= _pairs(v["was_now"])
    return claimed <= known


def _mentions(text: str, name: str) -> bool:
    """Name in any grammatical case: «Илья» matches «Илью», «Петрович» — «Петровича»."""
    first = _norm(name).split(" ")[0]
    stem = first[:-1] if len(first) > 3 else first
    return bool(re.search(rf"\b{re.escape(stem)}\w*", _norm(text)))


def _athlete_in(text: str, names: list[str]) -> str | None:
    t = _norm(text)
    full = [n for n in names if _norm(n) in t]
    if len(full) == 1:
        return full[0]
    first = [n for n in names if re.search(rf"\b{re.escape(_norm(n).split(' ')[0])}\b", t)]
    return first[0] if len(first) == 1 else None


def render_set_refs(text: str, lines: dict[str, dict[str, dict[str, str]]]) -> str:
    """Insert exact set lines from the DB; the model never writes them.

    · «**Упражнение** — вывод» inside an athlete card → «было → стало» under it.
    · «Имя · Упражнение — …» in the new-working-weight card → «было → стало» under it.
    · inline {Имя|Упражнение} → today's sets; unresolved → whole line dropped.
    Model-written set-only lines are removed.
    """
    names = list(lines)
    out: list[str] = []
    athlete: str | None = None
    in_forecast = False
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if stripped and _SETS_ONLY_RE.match(stripped) and re.search(r"\d", stripped):
            continue
        if stripped.startswith("## ") or not stripped:
            if stripped:
                athlete = None
            out.append(line)
            continue
        low = _norm(stripped)
        if low.startswith("прогноз"):
            in_forecast = True
        elif low.startswith("итог"):
            in_forecast = False

        if stripped.startswith("- ") and not in_forecast and "{" not in line:
            mentioned = [n for n in names if _mentions(stripped, n)]
            if not _pairs_ok(stripped, [lines[n] for n in mentioned]):
                continue
            out.append(line)
            continue

        if "{" in line:
            ok = True

            def _sub(m: re.Match[str]) -> str:
                nonlocal ok
                who = _pick(m.group(1), names)
                ex = _pick(m.group(2), list(lines.get(who, {}))) if who else None
                if not ex:
                    ok = False
                    return ""
                return lines[who][ex]["today"]

            line = _INLINE_REF_RE.sub(_sub, line)
            if not ok or re.search(r"\{[^{}]*\}", line):
                continue
            out.append(line)
            continue

        bold = _BOLD_LINE_RE.match(line)
        if bold:
            title, rest = bold.group(1), bold.group(2)
            no_rest = not rest.strip(" —-")
            who = _athlete_in(title, names) if no_rest else None
            ex = _pick(title, list(lines[athlete])) if athlete and not who else None
            if athlete and not who and not ex and not no_rest:
                continue
            if ex and not _pairs_ok(rest, [{ex: lines[athlete][ex]}]):
                line = f"**{title}**"
            out.append(line)
            if who:
                athlete = who
            elif ex:
                out.append(lines[athlete][ex]["was_now"])
            elif no_rest:
                athlete = None
            continue

        nw = re.match(r"^\s*(.+?)\s*·\s*(.+?)\s*[—-]\s*\d", line)
        if nw:
            who = _pick(nw.group(1), names)
            ex = _pick(nw.group(2), list(lines.get(who, {}))) if who else None
            out.append(line)
            if ex:
                out.append(lines[who][ex]["was_now"])
            continue
        out.append(line)
    return "\n".join(_strip_personal_jabs(out))


_PERSONAL_JAB_RE = re.compile(
    r"\b(дед|деду|старик|старич|стару|седой|седую|седин|"
    r"пенсионер|пожил|ветеран|аксакал|молодеж|молодёж)\w*",
    re.IGNORECASE,
)


def _strip_personal_jabs(lines: list[str]) -> list[str]:
    """Group chat: cut sentences joking about age — nothing in the data supports them."""
    out: list[str] = []
    for line in lines:
        if not _PERSONAL_JAB_RE.search(line):
            out.append(line)
            continue
        parts = re.split(r"(?<=[.!?])\s+", line)
        kept = " ".join(p for p in parts if not _PERSONAL_JAB_RE.search(p)).strip()
        if kept and kept not in {"-", "🔥", "💡"}:
            out.append(kept)
    return out


def _head_to_head(
    athletes: list[User], by_user: dict[int, WorkoutSession]
) -> list[dict[str, Any]]:
    """Same exercise done by 2+ athletes today, ranked by top weight, then reps, then volume."""
    from app.services.recap import _sets_brief

    per_ex: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for user in athletes:
        ws = by_user.get(user.id)
        if ws is None:
            continue
        by_name: dict[str, list] = defaultdict(list)
        for s in ws.sets:
            by_name[s.exercise_name].append(s)
        for name, sets in by_name.items():
            max_kg = max(float(s.weight or 0) for s in sets)
            reps_at_max = max(int(s.reps or 0) for s in sets if float(s.weight or 0) == max_kg)
            vol = sum(float(s.weight or 0) * int(s.reps or 0) for s in sets)
            per_ex[name].append(
                {
                    "name": user.display_name,
                    "sets_n": _sets_brief(sets)["sets_n"],
                    "max_kg": max_kg,
                    "reps_at_max": reps_at_max,
                    "_vol": vol,
                }
            )
    out: list[dict[str, Any]] = []
    for ex, people in per_ex.items():
        if len(people) < 2:
            continue
        people.sort(key=lambda p: (-p["max_kg"], -p["reps_at_max"], -p["_vol"]))
        leader = people[0]
        for p in people:
            p["gap_kg"] = round(leader["max_kg"] - p["max_kg"], 1)
            p.pop("_vol")
        out.append({"exercise": ex, "ranking": people})
    out.sort(key=lambda e: (-len(e["ranking"]), min(p["gap_kg"] for p in e["ranking"][1:])))
    return out[:8]


async def build_week_group_payload(
    session: AsyncSession, *, athletes: list[User]
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for user in athletes:
        ctx = await build_coach_context(session, user.id, kind="week")
        rows.append(
            {
                "name": user.display_name,
                "code": user.short_code,
                "user": ctx.get("user"),
                "adherence": ctx.get("adherence"),
                "plan_adherence": ctx.get("plan_adherence"),
                "plan_calibration": ctx.get("plan_calibration"),
                "week_plans": ctx.get("week_plans"),
                "aggregates": ctx.get("aggregates"),
                "sessions": ctx.get("sessions"),
                "exercise_state": ctx.get("exercise_state"),
                "standards": ctx.get("standards"),
                # Sensitive: adapt advice silently; NEVER disclose in group text
                "private_notes": ctx.get("memory") or [],
            }
        )
    return {"kind": "week_group", "athletes": rows}


async def build_chat_group_payload(
    session: AsyncSession,
    *,
    athletes: list[User],
    speaker_user_id: int,
) -> dict[str, Any]:
    """Multi-athlete chat context for group replies addressed to the bot."""
    rows: list[dict[str, Any]] = []
    for user in athletes:
        ctx = await build_coach_context(session, user.id, kind="chat")
        rows.append(
            {
                "name": user.display_name,
                "code": user.short_code,
                "speaker": int(user.id) == int(speaker_user_id),
                "user": _public_user(ctx.get("user")),
                "today": ctx.get("today"),
                "schedule": ctx.get("schedule"),
                "adherence": ctx.get("adherence"),
                "plan_adherence": ctx.get("plan_adherence"),
                "plan_calibration": ctx.get("plan_calibration"),
                "week_plans": ctx.get("week_plans"),
                "aggregates": ctx.get("aggregates"),
                "sessions": ctx.get("sessions"),
                "exercise_state": ctx.get("exercise_state"),
                "standards": ctx.get("standards"),
                "private_notes": ctx.get("memory") or [],
            }
        )
    return {"kind": "chat_group", "athletes": rows}


async def append_session_group_ai(
    bot: Bot,
    session: AsyncSession,
    *,
    group: GroupChat,
    day: date,
    template: WorkoutTemplate,
    fact_text: str,
) -> str | None:
    """Generate Bender group block; returns text or None."""
    if await get_nn_status() != NnStatus.online:
        return None
    from app.services.crew import crew_for_group_chat, crew_member_user_ids

    finished = await _finished_today(session, day, template.id)
    crew = await crew_for_group_chat(session, group)
    allowed: set[int] | None = None
    if crew is not None:
        allowed = await crew_member_user_ids(session, crew.id)
    candidates = [
        ws.user
        for ws in finished
        if ws.user
        and wants_session_group(ws.user)
        and ws.user.onboarding_done
        and (allowed is None or ws.user.id in allowed)
    ]
    # unique by id
    seen: set[int] = set()
    athletes: list[User] = []
    for u in candidates:
        if u.id not in seen:
            seen.add(u.id)
            athletes.append(u)
    if not athletes:
        return None
    if await _already_sent(session, group.chat_id, day, "ai_session_group"):
        return None
    payload = await build_session_group_payload(
        session,
        day=day,
        template=template,
        athletes=athletes,
        fact_recap=fact_text,
    )
    refs = pop_set_refs(payload)
    raw = await request_coach(
        kind="session_group",
        athlete=payload,
        focus={"date": day.isoformat(), "template_id": template.id},
        history=[],
        user_id=None,
        user_label="group",
        group_chat_id=group.id,
    )
    if not raw:
        return None
    await _mark_sent(session, group.chat_id, day, "ai_session_group")
    return render_set_refs(raw, refs).strip()


async def send_week_digests(bot: Bot, settings: Settings) -> None:
    """Sunday (or configured weekday) personal + one group batch."""
    from app.services.scheduled_tasks import is_cancelled_today

    tz = ZoneInfo(settings.timezone)
    now = datetime.now(tz)
    today = now.date()
    week_digest_cancelled = await is_cancelled_today("week_digest")

    async with SessionLocal() as session:
        groups = list(
            (
                await session.execute(select(GroupChat).where(GroupChat.active.is_(True)))
            ).scalars().all()
        )
        # Determine if this hour matches any group's week digest schedule
        active_groups: list[GroupChat] = []
        for g in groups:
            wh = (
                g.week_digest_hour
                if g.week_digest_hour is not None
                else settings.week_digest_hour
            )
            wd = (
                g.week_digest_weekday
                if g.week_digest_weekday is not None
                else settings.week_digest_weekday
            )
            if now.hour == wh and today.weekday() == wd:
                active_groups.append(g)

        if not active_groups and not (
            now.hour == settings.week_digest_hour
            and today.weekday() == settings.week_digest_weekday
        ):
            return

        if await get_nn_status() != NnStatus.online:
            return

        # Hidden week_plan job (same schedule window; own dedup)
        try:
            from app.services.week_plan import maybe_run_scheduled_week_plan

            await maybe_run_scheduled_week_plan(bot)
        except Exception:
            logger.exception("scheduled week_plan failed")

        try:
            from app.services.program_review import maybe_run_scheduled_program_review

            await maybe_run_scheduled_program_review(bot)
        except Exception:
            logger.exception("scheduled program_review failed")

        if week_digest_cancelled:
            logger.info("week digest skipped — cancelled today")
            return

        users = list(
            (
                await session.execute(
                    select(User).where(User.onboarding_done.is_(True))
                )
            ).scalars().all()
        )

        # Personal DMs (dedup per user via RecapSent chat_id=telegram_id)
        for user in users:
            if not wants_week_dm(user):
                continue
            if await _already_sent(session, user.telegram_id, today, "ai_week"):
                continue
            ctx = await build_coach_context(session, user.id, kind="week")
            raw = await request_coach(
                kind="week",
                athlete=ctx,
                focus={},
                history=[],
                user_id=user.id,
                user_label=user.display_name or user.short_code,
            )
            if not raw:
                continue
            try:
                body = f"{ui.ICO_NN} <b>Недельный разбор</b>\n\n{ui.coach_html(raw)}"
                from app.services.broadcast_admin import send_with_divert

                await send_with_divert(
                    bot,
                    session,
                    intended_chat_id=user.telegram_id,
                    intended_label=f"DM {user.display_name or user.short_code}",
                    text=body,
                    parse_mode="HTML",
                )
                await _mark_sent(session, user.telegram_id, today, "ai_week")
            except Exception:
                logger.exception("week DM failed user=%s", user.id)

        # Group batch — one message per active group (athletes = crew members)
        from app.services.crew import (
            crew_for_group_chat,
            crew_member_user_ids,
            ensure_crew_for_group,
        )

        targets = active_groups or groups
        for group in targets:
            wh = (
                group.week_digest_hour
                if group.week_digest_hour is not None
                else settings.week_digest_hour
            )
            wd = (
                group.week_digest_weekday
                if group.week_digest_weekday is not None
                else settings.week_digest_weekday
            )
            if now.hour != wh or today.weekday() != wd:
                continue
            if await _already_sent(session, group.chat_id, today, "ai_week_group"):
                continue
            crew = await crew_for_group_chat(session, group)
            if crew is None:
                crew = await ensure_crew_for_group(session, group)
                await session.commit()
            member_ids = await crew_member_user_ids(session, crew.id)
            group_athletes = [
                u for u in users if u.id in member_ids and wants_week_group(u)
            ]
            if not group_athletes:
                group_athletes = [u for u in users if u.id in member_ids]
            if not group_athletes:
                continue
            payload = await build_week_group_payload(session, athletes=group_athletes)
            raw = await request_coach(
                kind="week_group",
                athlete=payload,
                focus={"date": today.isoformat()},
                history=[],
                user_id=None,
                user_label="group",
                group_chat_id=group.id,
            )
            if not raw:
                continue
            try:
                body = (
                    f"{ui.ICO_NN} Недельный разбор команды "
                    f"({WEEKDAY_NAMES[today.weekday()]})\n\n{ui.coach_html(raw)}"
                )
                from app.services.broadcast_admin import send_with_divert

                await send_with_divert(
                    bot,
                    session,
                    intended_chat_id=group.chat_id,
                    intended_label=group.title or str(group.chat_id),
                    text=body,
                    parse_mode="HTML",
                )
                await _mark_sent(session, group.chat_id, today, "ai_week_group")
            except Exception:
                logger.exception("week group failed chat=%s", group.chat_id)


def digest_schedule_snapshot(settings: Settings | None = None) -> dict[str, Any]:
    s = settings or get_settings()
    return {
        "recap_hour": s.recap_hour,
        "week_digest_hour": s.week_digest_hour,
        "week_digest_weekday": s.week_digest_weekday,
        "week_digest_weekday_name": WEEKDAY_NAMES[s.week_digest_weekday % 7],
        "kinds": [
            "session",
            "session_group",
            "week",
            "week_group",
            "week_plan",
            "live_set",
            "article",
        ],
        "coming_soon": [
            "morning_hype",
            "skip_roast",
            "month_digest",
            "pr_alerts",
        ],
    }
