"""Admin-only agent tools for analysis and ops (kind=chat_admin)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import desc, func, or_, select
from sqlalchemy.orm import selectinload

from app import ui_copy as ui
from app.config import get_settings
from app.db.models import (
    AgentRun,
    CrewMember,
    NnCoachMemory,
    ProgramProposal,
    SessionStatus,
    User,
    WorkoutSession,
)
from app.services.agent.context import AgentContext
from app.services.agent.tools import Tool, _err, _ok
from app.services.crew import get_crew, list_crews
from app.services.history import list_athletes_missing_today, list_recent_sessions
from app.services.nn_client import get_nn_status, status_label
from app.services.nn_dialog import load_dialog_history
from app.services.nn_memory import MAX_MEMORY_LEN, list_memory_rows
from app.services.program_proposal import (
    compact_program,
    load_proposal_votes,
    snapshot_live,
)
from app.services.user_actions import list_actions

logger = logging.getLogger("gymflex.agent.admin")


def _today():
    return datetime.now(ZoneInfo(get_settings().timezone)).date()


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _user_brief(u: User) -> dict[str, Any]:
    return {
        "id": int(u.id),
        "tg": int(u.telegram_id),
        "name": u.display_name,
        "code": u.short_code,
        "onboarded": bool(u.onboarding_done),
        "admin": bool(u.is_admin),
        "active_crew_id": u.active_crew_id,
        "kg": u.body_weight,
        "exp_m": u.experience_months,
    }


def _fu(label: str, question: str) -> dict[str, str]:
    """One follow-up button for the admin button tree."""
    return {"t": (label or "")[:48], "q": (question or "")[:200]}


def _name_short(name: str | None, *, fallback: str = "?") -> str:
    raw = (name or "").strip() or fallback
    return raw.split()[0][:16]


async def _resolve_user(ctx: AgentContext, args: dict[str, Any]) -> User | None:
    uid = args.get("user_id")
    if uid is not None:
        try:
            return await ctx.session.get(User, int(uid))
        except (TypeError, ValueError):
            return None
    return None


async def admin_overview(ctx: AgentContext, _args: dict[str, Any]) -> dict[str, Any]:
    from app.services.agent.admin_context import build_admin_context

    data = await build_admin_context(ctx.session)
    followups: list[dict[str, str]] = []
    for p in (data.get("open_proposals") or [])[:3]:
        if not isinstance(p, dict) or p.get("id") is None:
            continue
        pid = int(p["id"])
        followups.append(
            _fu(f"Голосование #{pid}", f"детали предложения proposal_id={pid} — admin_get_proposal")
        )
        if p.get("status") == "voting":
            followups.append(
                _fu(f"Пинг #{pid}", f"пингни неголосовавших proposal_id={pid} — admin_ping_voters")
            )
    for u in (data.get("missing_today") or [])[:3]:
        if not isinstance(u, dict) or u.get("id") is None:
            continue
        short = _name_short(u.get("name"))
        followups.append(
            _fu(
                f"Карточка {short}",
                f"карточка юзера user_id={int(u['id'])} — admin_get_user",
            )
        )
    followups.append(
        _fu("Активные сессии", "активные тренировки — admin_active_sessions")
    )
    bot_errs = data.get("recent_bot_errors") or []
    if bot_errs or int((data.get("counts") or {}).get("bot_err_24h") or 0) > 0:
        followups.append(
            _fu("Ошибки бота", "последние вылеты хендлеров — admin_list_errors")
        )
        first = bot_errs[0] if bot_errs and isinstance(bot_errs[0], dict) else None
        if first and first.get("id") is not None:
            followups.append(
                _fu(
                    f"Ошибка #{int(first['id'])}",
                    f"разбери ошибку бота error_id={int(first['id'])} — admin_get_error",
                )
            )
    ctx.log("сводка админки")
    return _ok(**data, followups=followups[:9], panel="overview")


async def admin_find_user(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    q = str(args.get("query") or "").strip()
    if len(q) < 1:
        return _err("Укажи query (id, telegram_id, код или имя).")
    session = ctx.session
    users: list[User] = []
    if q.isdigit():
        n = int(q)
        by_id = await session.get(User, n)
        if by_id:
            users.append(by_id)
        by_tg = (
            await session.execute(select(User).where(User.telegram_id == n))
        ).scalar_one_or_none()
        if by_tg and (not users or by_tg.id != users[0].id):
            users.append(by_tg)
    needle = q.upper()
    rows = list(
        (
            await session.execute(
                select(User)
                .where(
                    or_(
                        User.short_code.ilike(f"%{needle}%"),
                        User.display_name.ilike(f"%{q}%"),
                    )
                )
                .order_by(User.id.asc())
                .limit(20)
            )
        )
        .scalars()
        .all()
    )
    seen = {u.id for u in users}
    for u in rows:
        if u.id not in seen:
            users.append(u)
            seen.add(u.id)
    briefs = [_user_brief(u) for u in users[:15]]
    followups = [
        _fu(
            f"Карточка {_name_short(b.get('name'))}",
            f"карточка юзера user_id={b['id']} — вызови admin_get_user",
        )
        for b in briefs[:4]
    ]
    ctx.log(f"поиск «{q[:40]}» → {len(users)}")
    return _ok(query=q, users=briefs, n=len(users), followups=followups)


async def admin_get_user(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    user = await _resolve_user(ctx, args)
    if user is None:
        return _err("user_id не найден.")
    members = list(
        (
            await ctx.session.execute(
                select(CrewMember)
                .where(CrewMember.user_id == user.id)
                .options(selectinload(CrewMember.crew))
            )
        )
        .scalars()
        .all()
    )
    crews = [
        {
            "id": int(m.crew_id),
            "name": m.crew.name if m.crew else None,
            "kind": str(getattr(m.crew.kind, "value", m.crew.kind) if m.crew else "?"),
        }
        for m in members
    ]
    finished_n = int(
        (
            await ctx.session.execute(
                select(func.count())
                .select_from(WorkoutSession)
                .where(
                    WorkoutSession.user_id == user.id,
                    WorkoutSession.status == SessionStatus.finished,
                )
            )
        ).scalar_one()
        or 0
    )
    mem_n = int(
        (
            await ctx.session.execute(
                select(func.count())
                .select_from(NnCoachMemory)
                .where(NnCoachMemory.user_id == user.id)
            )
        ).scalar_one()
        or 0
    )
    active = (
        await ctx.session.execute(
            select(WorkoutSession)
            .where(
                WorkoutSession.user_id == user.id,
                WorkoutSession.status == SessionStatus.active,
            )
            .order_by(desc(WorkoutSession.id))
            .limit(1)
        )
    ).scalar_one_or_none()
    short = _name_short(user.display_name)
    uid = int(user.id)
    active_cid = int(user.active_crew_id) if user.active_crew_id else None
    for c in crews:
        c["active"] = int(c["id"]) == active_cid
    followups = [
        _fu(
            f"История {short}",
            f"последние тренировки user_id={uid} — admin_user_history",
        ),
        _fu(
            f"Диалог {short}",
            f"диалог ИИ user_id={uid} — admin_user_dialog",
        ),
        _fu(
            f"Память {short}",
            f"память user_id={uid} — admin_user_memories",
        ),
    ]
    if active is not None:
        followups.insert(
            0,
            _fu(
                f"Сессия {short}",
                f"открой сессию session_id={int(active.id)} — admin_get_session",
            ),
        )
    # Program access / active: grant other crews, activate owned, revoke extras
    member_ids = {int(c["id"]) for c in crews}
    all_crews = await list_crews(ctx.session)
    for c in crews:
        cid = int(c["id"])
        if cid == active_cid:
            continue
        if len(followups) >= 9:
            break
        followups.append(
            _fu(
                f"★ {(c.get('name') or '?')[:16]}",
                f"черновик активной программы user_id={uid} crew_id={cid} "
                f"— admin_set_active_program",
            )
        )
    for c in all_crews:
        if int(c.id) in member_ids:
            continue
        if len(followups) >= 9:
            break
        followups.append(
            _fu(
                f"+ {(c.name or '?')[:16]}",
                f"черновик доступа user_id={uid} crew_id={int(c.id)} "
                f"enabled=true make_active=true — admin_set_program_access",
            )
        )
    if len(crews) > 1:
        for c in crews:
            if int(c["id"]) == active_cid:
                continue
            if len(followups) >= 9:
                break
            followups.append(
                _fu(
                    f"− {(c.get('name') or '?')[:16]}",
                    f"черновик отзыва доступа user_id={uid} crew_id={int(c['id'])} "
                    f"enabled=false — admin_set_program_access",
                )
            )
    ctx.log(f"юзер #{user.id}")
    return _ok(
        user=_user_brief(user),
        crews=crews,
        active_crew_id=active_cid,
        finished_sessions=finished_n,
        memories=mem_n,
        active_session_id=int(active.id) if active else None,
        created_at=_iso(user.created_at),
        followups=followups[:9],
        panel="user",
    )


async def admin_user_history(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    user = await _resolve_user(ctx, args)
    if user is None:
        return _err("user_id не найден.")
    limit = max(1, min(int(args.get("limit") or 10), 30))
    rows = await list_recent_sessions(ctx.session, user.id, limit=limit)
    out = []
    followups: list[dict[str, str]] = []
    short = _name_short(user.display_name)
    for s in rows:
        sid = int(s.id)
        day = str(s.session_date) if s.session_date else "?"
        out.append(
            {
                "id": sid,
                "date": day,
                "status": str(getattr(s.status, "value", s.status)),
                "tpl": getattr(getattr(s, "template", None), "name", None),
                "sets": len(s.sets or []) if hasattr(s, "sets") else None,
            }
        )
        if len(followups) < 5:
            followups.append(
                _fu(
                    f"Сессия {day[-5:] if len(day) >= 5 else day}",
                    f"открой сессию session_id={sid} юзера {short} — admin_get_session",
                )
            )
    followups.append(
        _fu(
            f"Карточка {short}",
            f"карточка юзера user_id={int(user.id)} — admin_get_user",
        )
    )
    ctx.log(f"история #{user.id}×{len(out)}")
    return _ok(
        user_id=int(user.id),
        sessions=out,
        followups=followups[:6],
    )


async def admin_get_session(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Open one workout session with sets grouped by exercise."""
    try:
        sid = int(args.get("session_id"))
    except (TypeError, ValueError):
        return _err("Нужен session_id.")
    ws = (
        await ctx.session.execute(
            select(WorkoutSession)
            .where(WorkoutSession.id == sid)
            .options(
                selectinload(WorkoutSession.user),
                selectinload(WorkoutSession.template),
                selectinload(WorkoutSession.sets),
            )
        )
    ).scalar_one_or_none()
    if ws is None:
        return _err("Сессия не найдена.")
    by_ex: dict[str, list[str]] = {}
    for s in ws.sets or []:
        name = (s.exercise_name or "?").strip() or "?"
        from app.services.progression import duration_of, format_segment

        bit = format_segment(
            int(s.reps or 0),
            float(s.weight or 0),
            duration_sec=duration_of(s),
        )
        if s.rpe_1_10 is not None:
            bit += f"@{int(s.rpe_1_10)}"
        by_ex.setdefault(name, []).append(bit)
    exercises = [
        {"name": n, "sets": " · ".join(parts), "n": len(parts)}
        for n, parts in by_ex.items()
    ]
    user = ws.user
    short = _name_short(user.display_name if user else None)
    uid = int(ws.user_id)
    age_h = None
    if ws.started_at is not None:
        started = ws.started_at
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        age_h = round(
            (datetime.now(timezone.utc) - started).total_seconds() / 3600.0, 1
        )
    followups = [
        _fu(
            f"Карточка {short}",
            f"карточка юзера user_id={uid} — admin_get_user",
        ),
        _fu(
            f"История {short}",
            f"последние тренировки user_id={uid} — admin_user_history",
        ),
        _fu(
            f"Посещаемость {short}",
            f"посещаемость user_id={uid} — admin_user_adherence",
        ),
    ]
    if str(getattr(ws.status, "value", ws.status)) == "active":
        followups.insert(
            0,
            _fu(
                f"Закрыть #{sid}",
                f"закрой сессию session_id={sid} — admin_close_session",
            ),
        )
    ctx.log(f"сессия #{sid}")
    return _ok(
        session={
            "id": sid,
            "user": _user_brief(user) if user else {"id": uid},
            "status": str(getattr(ws.status, "value", ws.status)),
            "date": str(ws.session_date) if ws.session_date else None,
            "started_at": _iso(ws.started_at),
            "finished_at": _iso(ws.finished_at),
            "age_hours": age_h,
            "template": getattr(ws.template, "name", None) if ws.template else None,
            "sets_n": len(ws.sets or []),
            "exercises": exercises,
        },
        followups=followups,
    )


async def admin_close_session(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Force-close any user's active workout session."""
    from app.db.models import SessionStatus
    from app.services.session_ops import close_session, session_brief

    try:
        sid = int(args.get("session_id") or args.get("id"))
    except (TypeError, ValueError):
        return _err("Нужен session_id.")
    as_status = None
    raw_st = args.get("as_status") or args.get("status")
    if raw_st in {"finished", "skipped"}:
        as_status = SessionStatus(raw_st)
    ws, err = await close_session(ctx.session, sid, as_status=as_status)
    if err and ws is None:
        return _err(err)
    if err and ws is not None and ws.status != SessionStatus.active:
        return _ok(session=session_brief(ws), note=err)
    if err:
        return _err(err)
    assert ws is not None
    brief = session_brief(ws)
    brief["user"] = _user_brief(ws.user) if ws.user else {"id": int(ws.user_id)}
    ctx.log(f"admin_close_session#{sid}")
    return _ok(
        session=brief,
        note=f"Сессия #{sid} → {getattr(ws.status, 'value', ws.status)}.",
        followups=[
            _fu("Активные", "активные тренировки — admin_active_sessions"),
        ],
        panel="sessions",
    )


async def admin_user_dialog(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    user = await _resolve_user(ctx, args)
    if user is None:
        return _err("user_id не найден.")
    limit = max(1, min(int(args.get("limit") or 12), 40))
    kind = str(args.get("kind") or "chat").strip() or None
    kinds = frozenset({kind}) if kind else None
    hist = await load_dialog_history(ctx.session, user.id, limit=limit, kinds=kinds)
    clipped = [
        {"role": h["role"], "content": (h["content"] or "")[:400]} for h in hist
    ]
    ctx.log(f"диалог #{user.id}×{len(clipped)}")
    return _ok(user_id=int(user.id), kind=kind, turns=clipped)


async def admin_user_memories(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    user = await _resolve_user(ctx, args)
    if user is None:
        return _err("user_id не найден.")
    rows = await list_memory_rows(ctx.session, user.id)
    ctx.log(f"память #{user.id}×{len(rows)}")
    return _ok(
        user_id=int(user.id),
        memories=[{"id": i, "text": t} for i, t in rows],
    )


async def admin_user_adherence(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    user = await _resolve_user(ctx, args)
    if user is None:
        return _err("user_id не найден.")
    from app.services.coach_context import build_coach_context

    athlete = await build_coach_context(ctx.session, user.id, kind="chat")
    ctx.log(f"посещаемость #{user.id}")
    return _ok(
        user_id=int(user.id),
        name=user.display_name,
        adherence=athlete.get("adherence"),
        plan_adherence=athlete.get("plan_adherence"),
    )


async def admin_list_crews(ctx: AgentContext, _args: dict[str, Any]) -> dict[str, Any]:
    crews = await list_crews(ctx.session)
    out = []
    for c in crews:
        n = int(
            (
                await ctx.session.execute(
                    select(func.count())
                    .select_from(CrewMember)
                    .where(CrewMember.crew_id == c.id)
                )
            ).scalar_one()
            or 0
        )
        out.append(
            {
                "id": int(c.id),
                "name": c.name,
                "kind": str(getattr(c.kind, "value", c.kind)),
                "members": n,
            }
        )
    followups = [
        _fu(
            (c.get("name") or f"#{c['id']}")[:28],
            f"тусовка crew_id={c['id']} — admin_get_crew",
        )
        for c in out
        if c.get("kind") == "group"
    ][:5]
    if out and len(followups) < 9:
        first = next((c for c in out if c.get("kind") == "group"), out[0])
        followups.append(
            _fu(
                "Выдать доступ",
                f"найди юзера и выдай доступ к crew_id={first['id']} "
                f"через admin_set_program_access (make_active=true)",
            )
        )
    ctx.log(f"тусовки×{len(out)}")
    return _ok(crews=out, followups=followups, panel="crews")


async def admin_get_crew(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        crew_id = int(args.get("crew_id"))
    except (TypeError, ValueError):
        return _err("Нужен crew_id.")
    crew = await get_crew(ctx.session, crew_id)
    if crew is None:
        return _err("Тусовка не найдена.")
    members = list(
        (
            await ctx.session.execute(
                select(CrewMember)
                .where(CrewMember.crew_id == crew_id)
                .options(selectinload(CrewMember.user))
            )
        )
        .scalars()
        .all()
    )
    people = [_user_brief(m.user) for m in members if m.user]
    snap = await snapshot_live(ctx.session, crew_id)
    prog = compact_program(snap)
    open_p = list(
        (
            await ctx.session.execute(
                select(ProgramProposal)
                .where(
                    ProgramProposal.crew_id == crew_id,
                    ProgramProposal.status.in_(("draft", "voting")),
                )
                .order_by(ProgramProposal.id.desc())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    followups: list[dict[str, str]] = [
        _fu(
            "Править программу",
            f"предложи правки программы crew_id={crew_id} и вызови "
            f"admin_edit_program — не спрашивай «Применить?» текстом",
        ),
        _fu(
            "Выдать доступ",
            f"найди юзера и выдай доступ к crew_id={crew_id} "
            f"через admin_set_program_access enabled=true make_active=true",
        ),
    ]
    for day in (prog.get("days") or [])[:3]:
        dname = str(day.get("name") or "день")[:18]
        dkey = day.get("day_key")
        if dkey:
            followups.append(
                _fu(
                    f"День {dname}",
                    f"покажи упражнения дня «{dname}» (day_key={dkey}) "
                    f"crew_id={crew_id}; при правке — admin_edit_program",
                )
            )
    for p in people[:3]:
        short = _name_short(p.get("name"))
        followups.append(
            _fu(
                f"Карточка {short}",
                f"карточка юзера user_id={int(p['id'])} — admin_get_user",
            )
        )
    for prop in open_p[:2]:
        followups.append(
            _fu(
                f"Голосование #{int(prop.id)}",
                f"детали предложения proposal_id={int(prop.id)} — admin_get_proposal",
            )
        )
    ctx.log(f"тусовка #{crew_id}")
    return _ok(
        crew={
            "id": int(crew.id),
            "name": crew.name,
            "kind": str(getattr(crew.kind, "value", crew.kind)),
        },
        members=people,
        program=prog,
        open_proposals=[
            {"id": int(p.id), "status": p.status} for p in open_p
        ],
        followups=followups[:9],
        panel="crews",
    )


async def admin_list_proposals(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    status = str(args.get("status") or "").strip() or None
    limit = max(1, min(int(args.get("limit") or 12), 40))
    q = (
        select(ProgramProposal)
        .options(
            selectinload(ProgramProposal.crew),
            selectinload(ProgramProposal.author),
            selectinload(ProgramProposal.votes),
        )
        .order_by(ProgramProposal.id.desc())
        .limit(limit)
    )
    if status:
        q = q.where(ProgramProposal.status == status)
    rows = list((await ctx.session.execute(q)).scalars().all())
    out = []
    followups: list[dict[str, str]] = []
    for p in rows:
        votes = {int(v.user_id): v.vote for v in (p.votes or [])}
        pid = int(p.id)
        out.append(
            {
                "id": pid,
                "status": p.status,
                "crew_id": int(p.crew_id),
                "crew": p.crew.name if p.crew else None,
                "author": p.author.display_name if p.author else None,
                "votes": votes,
                "created_at": _iso(p.created_at),
            }
        )
        if p.status in {"voting", "draft"} and len(followups) < 8:
            followups.append(
                _fu(
                    f"Голосование #{pid}",
                    f"детали предложения proposal_id={pid} — admin_get_proposal",
                )
            )
            if p.status == "voting":
                followups.append(
                    _fu(
                        f"Пинг #{pid}",
                        f"пингни неголосовавших proposal_id={pid} — admin_ping_voters",
                    )
                )
    ctx.log(f"предложения×{len(out)}")
    return _ok(proposals=out, followups=followups[:9], panel="votes")


async def admin_get_proposal(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        pid = int(args.get("proposal_id"))
    except (TypeError, ValueError):
        return _err("Нужен proposal_id.")
    p = (
        await ctx.session.execute(
            select(ProgramProposal)
            .where(ProgramProposal.id == pid)
            .options(
                selectinload(ProgramProposal.crew),
                selectinload(ProgramProposal.author),
                selectinload(ProgramProposal.votes),
            )
        )
    ).scalar_one_or_none()
    if p is None:
        return _err("Предложение не найдено.")
    votes = await load_proposal_votes(ctx.session, pid)
    try:
        voters = json.loads(p.voter_ids_json or "[]")
    except json.JSONDecodeError:
        voters = []
    waiting = [
        v.get("name") or v.get("id")
        for v in voters
        if isinstance(v, dict) and votes.get(int(v.get("id") or 0)) not in {"yes", "no"}
    ]
    try:
        diff = json.loads(p.diff_json or "{}")
    except json.JSONDecodeError:
        diff = {}
    followups: list[dict[str, str]] = []
    if p.status == "voting":
        followups.extend(
            [
                _fu(f"Пинг #{pid}", f"пингни неголосовавших proposal_id={pid} — admin_ping_voters"),
                _fu(
                    f"Черновик: принять #{pid}",
                    f"подготовь черновик форс принять proposal_id={pid} accept=true — admin_force_vote",
                ),
                _fu(
                    f"Черновик: отклонить #{pid}",
                    f"подготовь черновик форс отклонить proposal_id={pid} accept=false — admin_force_vote",
                ),
            ]
        )
    if p.status in {"draft", "voting"}:
        followups.append(
            _fu(
                f"Черновик: снять #{pid}",
                f"подготовь черновик отмены proposal_id={pid} — admin_cancel_proposal",
            )
        )
    followups.append(
        _fu(
            "Тусовка",
            f"тусовка crew_id={int(p.crew_id)} — admin_get_crew",
        )
    )
    ctx.log(f"предложение #{pid}")
    return _ok(
        id=int(p.id),
        status=p.status,
        crew_id=int(p.crew_id),
        crew=p.crew.name if p.crew else None,
        author=p.author.display_name if p.author else None,
        votes=votes,
        waiting=waiting,
        blurb=(p.blurb or "")[:500] or None,
        diff_lines=(diff.get("lines") or [])[:20],
        group_chat_id=p.group_chat_id,
        group_message_id=p.group_message_id,
        followups=followups[:9],
        panel="votes",
    )


async def admin_force_vote(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Stage force accept/reject — apply only after admin confirms the draft."""
    from app.services.agent.admin_ops import stage_op

    try:
        pid = int(args.get("proposal_id"))
    except (TypeError, ValueError):
        return _err("Нужен proposal_id.")
    accept = bool(args.get("accept"))
    verb = "принять и применить" if accept else "отклонить без применения"
    summary = f"Форс-голосование #{pid}: {verb}."
    draft = await stage_op(
        ctx.session,
        admin_user_id=int(ctx.user.id),
        action="force_vote",
        args={
            "proposal_id": pid,
            "accept": accept,
            "admin_label": ctx.user.display_name or "админ",
        },
        summary=summary,
    )
    ctx.op_draft_id = int(draft.id)
    ctx.log(f"черновик форс #{pid}")
    return _ok(
        staged=True,
        draft_id=int(draft.id),
        proposal_id=pid,
        accept=accept,
        summary=summary,
        message="Черновик готов — нажми «Применить» под ответом.",
        panel="votes",
    )


async def admin_cancel_proposal(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Stage cancel — apply after confirm."""
    from app.services.agent.admin_ops import stage_op

    try:
        pid = int(args.get("proposal_id"))
    except (TypeError, ValueError):
        return _err("Нужен proposal_id.")
    reason = str(args.get("reason") or "Снято админом.").strip()[:200]
    summary = f"Снять предложение #{pid}: {reason}"
    draft = await stage_op(
        ctx.session,
        admin_user_id=int(ctx.user.id),
        action="cancel_proposal",
        args={"proposal_id": pid, "reason": reason},
        summary=summary,
    )
    ctx.op_draft_id = int(draft.id)
    ctx.log(f"черновик отмены #{pid}")
    return _ok(
        staged=True,
        draft_id=int(draft.id),
        proposal_id=pid,
        reason=reason,
        summary=summary,
        message="Черновик готов — нажми «Применить» под ответом.",
        panel="votes",
    )


async def admin_ping_voters(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        pid = int(args.get("proposal_id"))
    except (TypeError, ValueError):
        return _err("Нужен proposal_id.")
    if ctx.bot is None:
        return _err("Бот недоступен для пинга.")
    p = await ctx.session.get(ProgramProposal, pid)
    if p is None or p.status != "voting":
        return _err("Голосование не активно.")
    if not p.group_chat_id or not p.group_message_id:
        return _err("Нет карточки в группе.")
    from app.handlers.proposal import _voters

    votes = await load_proposal_votes(ctx.session, pid)
    voters = _voters(p.voter_ids_json)
    waiting = [
        v["name"]
        for v in voters
        if votes.get(int(v["id"])) not in {"yes", "no"}
    ]
    if not waiting:
        return _ok(proposal_id=pid, waiting=[], message="Все уже проголосовали.")
    names = ", ".join(waiting[:8])
    if len(waiting) > 8:
        names += f" и ещё {len(waiting) - 8}"
    text = (
        f"🗳 Голосование по программе всё ещё открыто.\n"
        f"Ждём: {names}.\n"
        f"Нажмите «Да» или «Нет» в карточке выше."
    )
    try:
        await ctx.bot.send_message(
            int(p.group_chat_id),
            text,
            reply_to_message_id=int(p.group_message_id),
        )
    except Exception:
        await ctx.bot.send_message(int(p.group_chat_id), text)
    ctx.log(f"пинг голосования #{pid}")
    return _ok(proposal_id=pid, waiting=waiting, sent=True)


async def admin_move_member(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Stage move — apply after confirm. Collects all args in one draft."""
    from app.services.agent.admin_ops import stage_op

    try:
        uid = int(args.get("user_id"))
        src = int(args.get("from_crew_id"))
    except (TypeError, ValueError):
        return _err("Нужны user_id и from_crew_id.")
    dest_raw = args.get("to_crew_id")
    dest: int | None
    if dest_raw is None or dest_raw == "" or str(dest_raw).lower() in {"solo", "null"}:
        dest = None
        dest_label = "solo"
    else:
        try:
            dest = int(dest_raw)
        except (TypeError, ValueError):
            return _err("to_crew_id — число или null/solo.")
        dest_label = f"crew_id={dest}"
    user = await ctx.session.get(User, uid)
    if user is None:
        return _err("Юзер не найден.")
    short = _name_short(user.display_name)
    summary = f"Перенести {short} (user_id={uid}) из crew {src} → {dest_label}."
    draft = await stage_op(
        ctx.session,
        admin_user_id=int(ctx.user.id),
        action="move_member",
        args={"user_id": uid, "from_crew_id": src, "to_crew_id": dest},
        summary=summary,
    )
    ctx.op_draft_id = int(draft.id)
    ctx.log(f"черновик переноса #{uid}")
    return _ok(
        staged=True,
        draft_id=int(draft.id),
        summary=summary,
        message="Черновик переноса готов — нажми «Применить».",
        panel="crews",
    )


async def admin_add_memory(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.agent.admin_ops import stage_op

    user = await _resolve_user(ctx, args)
    if user is None:
        return _err("user_id не найден.")
    note = " ".join(str(args.get("text") or "").split()).strip()
    if len(note) < 2:
        return _err("Пустой text.")
    if len(note) > MAX_MEMORY_LEN:
        note = note[: MAX_MEMORY_LEN - 1] + "…"
    summary = f"Добавить память юзеру {_name_short(user.display_name)}: «{note[:120]}»"
    draft = await stage_op(
        ctx.session,
        admin_user_id=int(ctx.user.id),
        action="add_memory",
        args={"user_id": int(user.id), "text": note},
        summary=summary,
    )
    ctx.op_draft_id = int(draft.id)
    ctx.log(f"черновик памяти +#{user.id}")
    return _ok(
        staged=True,
        draft_id=int(draft.id),
        summary=summary,
        message="Черновик готов — нажми «Применить».",
        panel="user",
    )


async def admin_delete_memory(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.agent.admin_ops import stage_op

    user = await _resolve_user(ctx, args)
    if user is None:
        return _err("user_id не найден.")
    try:
        mid = int(args.get("memory_id"))
    except (TypeError, ValueError):
        return _err("Нужен memory_id.")
    row = await ctx.session.get(NnCoachMemory, mid)
    if row is None or int(row.user_id) != int(user.id):
        return _err("Память не найдена.")
    summary = (
        f"Удалить память #{mid} у {_name_short(user.display_name)}: "
        f"«{(row.content or '')[:80]}»"
    )
    draft = await stage_op(
        ctx.session,
        admin_user_id=int(ctx.user.id),
        action="delete_memory",
        args={"user_id": int(user.id), "memory_id": mid},
        summary=summary,
    )
    ctx.op_draft_id = int(draft.id)
    ctx.log(f"черновик памяти −#{mid}")
    return _ok(
        staged=True,
        draft_id=int(draft.id),
        summary=summary,
        message="Черновик готов — нажми «Применить».",
        panel="user",
    )


async def admin_clear_dialog(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.agent.admin_ops import stage_op

    user = await _resolve_user(ctx, args)
    if user is None:
        return _err("user_id не найден.")
    summary = (
        f"Очистить диалог ИИ у {_name_short(user.display_name)} "
        f"(user_id={int(user.id)})."
    )
    draft = await stage_op(
        ctx.session,
        admin_user_id=int(ctx.user.id),
        action="clear_dialog",
        args={"user_id": int(user.id)},
        summary=summary,
    )
    ctx.op_draft_id = int(draft.id)
    ctx.log(f"черновик очистки диалога #{user.id}")
    return _ok(
        staged=True,
        draft_id=int(draft.id),
        summary=summary,
        message="Черновик готов — нажми «Применить».",
        panel="user",
    )


async def admin_edit_program(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Stage crew program edit (reorder/move/add/remove/targets/schedule)."""
    from app.services.agent.admin_ops import stage_op
    from app.services.agent.admin_program_edit import apply_ops, program_sig
    from app.services.program_proposal import compute_diff, diff_is_empty

    try:
        crew_id = int(args.get("crew_id"))
    except (TypeError, ValueError):
        return _err("Нужен crew_id.")
    crew = await get_crew(ctx.session, crew_id)
    if crew is None:
        return _err("Тусовка не найдена.")
    ops = args.get("ops")
    if not isinstance(ops, list) or not ops:
        return _err("Нужен непустой ops[].")
    live = await snapshot_live(ctx.session, crew_id)
    draft, errors = apply_ops(live, ops)
    if errors:
        return _err("; ".join(errors)[:600])
    diff = compute_diff(live, draft)
    if diff_is_empty(diff):
        return _err("Изменений нет — программа уже такая.")
    lines = list(diff.get("lines") or [])
    n = len(lines)
    summary = f"Программа «{crew.name}»: {n} изм."
    draft_row = await stage_op(
        ctx.session,
        admin_user_id=int(ctx.user.id),
        action="program_edit",
        args={
            "crew_id": crew_id,
            "draft": draft,
            "base_sig": program_sig(live),
        },
        summary=summary,
    )
    ctx.op_draft_id = int(draft_row.id)
    ctx.log(f"черновик программы crew #{crew_id}")
    return _ok(
        staged=True,
        draft_id=int(draft_row.id),
        crew_id=crew_id,
        changes=lines[:20],
        program_after=compact_program(draft),
        message="Черновик готов — нажми «Применить» под ответом.",
        panel="crews",
    )


async def admin_set_program_access(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Stage grant/revoke of an existing solo/group program."""
    from app.services.agent.admin_ops import stage_op
    from app.services.crew import crew_ids_with_templates, is_member

    user = await _resolve_user(ctx, args)
    if user is None:
        return _err("user_id не найден.")
    try:
        crew_id = int(args.get("crew_id"))
    except (TypeError, ValueError):
        return _err("Нужен crew_id.")
    if "enabled" not in args:
        return _err("Нужен enabled=true|false.")
    enabled = bool(args.get("enabled"))
    # Granting access switches the program on unless the admin explicitly
    # passes make_active=false.
    if not enabled:
        make_active = False
    elif "make_active" not in args:
        make_active = True
    else:
        make_active = bool(args.get("make_active"))
    crew = await get_crew(ctx.session, crew_id)
    if crew is None:
        return _err("Программа не найдена.")
    short = _name_short(user.display_name)
    kind = str(getattr(crew.kind, "value", crew.kind))
    member = await is_member(ctx.session, crew_id, int(user.id))
    if enabled and member and not make_active:
        return _err(f"У {short} уже есть доступ к «{crew.name}».")
    if not enabled and not member:
        return _err(f"У {short} и так нет доступа к «{crew.name}».")
    if not enabled:
        total = int(
            (
                await ctx.session.execute(
                    select(func.count())
                    .select_from(CrewMember)
                    .where(CrewMember.user_id == int(user.id))
                )
            ).scalar_one()
            or 0
        )
        if total <= 1:
            return _err("Это единственная программа — сначала выдай другую.")
    warn = ""
    if enabled and make_active:
        filled = await crew_ids_with_templates(ctx.session, [crew_id])
        if crew_id not in filled:
            warn = " (нет дней — активная может откатиться к группе)"
    verb = "выдать" if enabled else "забрать"
    summary = (
        f"{verb.capitalize()} доступ {short} → «{crew.name}» ({kind})"
        + (", ★ активная" if make_active else "")
        + warn
    )
    draft = await stage_op(
        ctx.session,
        admin_user_id=int(ctx.user.id),
        action="program_access",
        args={
            "user_id": int(user.id),
            "crew_id": crew_id,
            "enabled": enabled,
            "make_active": make_active,
        },
        summary=summary,
    )
    ctx.op_draft_id = int(draft.id)
    ctx.log(f"черновик доступа #{user.id}→{crew_id}")
    return _ok(
        staged=True,
        draft_id=int(draft.id),
        summary=summary,
        message="Черновик готов — нажми «Применить».",
        panel="user",
    )


async def admin_set_active_program(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Stage making an already-accessible program active for a user."""
    from app.services.agent.admin_ops import stage_op
    from app.services.crew import crew_ids_with_templates, is_member

    user = await _resolve_user(ctx, args)
    if user is None:
        return _err("user_id не найден.")
    try:
        crew_id = int(args.get("crew_id"))
    except (TypeError, ValueError):
        return _err("Нужен crew_id.")
    crew = await get_crew(ctx.session, crew_id)
    if crew is None:
        return _err("Программа не найдена.")
    if not await is_member(ctx.session, crew_id, int(user.id)):
        return _err("Сначала выдай доступ (admin_set_program_access).")
    if int(user.active_crew_id or 0) == crew_id:
        return _err("Уже активная программа.")
    short = _name_short(user.display_name)
    warn = ""
    filled = await crew_ids_with_templates(ctx.session, [crew_id])
    if crew_id not in filled:
        warn = " (нет дней — может откатиться к группе)"
    summary = f"★ Активная для {short}: «{crew.name}»{warn}"
    draft = await stage_op(
        ctx.session,
        admin_user_id=int(ctx.user.id),
        action="set_active_program",
        args={"user_id": int(user.id), "crew_id": crew_id},
        summary=summary,
    )
    ctx.op_draft_id = int(draft.id)
    ctx.log(f"черновик активной #{user.id}→{crew_id}")
    return _ok(
        staged=True,
        draft_id=int(draft.id),
        summary=summary,
        message="Черновик готов — нажми «Применить».",
        panel="user",
    )


async def admin_missing_today(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    crew_id = args.get("crew_id")
    cid = int(crew_id) if crew_id is not None else None
    missing = await list_athletes_missing_today(
        ctx.session, _today(), template_id=None, crew_id=cid
    )
    briefs = [_user_brief(u) for u in missing]
    followups = [
        _fu(
            f"Карточка {_name_short(b.get('name'))}",
            f"карточка юзера user_id={int(b['id'])} — admin_get_user",
        )
        for b in briefs[:6]
    ]
    ctx.log(f"не залогировали×{len(missing)}")
    return _ok(
        date=str(_today()),
        crew_id=cid,
        missing=briefs,
        n=len(missing),
        followups=followups,
        panel="missing",
    )


async def admin_usage_summary(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.coach_usage import usage_dynamics

    days = max(1, min(int(args.get("days") or 7), 30))
    data = await usage_dynamics(ctx.session, days=days)
    by_kind = data.get("by_kind") or []
    by_user = data.get("by_user") or []
    slim = {
        "days": days,
        "day_keys": data.get("day_keys"),
        "total_calls": data.get("total_calls"),
        "by_kind": [
            {
                "key": s.get("key"),
                "label": s.get("label"),
                "total": s.get("total"),
                "unit": s.get("unit"),
            }
            for s in by_kind[:12]
        ],
        "top_users": [
            {
                "label": s.get("label"),
                "total": s.get("total"),
                "unit": s.get("unit"),
            }
            for s in by_user[:12]
        ],
    }
    ctx.log(f"usage {days}d")
    return _ok(**slim)


async def admin_list_usage(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.coach_usage import list_usage_logs

    limit = max(1, min(int(args.get("limit") or 10), 20))
    rows, total = await list_usage_logs(ctx.session, offset=0, limit=limit)
    ctx.log(f"usage logs×{len(rows)}")
    return _ok(total=total, logs=rows)


async def admin_list_agent_runs(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.agent_runs import list_agent_runs

    limit = max(1, min(int(args.get("limit") or 10), 30))
    only_fail = bool(args.get("failures_only"))
    if only_fail:
        rows = list(
            (
                await ctx.session.execute(
                    select(AgentRun)
                    .where(AgentRun.status != "ok")
                    .order_by(desc(AgentRun.id))
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        total = len(rows)
    else:
        rows, total = await list_agent_runs(ctx.session, offset=0, limit=limit)
    out = [
        {
            "id": int(r.id),
            "user": r.user_label,
            "kind": r.kind,
            "status": r.status,
            "error": (r.error or "")[:120] or None,
            "q": (r.question or "")[:100] or None,
            "tools": len(json.loads(r.steps_json or "[]") or [])
            if r.steps_json
            else 0,
            "ms": r.elapsed_ms,
        }
        for r in rows
    ]
    ctx.log(f"agent runs×{len(out)}")
    return _ok(total=total, runs=out)


async def admin_get_agent_run(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.agent_runs import get_agent_run

    try:
        rid = int(args.get("run_id"))
    except (TypeError, ValueError):
        return _err("Нужен run_id.")
    row = await get_agent_run(ctx.session, rid)
    if row is None:
        return _err("Run не найден.")
    try:
        steps = json.loads(row.steps_json or "[]")
    except json.JSONDecodeError:
        steps = []
    ctx.log(f"agent run #{rid}")
    return _ok(
        id=int(row.id),
        user=row.user_label,
        kind=row.kind,
        status=row.status,
        error=row.error,
        question=(row.question or "")[:2000],
        actions=json.loads(row.actions_json or "[]") if row.actions_json else [],
        steps=steps[:40],
        final=(row.final_text or "")[:1500],
        ctx_chars=row.ctx_chars,
        elapsed_ms=row.elapsed_ms,
    )


async def admin_list_errors(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Unhandled handler crashes (bot_error_logs), not NN/agent."""
    from app.services.bot_errors import (
        format_errors_list_html,
        list_bot_errors,
        row_to_slim,
    )

    limit = max(1, min(int(args.get("limit") or 12), 30))
    since_raw = args.get("since_hours")
    since_hours: int | None
    try:
        since_hours = int(since_raw) if since_raw is not None else 48
    except (TypeError, ValueError):
        since_hours = 48
    if since_hours is not None and since_hours <= 0:
        since_hours = None
    rows, total = await list_bot_errors(
        ctx.session, limit=limit, since_hours=since_hours
    )
    out = [row_to_slim(r) for r in rows]
    uids = {int(r.user_id) for r in rows if r.user_id is not None}
    user_names: dict[int, str] = {}
    if uids:
        for u in (
            await ctx.session.execute(select(User).where(User.id.in_(uids)))
        ).scalars().all():
            user_names[int(u.id)] = u.display_name or f"#{u.id}"
    ctx.admin_card_html = format_errors_list_html(
        rows, total=total, since_hours=since_hours, user_names=user_names
    )
    followups: list[dict[str, str]] = []
    for r in rows[:5]:
        followups.append(
            _fu(
                f"Ошибка #{r.id}",
                f"разбери ошибку бота error_id={int(r.id)} — admin_get_error",
            )
        )
    if out:
        followups.append(
            _fu(
                "Очистить все",
                "удали все ошибки бота — admin_clear_errors",
            )
        )
        followups.append(
            _fu("Ошибки агента", "ошибки агента — admin_list_agent_runs(failures_only=true)")
        )
        followups.append(
            _fu("Ошибки NN", "ошибки NN — admin_list_usage / admin_usage_summary")
        )
    ctx.log(f"bot errors×{len(out)}")
    return _ok(
        total=total,
        since_hours=since_hours,
        errors=out,
        followups=followups,
        panel="errors",
        note=(
            "Карточка уже показана админу. В ответе — 1–3 строки: корень/фикс. "
            "Не повторяй список и traceback. Это хендлеры, не NN/агент. "
            "Удалить одну — admin_delete_error; все — admin_clear_errors."
        ),
    )


async def admin_delete_error(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Delete one bot_error_logs row by id."""
    from app.services.bot_errors import delete_bot_error

    try:
        eid = int(args.get("error_id") or args.get("id"))
    except (TypeError, ValueError):
        return _err("Нужен error_id.")
    ok = await delete_bot_error(ctx.session, eid)
    if not ok:
        return _err("Ошибка не найдена.")
    ctx.log(f"deleted bot error #{eid}")
    return _ok(
        deleted_id=eid,
        followups=[
            _fu("Список ошибок", "покажи последние ошибки бота — admin_list_errors"),
        ],
        panel="errors",
        note=f"Удалена ошибка #{eid}.",
    )


async def admin_clear_errors(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Delete all bot errors, or only older than older_than_hours."""
    from app.services.bot_errors import clear_bot_errors

    older_raw = args.get("older_than_hours")
    older: int | None = None
    if older_raw is not None:
        try:
            older = int(older_raw)
        except (TypeError, ValueError):
            return _err("older_than_hours — целое число часов.")
        if older <= 0:
            older = None
    n = await clear_bot_errors(ctx.session, older_than_hours=older)
    ctx.log(f"cleared bot errors×{n}")
    note = (
        f"Удалено {n} ошибок старше {older}ч."
        if older is not None
        else f"Удалено {n} ошибок бота."
    )
    return _ok(
        deleted=n,
        older_than_hours=older,
        followups=[
            _fu("Список ошибок", "покажи последние ошибки бота — admin_list_errors"),
        ],
        panel="errors",
        note=note,
    )


async def admin_get_error(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.bot_errors import (
        format_error_detail_html,
        get_bot_error,
        row_to_detail,
    )

    try:
        eid = int(args.get("error_id"))
    except (TypeError, ValueError):
        return _err("Нужен error_id.")
    row = await get_bot_error(ctx.session, eid)
    if row is None:
        return _err("Ошибка не найдена.")
    detail = row_to_detail(row)
    user_name = None
    if row.user_id is not None:
        u = await ctx.session.get(User, int(row.user_id))
        if u is not None:
            user_name = u.display_name
    ctx.admin_card_html = format_error_detail_html(row, user_name=user_name)
    followups = [
        _fu("Список ошибок", "покажи последние ошибки бота — admin_list_errors"),
        _fu(
            f"Удалить #{eid}",
            f"удали ошибку бота error_id={eid} — admin_delete_error",
        ),
    ]
    if row.user_id is not None:
        followups.append(
            _fu(
                f"Юзер #{row.user_id}",
                f"карточка юзера user_id={int(row.user_id)} — admin_get_user",
            )
        )
    ctx.log(f"bot error #{eid}")
    return _ok(
        **detail,
        followups=followups,
        panel="errors",
        explain_hint=(
            "Карточка с фактами уже на экране. Коротко по-русски: корень и фикс "
            "(1–4 строки). Не копируй traceback целиком."
        ),
    )


async def admin_list_bug_reports(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.bug_reports import list_bug_reports, row_to_slim

    limit = max(1, min(int(args.get("limit") or 15), 40))
    status_raw = args.get("status")
    status = str(status_raw).strip() if status_raw is not None else "open"
    if status not in {"open", "closed", "all"}:
        status = "open"
    filter_status = None if status == "all" else status
    rows, total = await list_bug_reports(
        ctx.session, limit=limit, status=filter_status
    )
    out = [row_to_slim(r) for r in rows]
    uids = {int(r.user_id) for r in rows}
    user_names: dict[int, str] = {}
    if uids:
        for u in (
            await ctx.session.execute(select(User).where(User.id.in_(uids)))
        ).scalars().all():
            user_names[int(u.id)] = u.display_name or f"#{u.id}"
    lines = [
        f"<b>🐛 Баг-репорты</b> · {status} · всего <code>{total}</code>",
        "",
    ]
    if not out:
        lines.append("Пока пусто.")
    for r in rows:
        name = user_names.get(int(r.user_id), f"#{r.user_id}")
        lines.append(
            f"#{int(r.id)} · {ui.esc(name)} · <code>{ui.esc(r.kind)}</code>\n"
            f"  {ui.esc((r.title or '')[:80])}"
        )
    ctx.admin_card_html = "\n".join(lines)
    followups: list[dict[str, str]] = []
    for r in rows[:6]:
        followups.append(
            _fu(
                f"Баг #{r.id}",
                f"детали баг-репорта id={int(r.id)} — admin_get_bug_report",
            )
        )
    ctx.log(f"bug reports×{len(out)}")
    return _ok(
        total=total,
        status=status,
        reports=out,
        followups=followups,
        panel="bugs",
    )


async def admin_get_bug_report(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.bug_reports import get_bug_report, row_to_detail

    try:
        rid = int(args.get("id") if args.get("id") is not None else args.get("report_id"))
    except (TypeError, ValueError):
        return _err("Нужен id.")
    row = await get_bug_report(ctx.session, rid)
    if row is None:
        return _err("Репорт не найден.")
    detail = row_to_detail(row)
    u = await ctx.session.get(User, int(row.user_id))
    name = (u.display_name if u else None) or f"#{row.user_id}"
    ctx_preview = detail.get("context")
    ctx_line = ""
    if isinstance(ctx_preview, dict):
        bits = []
        if ctx_preview.get("group_title"):
            bits.append(f"группа={ctx_preview['group_title']}")
        if ctx_preview.get("active_session_id"):
            bits.append(f"session={ctx_preview['active_session_id']}")
        if ctx_preview.get("active_crew_id"):
            bits.append(f"crew={ctx_preview['active_crew_id']}")
        if bits:
            ctx_line = " · ".join(bits)
    lines = [
        f"<b>🐛 Баг #{int(row.id)}</b> · <code>{ui.esc(row.status)}</code>",
        f"от {ui.esc(name)} · <code>{ui.esc(row.kind)}</code>",
        "",
        f"<b>{ui.esc(row.title or '')}</b>",
        ui.esc(row.description or ""),
    ]
    if ctx_line:
        lines.extend(["", f"<i>{ui.esc(ctx_line)}</i>"])
    ctx.admin_card_html = "\n".join(lines)
    followups = [
        _fu("Список багов", "открытые баг-репорты — admin_list_bug_reports"),
        _fu(
            f"Юзер #{row.user_id}",
            f"карточка юзера user_id={int(row.user_id)} — admin_get_user",
        ),
    ]
    if row.status == "open":
        followups.append(
            _fu(
                "Закрыть",
                f"закрой баг-репорт id={int(row.id)} — admin_close_bug_report",
            )
        )
    ctx.log(f"bug report #{rid}")
    return _ok(
        **detail,
        user_name=name,
        followups=followups,
        panel="bugs",
    )


async def admin_close_bug_report(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.bug_reports import close_bug_report, row_to_slim

    try:
        rid = int(args.get("id") if args.get("id") is not None else args.get("report_id"))
    except (TypeError, ValueError):
        return _err("Нужен id.")
    row = await close_bug_report(
        ctx.session, rid, admin_user_id=int(ctx.user.id)
    )
    if row is None:
        return _err("Репорт не найден.")
    await ctx.session.flush()
    ctx.log(f"close bug #{rid}")
    return _ok(
        **row_to_slim(row),
        followups=[
            _fu("Список багов", "открытые баг-репорты — admin_list_bug_reports"),
        ],
        panel="bugs",
        message=f"Баг #{rid} закрыт.",
    )


async def admin_action_logs(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    uid = args.get("user_id")
    user_id = int(uid) if uid is not None else None
    limit = max(1, min(int(args.get("limit") or 15), 40))
    rows, total = await list_actions(
        ctx.session, user_id=user_id, offset=0, limit=limit
    )
    slim = []
    for r in rows:
        slim.append(
            {
                "id": r["id"],
                "user_id": r["user_id"],
                "name": r.get("name"),
                "action": r.get("action"),
                "label": r.get("label"),
                "detail": (r.get("detail") or "")[:160] or None,
                "at": _iso(r.get("created_at")),
            }
        )
    ctx.log(f"action logs×{len(slim)}")
    return _ok(total=total, actions=slim)


async def admin_active_sessions(ctx: AgentContext, _args: dict[str, Any]) -> dict[str, Any]:
    rows = list(
        (
            await ctx.session.execute(
                select(WorkoutSession)
                .where(WorkoutSession.status == SessionStatus.active)
                .options(selectinload(WorkoutSession.user))
                .order_by(desc(WorkoutSession.id))
                .limit(30)
            )
        )
        .scalars()
        .all()
    )
    now = datetime.now(timezone.utc)
    out = []
    followups: list[dict[str, str]] = []
    # Prefer stale sessions first for drill-down buttons
    ranked = sorted(
        rows,
        key=lambda s: (s.started_at or now),
    )
    for s in rows:
        age_h = None
        if s.started_at is not None:
            started = s.started_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            age_h = round((now - started).total_seconds() / 3600.0, 1)
        out.append(
            {
                "id": int(s.id),
                "user": _user_brief(s.user) if s.user else None,
                "started_at": _iso(s.started_at),
                "date": str(s.session_date) if s.session_date else None,
                "age_hours": age_h,
            }
        )
    for s in ranked:
        if len(followups) >= 8:
            break
        short = _name_short(s.user.display_name if s.user else None)
        followups.append(
            _fu(
                f"Сессия {short}",
                f"открой сессию session_id={int(s.id)} — admin_get_session",
            )
        )
        if len(followups) < 10:
            followups.append(
                _fu(
                    f"Закрыть {short}",
                    f"закрой сессию session_id={int(s.id)} — admin_close_session",
                )
            )
        if s.user and len(followups) < 9:
            followups.append(
                _fu(
                    f"Карточка {short}",
                    f"карточка юзера user_id={int(s.user.id)} — admin_get_user",
                )
            )
    # dedupe by q, keep order
    seen: set[str] = set()
    uniq: list[dict[str, str]] = []
    for b in followups:
        if b["q"] in seen:
            continue
        seen.add(b["q"])
        uniq.append(b)
    ctx.log(f"активные сессии×{len(out)}")
    return _ok(
        sessions=out,
        n=len(out),
        followups=uniq[:9],
        panel="sessions",
    )


async def admin_nn_status(ctx: AgentContext, _args: dict[str, Any]) -> dict[str, Any]:
    try:
        st = await get_nn_status()
        label = status_label(st)
    except Exception as exc:
        return _err(f"NN status: {exc}")
    from app.services.llm_providers import get_active_provider_id

    pid = await get_active_provider_id()
    ctx.log("nn status")
    return _ok(status=label, provider=pid)


async def admin_search_exercises(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.archive import list_archive_visible
    from app.services.archive import name_key as _nk

    q = str(args.get("query") or "").strip()
    if len(q) < 2:
        return _err("query слишком короткий.")
    items = await list_archive_visible(ctx.session, viewer_user_id=int(ctx.user.id))
    key = _nk(q)
    hits = []
    for a in items:
        name = a.name or ""
        if key in _nk(name) or q.lower() in name.lower():
            hits.append(
                {
                    "id": int(a.id),
                    "name": name,
                    "machine": getattr(a, "machine_name", None),
                }
            )
        if len(hits) >= 20:
            break
    ctx.log(f"каталог «{q[:30]}»×{len(hits)}")
    return _ok(query=q, exercises=hits)


async def admin_compare_users(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    raw = args.get("user_ids") or []
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.split(",") if x.strip()]
    ids: list[int] = []
    for x in raw:
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            continue
    ids = ids[:5]
    if len(ids) < 2:
        return _err("Нужно минимум 2 user_ids.")
    weeks = max(1, min(int(args.get("weeks") or 4), 12))
    since = (_today() - timedelta(weeks=weeks))
    out = []
    for uid in ids:
        user = await ctx.session.get(User, uid)
        if user is None:
            out.append({"user_id": uid, "error": "not found"})
            continue
        n = int(
            (
                await ctx.session.execute(
                    select(func.count())
                    .select_from(WorkoutSession)
                    .where(
                        WorkoutSession.user_id == uid,
                        WorkoutSession.session_date >= since,
                        WorkoutSession.status == SessionStatus.finished,
                    )
                )
            ).scalar_one()
            or 0
        )
        out.append(
            {
                "user": _user_brief(user),
                "finished_sessions": n,
                "per_week": round(n / weeks, 2),
            }
        )
    ctx.log(f"compare {ids}")
    return _ok(weeks=weeks, users=out)


def _quota_snap_dict(snap) -> dict[str, Any]:
    return {
        "scope": snap.scope.kind,
        "id": snap.scope.id,
        "enabled": snap.enabled,
        "month": snap.month,
        "limit": snap.limit,
        "pack": snap.pack,
        "used": snap.used,
        "remaining": snap.remaining,
        "override": snap.override,
        "short": f"{snap.scope.kind}:{snap.scope.id} used={snap.used} "
        f"limit={snap.limit}+pack={snap.pack} left={snap.remaining}",
    }


async def admin_quota_status(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.ai_quota import QuotaScope, snapshot_for, top_burned_this_month

    uid = args.get("user_id")
    cid = args.get("crew_id")
    if uid is None and cid is None:
        top = await top_burned_this_month(ctx.session, limit=8)
        ctx.log("quota top")
        return _ok(**top)
    if uid is not None and cid is not None:
        return _err("Укажи либо user_id, либо crew_id.")
    if uid is not None:
        scope = QuotaScope("user", int(uid))
    else:
        scope = QuotaScope("crew", int(cid))
    snap = await snapshot_for(ctx.session, scope)
    ctx.log(f"quota {scope.kind}:{scope.id}")
    return _ok(**_quota_snap_dict(snap))


async def admin_set_quota_limit(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.ai_quota import QuotaScope, set_month_limit

    uid = args.get("user_id")
    cid = args.get("crew_id")
    if (uid is None) == (cid is None):
        return _err("Укажи ровно один: user_id или crew_id.")
    raw = args.get("limit")
    if raw is None or str(raw).strip() in {"", "-", "null", "default", "None"}:
        value: int | None = None
    else:
        try:
            value = max(0, int(raw))
        except (TypeError, ValueError):
            return _err("limit — целое или null.")
    scope = (
        QuotaScope("user", int(uid))
        if uid is not None
        else QuotaScope("crew", int(cid))
    )
    try:
        snap = await set_month_limit(ctx.session, scope, value)
    except ValueError as exc:
        return _err(str(exc))
    ctx.log(f"quota limit {scope.kind}:{scope.id}→{value}")
    return _ok(**_quota_snap_dict(snap))


async def admin_grant_quota_pack(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.ai_quota import QuotaScope, grant_pack

    uid = args.get("user_id")
    cid = args.get("crew_id")
    if (uid is None) == (cid is None):
        return _err("Укажи ровно один: user_id или crew_id.")
    try:
        amount = int(args.get("amount"))
    except (TypeError, ValueError):
        return _err("amount — целое (можно отрицательное).")
    reason = str(args.get("reason") or "admin_tool")[:80]
    scope = (
        QuotaScope("user", int(uid))
        if uid is not None
        else QuotaScope("crew", int(cid))
    )
    try:
        snap = await grant_pack(ctx.session, scope, amount, reason=reason)
    except ValueError as exc:
        return _err(str(exc))
    ctx.log(f"quota pack {scope.kind}:{scope.id}{amount:+d}")
    return _ok(**_quota_snap_dict(snap))


_EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}

ADMIN_TOOLS: list[Tool] = [
    Tool(
        "admin_overview",
        "Сводка админки: счётчики, открытые голосования, кто не залогировал, ошибки.",
        _EMPTY_SCHEMA,
        admin_overview,
    ),
    Tool(
        "admin_find_user",
        "Найти юзера по id / telegram_id / коду / фрагменту имени.",
        {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        admin_find_user,
    ),
    Tool(
        "admin_get_user",
        "Карточка юзера: профиль, тусовки, число тренировок и memories.",
        {
            "type": "object",
            "properties": {"user_id": {"type": "integer"}},
            "required": ["user_id"],
        },
        admin_get_user,
    ),
    Tool(
        "admin_user_history",
        "Последние тренировки юзера.",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer"},
                "limit": {"type": "integer"},
            },
            "required": ["user_id"],
        },
        admin_user_history,
    ),
    Tool(
        "admin_get_session",
        "Открыть одну тренировку: подходы по упражнениям, возраст сессии.",
        {
            "type": "object",
            "properties": {"session_id": {"type": "integer"}},
            "required": ["session_id"],
        },
        admin_get_session,
    ),
    Tool(
        "admin_close_session",
        "Закрыть любую активную сессию (finished если есть подходы, иначе skipped).",
        {
            "type": "object",
            "properties": {
                "session_id": {"type": "integer"},
                "id": {"type": "integer"},
                "as_status": {
                    "type": "string",
                    "enum": ["finished", "skipped"],
                },
            },
            "required": ["session_id"],
        },
        admin_close_session,
    ),
    Tool(
        "admin_user_dialog",
        "История диалога юзера с ИИ (kind по умолчанию chat).",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer"},
                "limit": {"type": "integer"},
                "kind": {"type": "string"},
            },
            "required": ["user_id"],
        },
        admin_user_dialog,
    ),
    Tool(
        "admin_user_memories",
        "Постоянные заметки (coach memory) юзера.",
        {
            "type": "object",
            "properties": {"user_id": {"type": "integer"}},
            "required": ["user_id"],
        },
        admin_user_memories,
    ),
    Tool(
        "admin_user_adherence",
        "Посещаемость и plan_adherence юзера.",
        {
            "type": "object",
            "properties": {"user_id": {"type": "integer"}},
            "required": ["user_id"],
        },
        admin_user_adherence,
    ),
    Tool(
        "admin_list_crews",
        "Список тусовок с числом участников.",
        _EMPTY_SCHEMA,
        admin_list_crews,
    ),
    Tool(
        "admin_get_crew",
        "Тусовка: участники, программа, открытые предложения.",
        {
            "type": "object",
            "properties": {"crew_id": {"type": "integer"}},
            "required": ["crew_id"],
        },
        admin_get_crew,
    ),
    Tool(
        "admin_list_proposals",
        "Список предложений программ (можно фильтр status).",
        {
            "type": "object",
            "properties": {
                "status": {"type": "string"},
                "limit": {"type": "integer"},
            },
        },
        admin_list_proposals,
    ),
    Tool(
        "admin_get_proposal",
        "Детали предложения: голоса, кто ждёт, diff.",
        {
            "type": "object",
            "properties": {"proposal_id": {"type": "integer"}},
            "required": ["proposal_id"],
        },
        admin_get_proposal,
    ),
    Tool(
        "admin_force_vote",
        "Админ-форс: принять (accept=true, применить программу) или отклонить голосование.",
        {
            "type": "object",
            "properties": {
                "proposal_id": {"type": "integer"},
                "accept": {"type": "boolean"},
            },
            "required": ["proposal_id", "accept"],
        },
        admin_force_vote,
        mutates=True,
    ),
    Tool(
        "admin_cancel_proposal",
        "Снять draft/voting предложение без применения.",
        {
            "type": "object",
            "properties": {
                "proposal_id": {"type": "integer"},
                "reason": {"type": "string"},
            },
            "required": ["proposal_id"],
        },
        admin_cancel_proposal,
        mutates=True,
    ),
    Tool(
        "admin_ping_voters",
        "Пинг в группу: напомнить кто ещё не проголосовал.",
        {
            "type": "object",
            "properties": {"proposal_id": {"type": "integer"}},
            "required": ["proposal_id"],
        },
        admin_ping_voters,
        mutates=True,
    ),
    Tool(
        "admin_move_member",
        "Переместить юзера из from_crew_id в to_crew_id (null/solo = в личную).",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer"},
                "from_crew_id": {"type": "integer"},
                "to_crew_id": {"type": ["integer", "null", "string"]},
            },
            "required": ["user_id", "from_crew_id"],
        },
        admin_move_member,
        mutates=True,
    ),
    Tool(
        "admin_add_memory",
        "Добавить coach-memory юзеру.",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer"},
                "text": {"type": "string"},
            },
            "required": ["user_id", "text"],
        },
        admin_add_memory,
        mutates=True,
    ),
    Tool(
        "admin_delete_memory",
        "Удалить memory по id.",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer"},
                "memory_id": {"type": "integer"},
            },
            "required": ["user_id", "memory_id"],
        },
        admin_delete_memory,
        mutates=True,
    ),
    Tool(
        "admin_clear_dialog",
        "Очистить историю диалога ИИ у юзера.",
        {
            "type": "object",
            "properties": {"user_id": {"type": "integer"}},
            "required": ["user_id"],
        },
        admin_clear_dialog,
        mutates=True,
    ),
    Tool(
        "admin_edit_program",
        (
            "Правка программы тусовки → ЧЕРНОВИК (применится кнопкой). "
            "ops — список операций; ex_key/day_key бери из admin_get_crew "
            "(можно и имя). op: reorder{day_key, order:[ex_key…]} | "
            "move_exercise{ex_key, to_day_key?, position(1-based)?} | "
            "remove_exercise{ex_key} | rename_exercise{ex_key, name} | "
            "set_targets{ex_key, sets?, reps_min?, reps_max?, step?} | "
            "add_exercise{day_key, name, sets, reps_min, reps_max, step?, position?} | "
            "rename_day{day_key, name} | set_schedule{weekday 0=Пн, day_key|null}."
        ),
        {
            "type": "object",
            "properties": {
                "crew_id": {"type": "integer"},
                "ops": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "op": {"type": "string"},
                            "day_key": {"type": "string"},
                            "ex_key": {"type": "string"},
                            "from_day_key": {"type": "string"},
                            "to_day_key": {"type": "string"},
                            "order": {"type": "array", "items": {"type": "string"}},
                            "position": {"type": "integer"},
                            "name": {"type": "string"},
                            "sets": {"type": "integer"},
                            "reps_min": {"type": "integer"},
                            "reps_max": {"type": "integer"},
                            "step": {"type": "number"},
                            "weekday": {"type": "integer"},
                        },
                        "required": ["op"],
                    },
                },
            },
            "required": ["crew_id", "ops"],
        },
        admin_edit_program,
        mutates=True,
    ),
    Tool(
        "admin_set_program_access",
        (
            "Выдать или забрать доступ юзеру к существующей программе "
            "(group или solo) → ЧЕРНОВИК. other memberships не трогает. "
            "make_active=true при выдаче сразу делает её активной."
        ),
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer"},
                "crew_id": {"type": "integer"},
                "enabled": {"type": "boolean"},
                "make_active": {"type": "boolean"},
            },
            "required": ["user_id", "crew_id", "enabled"],
        },
        admin_set_program_access,
        mutates=True,
    ),
    Tool(
        "admin_set_active_program",
        (
            "Сделать программу активной для юзера → ЧЕРНОВИК. "
            "Юзер уже должен иметь доступ (иначе admin_set_program_access)."
        ),
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer"},
                "crew_id": {"type": "integer"},
            },
            "required": ["user_id", "crew_id"],
        },
        admin_set_active_program,
        mutates=True,
    ),
    Tool(
        "admin_missing_today",
        "Кто сегодня не залогировал (опционально crew_id).",
        {
            "type": "object",
            "properties": {"crew_id": {"type": "integer"}},
        },
        admin_missing_today,
    ),
    Tool(
        "admin_usage_summary",
        "Сводка нагрузки NN за N дней.",
        {
            "type": "object",
            "properties": {"days": {"type": "integer"}},
        },
        admin_usage_summary,
    ),
    Tool(
        "admin_list_usage",
        "Последние запросы к ИИ.",
        {
            "type": "object",
            "properties": {"limit": {"type": "integer"}},
        },
        admin_list_usage,
    ),
    Tool(
        "admin_list_agent_runs",
        "Последние ходы агента; failures_only=true — только ошибки.",
        {
            "type": "object",
            "properties": {
                "limit": {"type": "integer"},
                "failures_only": {"type": "boolean"},
            },
        },
        admin_list_agent_runs,
    ),
    Tool(
        "admin_get_agent_run",
        "Детали одного agent run (tools, ответ, ошибка).",
        {
            "type": "object",
            "properties": {"run_id": {"type": "integer"}},
            "required": ["run_id"],
        },
        admin_get_agent_run,
    ),
    Tool(
        "admin_list_errors",
        "Последние вылеты хендлеров бота (не NN/агент). since_hours по умолчанию 48.",
        {
            "type": "object",
            "properties": {
                "limit": {"type": "integer"},
                "since_hours": {"type": "integer"},
            },
        },
        admin_list_errors,
    ),
    Tool(
        "admin_get_error",
        "Детали одной ошибки бота: traceback, callback/text, handler — для объяснения.",
        {
            "type": "object",
            "properties": {"error_id": {"type": "integer"}},
            "required": ["error_id"],
        },
        admin_get_error,
    ),
    Tool(
        "admin_delete_error",
        "Удалить одну ошибку бота (вылет хендлера) по error_id. Сразу, без черновика.",
        {
            "type": "object",
            "properties": {
                "error_id": {"type": "integer"},
                "id": {"type": "integer"},
            },
        },
        admin_delete_error,
    ),
    Tool(
        "admin_clear_errors",
        "Удалить все ошибки бота (или только старше older_than_hours). Сразу, без черновика.",
        {
            "type": "object",
            "properties": {
                "older_than_hours": {"type": "integer"},
            },
        },
        admin_clear_errors,
    ),
    Tool(
        "admin_list_bug_reports",
        "Баг-репорты юзеров (report_bug). status=open|closed|all, по умолчанию open.",
        {
            "type": "object",
            "properties": {
                "limit": {"type": "integer"},
                "status": {"type": "string"},
            },
        },
        admin_list_bug_reports,
    ),
    Tool(
        "admin_get_bug_report",
        "Детали баг-репорта: описание + context (чат, сессия, хвост диалога).",
        {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "report_id": {"type": "integer"},
            },
        },
        admin_get_bug_report,
    ),
    Tool(
        "admin_close_bug_report",
        "Закрыть баг-репорт по id (сразу, без черновика).",
        {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "report_id": {"type": "integer"},
            },
        },
        admin_close_bug_report,
    ),
    Tool(
        "admin_action_logs",
        "Лог действий бота (опционально user_id).",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer"},
                "limit": {"type": "integer"},
            },
        },
        admin_action_logs,
    ),
    Tool(
        "admin_active_sessions",
        "Активные тренировки прямо сейчас.",
        _EMPTY_SCHEMA,
        admin_active_sessions,
    ),
    Tool(
        "admin_nn_status",
        "Статус нейросети и активный провайдер.",
        _EMPTY_SCHEMA,
        admin_nn_status,
    ),
    Tool(
        "admin_search_exercises",
        "Поиск упражнений в каталоге/архиве.",
        {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        admin_search_exercises,
    ),
    Tool(
        "admin_compare_users",
        "Сравнить посещаемость 2–5 юзеров за N недель.",
        {
            "type": "object",
            "properties": {
                "user_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                },
                "weeks": {"type": "integer"},
            },
            "required": ["user_ids"],
        },
        admin_compare_users,
    ),
    Tool(
        "admin_quota_status",
        "Лимит ИИ: статус user/crew (used/limit/pack/left) или топ за месяц.",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer"},
                "crew_id": {"type": "integer"},
            },
        },
        admin_quota_status,
    ),
    Tool(
        "admin_set_quota_limit",
        "Задать месячный лимит ИИ юзеру или тусовке (limit=null → дефолт).",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer"},
                "crew_id": {"type": "integer"},
                "limit": {"type": ["integer", "null"]},
            },
        },
        admin_set_quota_limit,
    ),
    Tool(
        "admin_grant_quota_pack",
        "Начислить/списать пакет ИИ (добавка к потолку, не сгорает с месяцем).",
        {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer"},
                "crew_id": {"type": "integer"},
                "amount": {"type": "integer"},
                "reason": {"type": "string"},
            },
            "required": ["amount"],
        },
        admin_grant_quota_pack,
    ),
]

from app.services.agent.admin_bcast_tools import BCAST_PROGRESS_RU, BCAST_TOOLS  # noqa: E402

ADMIN_TOOLS.extend(BCAST_TOOLS)

ADMIN_TOOL_NAMES: frozenset[str] = frozenset(t.name for t in ADMIN_TOOLS)
ADMIN_TOOLS_BY_NAME: dict[str, Tool] = {t.name: t for t in ADMIN_TOOLS}

ADMIN_TOOL_PROGRESS_RU: dict[str, str] = {
    "admin_overview": "сводка",
    "admin_find_user": "ищу юзера",
    "admin_get_user": "карточка юзера",
    "admin_user_history": "история тренировок",
    "admin_get_session": "открываю сессию",
    "admin_close_session": "закрываю сессию",
    "admin_user_dialog": "диалог ИИ",
    "admin_user_memories": "память",
    "admin_user_adherence": "посещаемость",
    "admin_list_crews": "тусовки",
    "admin_get_crew": "тусовка",
    "admin_list_proposals": "голосования",
    "admin_get_proposal": "предложение",
    "admin_force_vote": "форс голоса",
    "admin_cancel_proposal": "снимаю предложение",
    "admin_ping_voters": "пинг голосующих",
    "admin_move_member": "перенос",
    "admin_add_memory": "пишу память",
    "admin_delete_memory": "удаляю память",
    "admin_clear_dialog": "чищу диалог",
    "admin_edit_program": "черновик программы",
    "admin_set_program_access": "черновик доступа",
    "admin_set_active_program": "черновик активной",
    "admin_missing_today": "кто не залогировал",
    "admin_usage_summary": "нагрузка NN",
    "admin_list_usage": "логи NN",
    "admin_list_agent_runs": "ходы агента",
    "admin_get_agent_run": "детали хода",
    "admin_list_errors": "ошибки бота",
    "admin_get_error": "детали ошибки",
    "admin_delete_error": "удаляю ошибку",
    "admin_clear_errors": "чищу ошибки",
    "admin_list_bug_reports": "баг-репорты",
    "admin_get_bug_report": "детали бага",
    "admin_close_bug_report": "закрываю баг",
    "admin_action_logs": "лог действий",
    "admin_active_sessions": "активные сессии",
    "admin_nn_status": "статус NN",
    "admin_search_exercises": "каталог",
    "admin_compare_users": "сравнение",
    "admin_quota_status": "лимит ИИ",
    "admin_set_quota_limit": "ставлю лимит ИИ",
    "admin_grant_quota_pack": "пакет ИИ",
}
ADMIN_TOOL_PROGRESS_RU.update(BCAST_PROGRESS_RU)

ADMIN_PROMPT_BLOCK = """
## Админ-чат Gymflex
Ты — операционный ассистент админа бота. Стиль: кратко, по делу, цифры из tools.
JSON в начале — обзор; детали ТОЛЬКО через admin_* tools.

Правила:
1) Сначала tool, потом ответ. Не выдумывай id / голоса / имена.
2) Мутации (force_vote, cancel, move, clear_dialog, memory, program_edit,
   program_access, set_active_program, статьи/дайджесты, send_message) —
   только по явной просьбе → ЧЕРНОВИК; применение — кнопкой «Применить».
3) Правка программы ЛЮБОЙ тусовки: admin_get_crew → admin_edit_program.
   НЕ спрашивай «Применить?» текстом — сразу tool.
4) Доступ к программе (solo/group): admin_set_program_access(user_id, crew_id,
   enabled, make_active?). Активная: admin_set_active_program(user_id, crew_id).
5) Перед force_vote / cancel — уточни id, если его нет в контексте.
6) Не трогай API-ключи, удаление юзеров/бэкапов.
7) Рассылки: admin_list_broadcasts / admin_get_broadcast; создать/править/
   слот/получатели/удалить/форс — admin_*_broadcast*; divert —
   admin_set_bcast_divert; дайджесты — admin_list_digest_jobs /
   admin_force_digest / cancel|restore_digest_today.
   group_chat_id = id строки group_chat (не Telegram chat_id).
8) Сообщения: admin_list_chats → admin_send_message (черновик);
   статус/ответ — admin_list_outbound / admin_get_outbound.
9) Ответ в Telegram: короткие блоки ## / ** / списки.
10) Сессию по id — admin_get_session(session_id=…); закрыть — admin_close_session.
11) Кнопки-дерево бот соберёт из followups — в GF_BTNS не дублируй те же id.
12) «Ошибка бота / сбой / вылет» — admin_list_errors / admin_get_error;
    удалить — admin_delete_error / admin_clear_errors;
    короткий вывод, без копипаста traceback.
13) Баг-репорты юзеров (report_bug) — admin_list_bug_reports /
    admin_get_bug_report / admin_close_bug_report; не путать с вылетами хендлеров.
14) Лимиты ИИ (Tokenn quota / месяц): admin_quota_status(user_id|crew_id);
    admin_set_quota_limit; admin_grant_quota_pack. Без id — топ burned.
""".strip()
