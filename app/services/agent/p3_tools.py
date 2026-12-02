"""P2/P3 agent tools: batch edit, withdraw, revert, today, progress, log_set."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import desc, func, select
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.db.models import (
    CrewDayOverride,
    Difficulty,
    SessionSet,
    SessionStatus,
    WorkoutSession,
    WorkoutTemplate,
)
from app.services.agent.context import AgentContext
from app.services.agent.drafts import draft_dict, open_draft_for_crew, save_draft_dict
from app.services.agent.keys import find_exercise, template_index
from app.services.archive import find_archive_for_name, name_key
from app.services.exercise_replace import set_session_replacement
from app.services.program_changelog import list_program_changes
from app.services.program_proposal import (
    cancel_open_proposals,
    delete_exercise,
    open_proposal,
    rename_exercise,
    set_day,
    snapshot_live,
)


def _ok(**payload: Any) -> dict[str, Any]:
    return {"ok": True, **payload}


def _err(msg: str) -> dict[str, Any]:
    return {"ok": False, "error": msg}


def _today() -> date:
    tz = ZoneInfo(get_settings().timezone)
    return datetime.now(tz).date()


async def _active_session(ctx: AgentContext) -> WorkoutSession | None:
    q = (
        select(WorkoutSession)
        .where(
            WorkoutSession.user_id == ctx.user.id,
            WorkoutSession.status == SessionStatus.active,
        )
        .options(
            selectinload(WorkoutSession.template).selectinload(WorkoutTemplate.exercises),
            selectinload(WorkoutSession.sets),
        )
        .order_by(WorkoutSession.id.desc())
        .limit(1)
    )
    return (await ctx.session.execute(q)).scalar_one_or_none()


async def edit_draft(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Run several draft mutations in one step: ops=[{op, ...}, ...]."""
    from app.services.agent import tools as T

    ops = args.get("ops")
    if not isinstance(ops, list) or not ops:
        return _err("Нужен непустой ops: [{op, ...}, ...].")
    allowed = {
        "add_day",
        "rename_day",
        "delete_day",
        "add_exercise",
        "update_exercise",
        "remove_exercise",
        "replace_exercise",
        "move_exercise",
        "set_superset",
        "clear_superset",
        "set_schedule",
        "set_schedule_mode",
        "reorder_days",
    }
    handlers = {
        "add_day": T._add_day,
        "rename_day": T._rename_day,
        "delete_day": T._delete_day,
        "add_exercise": T._add_exercise,
        "update_exercise": T._update_exercise,
        "remove_exercise": T._remove_exercise,
        "replace_exercise": T._replace_exercise,
        "move_exercise": T._move_exercise,
        "set_superset": T._set_superset,
        "clear_superset": T._clear_superset,
        "set_schedule": T._set_schedule,
        "set_schedule_mode": T._set_schedule_mode,
        "reorder_days": T._reorder_days,
    }
    results: list[dict[str, Any]] = []
    for raw in ops[:24]:
        if not isinstance(raw, dict):
            results.append({"ok": False, "error": "op не объект"})
            continue
        op = str(raw.get("op") or raw.get("name") or "").strip()
        if op not in allowed:
            results.append({"ok": False, "op": op, "error": f"нельзя в batch: {op}"})
            continue
        out = await handlers[op](ctx, raw)
        results.append({"op": op, **out})
        if not out.get("ok"):
            break
    ok_n = sum(1 for r in results if r.get("ok"))
    ctx.log(f"edit_draft({ok_n}/{len(results)})")
    return _ok(results=results, applied=ok_n, total=len(results))


async def withdraw_vote_change(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    crew_id = ctx.resolve_crew_id(args.get("crew_id"))
    if crew_id is None:
        return _err("Нет программы.")
    if not await ctx.can_access_crew(crew_id):
        return _err("Нет доступа.")
    pending = await open_proposal(ctx.session, crew_id)
    if pending is None:
        return _err("Открытого голосования нет.")
    author_ok = pending.author_user_id == ctx.user.id
    admin_ok = bool(getattr(ctx.user, "is_program_admin", False) or getattr(ctx.user, "is_admin", False))
    if not author_ok and not admin_ok:
        return _err("Снять голосование может автор предложения.")
    from aiogram import Bot

    bot = args.get("_bot")  # optional; cancel without bot still closes DB row
    cancelled = await cancel_open_proposals(
        ctx.session,
        crew_id,
        bot=bot if isinstance(bot, Bot) else None,
        reason="Голосование снято автором.",
    )
    ctx.log(f"withdraw_vote({cancelled})")
    return _ok(cancelled=cancelled, proposal_id=int(pending.id))


async def revert_last_change(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Best-effort undo of the latest athlete-facing program change → open draft + submit."""
    crew_id = ctx.resolve_crew_id(args.get("crew_id"))
    if crew_id is None:
        return _err("Нет программы.")
    if not await ctx.can_access_crew(crew_id):
        return _err("Нет доступа.")
    items = await list_program_changes(
        ctx.session, crew_id=crew_id, limit=5, athlete_facing=True
    )
    if not items:
        return _err("Нечего откатывать — журнал пуст.")
    last = items[-1]
    action = str(last.get("action") or "")
    row = await open_draft_for_crew(ctx.session, ctx.user.id, crew_id)
    ctx.draft = row
    data = draft_dict(row)
    detail = str(last.get("detail") or "")
    ex_name = str(last.get("ex") or "")
    tpl_name = str(last.get("tpl") or "")

    def _find_tpl() -> int | None:
        if tpl_name:
            ti = template_index(data, tpl_name)
            if ti is not None:
                return ti
        for i, t in enumerate(data.get("templates") or []):
            if str(t.get("name") or "") == tpl_name:
                return i
        return 0 if data.get("templates") else None

    msg = None
    if action == "ex.add" and ex_name:
        found = find_exercise(data, ex_name)
        if found:
            ti, ei, _ = found
            msg = delete_exercise(data, ti, ei)
        else:
            return _err(f"Не нашёл «{ex_name}» для отката добавления.")
    elif action == "ex.rename" and ex_name and "→" in detail:
        # detail like "Старое → Новое"
        parts = [p.strip().strip("«»\"'") for p in detail.split("→", 1)]
        if len(parts) == 2:
            new_name, old_name = parts[1], parts[0]
            # after rename, exercise has new name; revert to old
            found = find_exercise(data, new_name) or find_exercise(data, ex_name)
            if found:
                ti, ei, _ = found
                msg = rename_exercise(data, ti, ei, old_name)
            else:
                return _err("Не нашёл упражнение для отката переименования.")
        else:
            return _err("Не разобрал detail переименования.")
    elif action == "ex.remove" and ex_name:
        ti = _find_tpl()
        if ti is None:
            return _err("Нет шаблона для восстановления.")
        from app.services.program_proposal import add_exercise

        msg = add_exercise(data, ti, ex_name, 3, 8, 12, 2.5)
    elif action in {"sched.set", "sched.clear"} and last.get("wd") is not None:
        wd = int(last["wd"])
        if action == "sched.clear":
            # was cleared — can't know prior without detail; leave rest
            msg = set_day(data, wd, None)
        else:
            # undo set → rest
            msg = set_day(data, wd, None)
    else:
        return _err(
            f"Автооткат для «{action}» не поддержан. "
            "Скажи явно: что вернуть (день / упражнение)."
        )
    if msg:
        return _err(msg)
    save_draft_dict(row, data)
    from app.services.agent.tools import _submit_draft

    sub = await _submit_draft(ctx, {})
    ctx.log(f"revert_last({action})")
    return _ok(reverted=last, submit=sub)


async def override_today(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Set today's workout to a day_key or rest (null) without changing weekly schedule."""
    crew_id = ctx.resolve_crew_id(args.get("crew_id"))
    if crew_id is None:
        return _err("Нет программы.")
    if not await ctx.can_access_crew(crew_id):
        return _err("Нет доступа.")
    from app.services.rotation import MODE_ROTATION, crew_mode, next_rotation_template

    if await crew_mode(ctx.session, crew_id) == MODE_ROTATION:
        nxt = await next_rotation_template(
            ctx.session, user_id=ctx.user.id, crew_id=crew_id
        )
        who = nxt.name if nxt else "не задан"
        return _err(
            "Это ротация: следующий день у каждого свой "
            f"(у тебя сейчас «{who}»). "
            "Разовая замена на всю тусовку не ставится — другой день выбирается "
            "в «Тренировка» / «Сегодня»."
        )
    today = _today()
    day_key = args.get("day_key")
    template_id: int | None = None
    label = "отдых"
    if day_key not in (None, "", "null", "rest", "отдых"):
        live = await snapshot_live(ctx.session, crew_id)
        ti = template_index(live, str(day_key))
        if ti is None:
            return _err("День не найден (day_key / имя).")
        tpl = live["templates"][ti]
        # resolve live_id from key id:N
        key = str(tpl.get("key") or "")
        if key.startswith("id:"):
            try:
                template_id = int(key.split(":", 1)[1])
            except ValueError:
                template_id = None
        if template_id is None:
            row = (
                await ctx.session.execute(
                    select(WorkoutTemplate).where(
                        WorkoutTemplate.crew_id == crew_id,
                        WorkoutTemplate.name == str(tpl.get("name") or ""),
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return _err("Не смог сопоставить шаблон.")
            template_id = int(row.id)
        label = str(tpl.get("name") or label)
    existing = (
        await ctx.session.execute(
            select(CrewDayOverride).where(
                CrewDayOverride.crew_id == crew_id,
                CrewDayOverride.override_date == today,
            )
        )
    ).scalar_one_or_none()
    if existing:
        existing.template_id = template_id
        existing.created_by_user_id = ctx.user.id
    else:
        ctx.session.add(
            CrewDayOverride(
                crew_id=crew_id,
                override_date=today,
                template_id=template_id,
                created_by_user_id=ctx.user.id,
            )
        )
    await ctx.session.flush()
    ctx.log(f"override_today→{label}")
    return _ok(date=today.isoformat(), day=label, template_id=template_id)


async def replace_today_exercise(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Session-only swap (machine busy). Needs active workout session."""
    ws = await _active_session(ctx)
    if ws is None:
        return _err("Нет активной тренировки — начни сессию, потом замени упражнение.")
    old_name = str(args.get("ex_key") or args.get("name") or "").strip()
    new_name = str(args.get("new_name") or "").strip()
    if len(old_name) < 2 or len(new_name) < 2:
        return _err("Нужны ex_key/name и new_name.")
    exercises = list((ws.template.exercises if ws.template else []) or [])
    target = None
    want = name_key(old_name)
    for ex in exercises:
        if name_key(ex.name) == want or old_name.lower() in (ex.name or "").lower():
            target = ex
            break
    if target is None:
        return _err(f"В сегодняшней сессии нет «{old_name}».")
    archive = await find_archive_for_name(
        ctx.session,
        new_name,
        viewer_user_id=ctx.user.id,
        crew_id=ctx.user.active_crew_id,
    )
    set_session_replacement(
        ws,
        original_exercise_id=int(target.id),
        name=new_name,
        archive_id=int(archive.id) if archive else None,
    )
    ctx.log(f"replace_today(«{target.name}»→«{new_name}»)")
    return _ok(
        session_id=ws.id,
        old_name=target.name,
        new_name=new_name,
        note="Только на эту сессию; программа не менялась.",
    )


async def get_progress_summary(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    weeks = max(1, min(int(args.get("weeks") or 4), 12))
    tz = ZoneInfo(get_settings().timezone)
    since = (datetime.now(tz) - timedelta(weeks=weeks)).date()
    q = (
        select(WorkoutSession)
        .where(
            WorkoutSession.user_id == ctx.user.id,
            WorkoutSession.session_date >= since,
            WorkoutSession.status == SessionStatus.finished,
        )
        .options(selectinload(WorkoutSession.sets))
        .order_by(WorkoutSession.session_date.desc())
    )
    sessions = list((await ctx.session.execute(q)).scalars().all())
    by_ex: dict[str, dict[str, Any]] = {}
    total_vol = 0.0
    for ws in sessions:
        for s in ws.sets or []:
            vol = float(s.volume or 0) or (float(s.weight or 0) * int(s.reps or 0))
            total_vol += vol
            name = s.exercise_name or "?"
            slot = by_ex.setdefault(
                name, {"name": name, "sets": 0, "max_kg": 0.0, "best": None}
            )
            slot["sets"] += 1
            kg = float(s.weight or 0)
            dur = getattr(s, "duration_sec", None)
            if dur:
                prev = (slot.get("best") or {}).get("sec") or 0
                if int(dur) >= int(prev):
                    slot["best"] = {"sec": int(dur), "date": str(ws.session_date)}
                continue
            if kg >= float(slot["max_kg"]):
                slot["max_kg"] = kg
                slot["best"] = {"kg": kg, "reps": int(s.reps or 0), "date": str(ws.session_date)}
    top = sorted(by_ex.values(), key=lambda x: -float(x["max_kg"]))[:12]
    return _ok(
        weeks=weeks,
        sessions=len(sessions),
        volume=round(total_vol, 1),
        top_lifts=top,
        attendance_per_week=round(len(sessions) / weeks, 2),
        note="Только текущий спикер. Рейтинг тусовки — get_crew_attendance.",
    )


async def get_crew_attendance(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Schedule attendance ranks for the crew (same math as group rating UI)."""
    from app.services.streaks import ATTEND_WINDOW_DAYS, collect_attendance_ranks

    crew_id = ctx.resolve_crew_id(args.get("crew_id"))
    if crew_id is None:
        return _err("Нет crew_id — укажи или открой чат тусовки.")
    if not await ctx.can_access_crew(crew_id):
        return _err("Нет доступа к этой тусовке.")
    try:
        window = int(args.get("window_days") or ATTEND_WINDOW_DAYS)
    except (TypeError, ValueError):
        window = ATTEND_WINDOW_DAYS
    window = max(7, min(window, 90))
    rows = await collect_attendance_ranks(
        ctx.session, crew_id=int(crew_id), window_days=window
    )
    payload = [
        {
            "user_id": r.user_id,
            "name": r.label,
            "code": r.code,
            "logged": r.logged,
            "scheduled": r.scheduled,
            "pct": round(r.pct, 1) if r.pct is not None else None,
            "finished": r.finished,
            "streak": r.streak,
        }
        for r in rows
    ]
    ctx.log(f"crew_attendance(crew={crew_id}, n={len(payload)})")
    return _ok(
        crew_id=int(crew_id),
        window_days=window,
        athletes=payload,
        total=len(payload),
    )


async def log_set(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Log one set into the active session: name + kg + reps, or seconds for a hold."""
    from app.services.progression import is_timed
    from app.services.timed_migrate import is_timed_name

    ws = await _active_session(ctx)
    if ws is None:
        return _err("Нет активной тренировки — сначала начни сессию в боте.")
    name = str(args.get("name") or "").strip()
    if len(name) < 2:
        return _err("Укажи name упражнения.")
    exercises = list((ws.template.exercises if ws.template else []) or [])
    ex = None
    want = name_key(name)
    for row in exercises:
        if name_key(row.name) == want or name.lower() in (row.name or "").lower():
            ex = row
            break
    timed = bool((ex and is_timed(ex)) or is_timed_name(name) or args.get("seconds") is not None)
    if timed:
        raw = args.get("seconds") if args.get("seconds") is not None else args.get("reps")
        try:
            seconds = int(raw)
        except (TypeError, ValueError):
            return _err("Для упражнения на время нужны seconds (или reps как секунды).")
        if not 1 <= seconds <= 3600:
            return _err("Секунды вне диапазона 1…3600.")
        kg = 0.0
        reps = 0
        duration_sec = seconds
    else:
        duration_sec = None
        try:
            kg = float(args.get("kg") if args.get("kg") is not None else args.get("weight"))
            reps = int(args.get("reps"))
        except (TypeError, ValueError):
            return _err("Нужны kg и reps числами.")
        if not (0 <= kg <= 1000 and 1 <= reps <= 100):
            return _err("kg/reps вне диапазона.")
    # next set_number for this exercise
    ex_id = int(ex.id) if ex else None
    existing_nums = [
        int(s.set_number or 0)
        for s in (ws.sets or [])
        if (ex_id and s.exercise_id == ex_id)
        or (not ex_id and name_key(s.exercise_name) == want)
    ]
    set_number = (max(existing_nums) + 1) if existing_nums else 1
    ctx.session.add(
        SessionSet(
            session_id=ws.id,
            exercise_id=ex_id,
            exercise_name=(ex.name if ex else name)[:128],
            reps=reps,
            weight=kg,
            sets_count=1,
            difficulty=Difficulty.normal,
            volume=0.0 if duration_sec else max(reps, 1) * kg,
            duration_sec=duration_sec,
            set_number=set_number,
            drop_index=0,
        )
    )
    await ctx.session.flush()
    label = f"{duration_sec} с" if duration_sec else f"{kg}×{reps}"
    ctx.log(f"log_set(«{name}» {label})")
    return _ok(
        session_id=ws.id,
        name=ex.name if ex else name,
        kg=kg,
        reps=reps,
        seconds=duration_sec,
        set_number=set_number,
    )
