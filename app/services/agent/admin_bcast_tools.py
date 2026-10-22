"""Admin-chat tools: broadcasts (articles/digests) + outbound messages."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app.db.models import GroupChat, User
from app.services.agent.admin_ops import stage_op
from app.services.agent.context import AgentContext
from app.services.agent.tools import Tool, _err, _ok


def _fu(label: str, question: str) -> dict[str, str]:
    return {"t": (label or "")[:48], "q": (question or "")[:200]}


def _name_short(name: str | None, *, fallback: str = "?") -> str:
    raw = (name or "").strip() or fallback
    return raw.split()[0][:16]


async def _stage(
    ctx: AgentContext,
    *,
    action: str,
    args: dict[str, Any],
    summary: str,
    panel: str = "bcast",
) -> dict[str, Any]:
    draft = await stage_op(
        ctx.session,
        admin_user_id=int(ctx.user.id),
        action=action,
        args=args,
        summary=summary,
    )
    ctx.op_draft_id = int(draft.id)
    ctx.log(summary[:80])
    return _ok(
        staged=True,
        draft_id=int(draft.id),
        summary=summary,
        message="Черновик готов — нажми «Применить».",
        panel=panel,
        followups=[],
    )


# --- read ---


async def admin_list_broadcasts(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import articles as art
    from app.services.broadcast_admin import get_test_dm_telegram_id
    from app.services.scheduled_tasks import list_today_jobs

    topics = await art.list_topics(ctx.session)
    hour = await art.get_slot_hour(ctx.session)
    divert = await get_test_dm_telegram_id(ctx.session)
    jobs = await list_today_jobs(ctx.session)
    pending = [t for t in topics if art.topic_is_pending(t)]
    items = []
    for t in topics[:20]:
        items.append(
            {
                "id": int(t.id),
                "title": t.title,
                "pending": art.topic_is_pending(t),
                "active": bool(t.active),
                "slot": art.topic_schedule_label(t, hour=hour),
                "dest": art.topic_dest_summary(t),
            }
        )
    followups = [
        _fu(f"Статья #{t.id}", f"детали статьи topic_id={t.id} — admin_get_broadcast")
        for t in pending[:4]
    ]
    followups.append(_fu("Слоты", "календарь слотов статей — admin_list_broadcast_slots"))
    followups.append(_fu("Задачи сегодня", "дайджесты сегодня — admin_list_digest_jobs"))
    ctx.log(f"рассылки×{len(items)}")
    return _ok(
        articles=items,
        pending_n=len(pending),
        divert_tg=divert,
        today_jobs=[
            {
                "kind": j.kind,
                "title": j.title,
                "hour": j.hour,
                "status": j.status,
                "status_label": j.status_label,
            }
            for j in jobs
        ],
        followups=followups[:9],
        panel="bcast",
    )


async def admin_get_broadcast(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import articles as art

    try:
        tid = int(args.get("topic_id"))
    except (TypeError, ValueError):
        return _err("Нужен topic_id.")
    t = await art.get_topic(ctx.session, tid)
    if t is None:
        return _err("Статья не найдена.")
    hour = await art.get_slot_hour(ctx.session)
    chats = [
        {
            "group_chat_id": int(ln.group_chat_id),
            "title": ln.group_chat.title if ln.group_chat else None,
            "tg_chat_id": int(ln.group_chat.chat_id) if ln.group_chat else None,
        }
        for ln in (t.chats or [])
    ]
    users = [
        {
            "user_id": int(ln.user_id),
            "name": ln.user.display_name if ln.user else None,
        }
        for ln in (t.users or [])
    ]
    followups = [
        _fu("Форс", f"форс статьи topic_id={tid} target=all — admin_force_broadcast"),
        _fu("Удалить", f"удали статью topic_id={tid} — admin_delete_broadcast"),
        _fu("Список", "список рассылок — admin_list_broadcasts"),
    ]
    ctx.log(f"статья #{tid}")
    return _ok(
        id=int(t.id),
        title=t.title,
        brief=(t.brief or "")[:800],
        active=bool(t.active),
        pending=art.topic_is_pending(t),
        slot=art.topic_schedule_label(t, hour=hour),
        dest=art.topic_dest_summary(t),
        chats=chats,
        users=users,
        last_sent_at=t.last_sent_at.isoformat() if t.last_sent_at else None,
        followups=followups,
        panel="bcast",
    )


async def admin_list_broadcast_slots(
    ctx: AgentContext, _args: dict[str, Any]
) -> dict[str, Any]:
    from app.services import articles as art

    days = await art.get_slot_weekdays(ctx.session)
    hour = await art.get_slot_hour(ctx.session)
    choices = await art.list_slot_choices(ctx.session, limit=12)
    ctx.log("слоты статей")
    return _ok(
        weekdays=days,
        hour=hour,
        line=art.format_global_slots_line(days, hour),
        choices=[
            {"date": d.isoformat(), "taken": taken, "label": art.format_slot_date(d)}
            for d, taken in choices
        ],
        panel="bcast",
        followups=[
            _fu("Рассылки", "список рассылок — admin_list_broadcasts"),
        ],
    )


async def admin_list_digest_jobs(
    ctx: AgentContext, _args: dict[str, Any]
) -> dict[str, Any]:
    from app.services.scheduled_tasks import list_today_jobs

    jobs = await list_today_jobs(ctx.session)
    followups = []
    for j in jobs[:6]:
        if j.status != "done":
            followups.append(
                _fu(
                    f"Форс {j.kind}",
                    f"форс дайджеста kind={j.kind} target=me — admin_force_digest",
                )
            )
    ctx.log(f"задачи сегодня×{len(jobs)}")
    return _ok(
        jobs=[
            {
                "kind": j.kind,
                "title": j.title,
                "hour": j.hour,
                "status": j.status,
                "status_label": j.status_label,
                "description": j.description,
            }
            for j in jobs
        ],
        followups=followups[:9],
        panel="bcast",
    )


# --- mutate (draft) ---


async def admin_create_broadcast(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    title = str(args.get("title") or "").strip()
    if len(title) < 1:
        return _err("Нужен title.")
    payload: dict[str, Any] = {
        "title": title,
        "brief": str(args.get("brief") or ""),
    }
    if args.get("scheduled_on"):
        payload["scheduled_on"] = str(args["scheduled_on"])[:10]
    if args.get("group_chat_ids") is not None:
        payload["group_chat_ids"] = [int(x) for x in args["group_chat_ids"]]
    if args.get("user_ids") is not None:
        payload["user_ids"] = [int(x) for x in args["user_ids"]]
    return await _stage(
        ctx,
        action="article_create",
        args=payload,
        summary=f"Создать статью «{title[:40]}»",
    )


async def admin_edit_broadcast(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        tid = int(args.get("topic_id"))
    except (TypeError, ValueError):
        return _err("Нужен topic_id.")
    payload: dict[str, Any] = {"topic_id": tid}
    if args.get("title") is not None:
        payload["title"] = str(args["title"])
    if args.get("brief") is not None:
        payload["brief"] = str(args["brief"])
    if "active" in args:
        payload["active"] = bool(args.get("active"))
    if len(payload) <= 1:
        return _err("Укажи title / brief / active.")
    return await _stage(
        ctx,
        action="article_edit",
        args=payload,
        summary=f"Править статью #{tid}",
    )


async def admin_schedule_broadcast(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        tid = int(args.get("topic_id"))
    except (TypeError, ValueError):
        return _err("Нужен topic_id.")
    payload: dict[str, Any] = {"topic_id": tid}
    if args.get("clear_schedule"):
        payload["clear_schedule"] = True
        summary = f"Снять слот статьи #{tid}"
    else:
        day = str(args.get("scheduled_on") or "").strip()[:10]
        if len(day) < 8:
            return _err("Нужен scheduled_on=YYYY-MM-DD или clear_schedule=true.")
        payload["scheduled_on"] = day
        summary = f"Слот статьи #{tid} → {day}"
    return await _stage(ctx, action="article_schedule", args=payload, summary=summary)


async def admin_set_broadcast_dest(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        tid = int(args.get("topic_id"))
    except (TypeError, ValueError):
        return _err("Нужен topic_id.")
    payload: dict[str, Any] = {"topic_id": tid}
    if args.get("group_chat_ids") is not None:
        payload["group_chat_ids"] = [int(x) for x in args["group_chat_ids"]]
    if args.get("user_ids") is not None:
        payload["user_ids"] = [int(x) for x in args["user_ids"]]
    if "group_chat_ids" not in payload and "user_ids" not in payload:
        return _err("Укажи group_chat_ids и/или user_ids (списки id).")
    return await _stage(
        ctx,
        action="article_dest",
        args=payload,
        summary=f"Получатели статьи #{tid}",
    )


async def admin_delete_broadcast(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        tid = int(args.get("topic_id"))
    except (TypeError, ValueError):
        return _err("Нужен topic_id.")
    return await _stage(
        ctx,
        action="article_delete",
        args={"topic_id": tid},
        summary=f"Удалить статью #{tid}",
    )


async def admin_set_broadcast_slots(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if args.get("weekdays") is not None:
        payload["weekdays"] = [int(x) for x in args["weekdays"]]
    if args.get("hour") is not None:
        payload["hour"] = int(args["hour"])
    if not payload:
        return _err("Укажи weekdays и/или hour.")
    return await _stage(
        ctx,
        action="article_slots",
        args=payload,
        summary="Календарь слотов статей",
    )


async def admin_set_bcast_divert(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    if "enabled" not in args:
        return _err("Нужен enabled=true|false.")
    enabled = bool(args.get("enabled"))
    payload: dict[str, Any] = {"enabled": enabled}
    if enabled and args.get("telegram_id") is not None:
        payload["telegram_id"] = int(args["telegram_id"])
    summary = "Divert вкл" if enabled else "Divert выкл"
    return await _stage(ctx, action="bcast_divert", args=payload, summary=summary)


async def admin_force_broadcast(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        tid = int(args.get("topic_id"))
    except (TypeError, ValueError):
        return _err("Нужен topic_id.")
    target = str(args.get("target") or "all")
    return await _stage(
        ctx,
        action="article_force",
        args={"topic_id": tid, "target": target},
        summary=f"Форс статьи #{tid} → {target}",
    )


async def admin_force_digest(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    kind = str(args.get("kind") or "").strip()
    if kind not in {"rec", "rai", "wg", "wdm"}:
        return _err("kind: rec | rai | wg | wdm.")
    target = str(args.get("target") or "me")
    return await _stage(
        ctx,
        action="digest_force",
        args={"kind": kind, "target": target},
        summary=f"Форс дайджеста {kind} → {target}",
    )


async def admin_cancel_digest_today(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    kind = str(args.get("kind") or "").strip()
    if not kind:
        return _err("Нужен kind задачи.")
    return await _stage(
        ctx,
        action="digest_cancel",
        args={"kind": kind},
        summary=f"Отменить «{kind}» сегодня",
    )


async def admin_restore_digest_today(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    kind = str(args.get("kind") or "").strip()
    if not kind:
        return _err("Нужен kind задачи.")
    return await _stage(
        ctx,
        action="digest_restore",
        args={"kind": kind},
        summary=f"Вернуть «{kind}» сегодня",
    )


# --- messages ---


async def admin_list_chats(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.group_chats import list_known_groups

    groups = await list_known_groups(ctx.session)
    q = str(args.get("query") or "").strip()
    users: list[User] = []
    if q:
        needle = q.upper()
        if q.isdigit():
            n = int(q)
            by_id = await ctx.session.get(User, n)
            if by_id:
                users.append(by_id)
            by_tg = (
                await ctx.session.execute(
                    select(User).where(User.telegram_id == n).limit(1)
                )
            ).scalar_one_or_none()
            if by_tg and by_tg not in users:
                users.append(by_tg)
        found = list(
            (
                await ctx.session.execute(
                    select(User)
                    .where(User.onboarding_done.is_(True))
                    .order_by(User.display_name.asc())
                    .limit(40)
                )
            )
            .scalars()
            .all()
        )
        for u in found:
            if needle in (u.display_name or "").upper() or needle in (u.short_code or "").upper():
                if u not in users:
                    users.append(u)
            if len(users) >= 10:
                break
    else:
        users = list(
            (
                await ctx.session.execute(
                    select(User)
                    .where(User.onboarding_done.is_(True))
                    .order_by(User.id.desc())
                    .limit(8)
                )
            )
            .scalars()
            .all()
        )

    g_out = [
        {
            "group_chat_id": int(g.id),
            "tg_chat_id": int(g.chat_id),
            "title": g.title,
            "active": bool(g.active),
        }
        for g in groups[:30]
    ]
    u_out = [
        {
            "user_id": int(u.id),
            "tg": int(u.telegram_id),
            "name": u.display_name,
            "code": u.short_code,
        }
        for u in users[:12]
    ]
    followups = []
    for g in groups[:3]:
        followups.append(
            _fu(
                f"В {(g.title or 'группу')[:18]}",
                f"напиши в группу group_chat_id={g.id} текст=… — admin_send_message",
            )
        )
    for u in users[:3]:
        followups.append(
            _fu(
                f"DM {_name_short(u.display_name)}",
                f"напиши в личку user_id={u.id} текст=… — admin_send_message",
            )
        )
    followups.append(_fu("Исходящие", "последние исходящие — admin_list_outbound"))
    ctx.log(f"чаты гр×{len(g_out)} юз×{len(u_out)}")
    return _ok(groups=g_out, users=u_out, followups=followups[:9], panel="chats")


async def admin_send_message(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    text = str(args.get("text") or "").strip()
    if len(text) < 1:
        return _err("Нужен text.")
    payload: dict[str, Any] = {"text": text}
    label = "?"
    if args.get("user_id") is not None:
        uid = int(args["user_id"])
        u = await ctx.session.get(User, uid)
        if u is None:
            return _err("user_id не найден.")
        payload["user_id"] = uid
        label = f"DM {_name_short(u.display_name)}"
    elif args.get("group_chat_id") is not None:
        gid = int(args["group_chat_id"])
        g = await ctx.session.get(GroupChat, gid)
        if g is None:
            return _err("group_chat_id не найден (это id из group_chat, не tg).")
        payload["group_chat_id"] = gid
        label = f"группа «{(g.title or str(g.chat_id))[:30]}»"
    elif args.get("chat_id") is not None:
        payload["chat_id"] = int(args["chat_id"])
        label = f"chat_id={payload['chat_id']}"
    else:
        return _err("Укажи user_id или group_chat_id (или chat_id).")
    return await _stage(
        ctx,
        action="send_message",
        args=payload,
        summary=f"Сообщение → {label}",
        panel="chats",
    )


async def admin_list_outbound(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.admin_outbound import list_outbound, row_to_dict

    limit = max(1, min(int(args.get("limit") or 12), 30))
    rows = await list_outbound(ctx.session, limit=limit)
    followups = [
        _fu(
            f"Исх. #{r.id}",
            f"статус исходящего outbound_id={r.id} — admin_get_outbound",
        )
        for r in rows[:5]
    ]
    ctx.log(f"outbound×{len(rows)}")
    return _ok(
        messages=[row_to_dict(r) for r in rows],
        followups=followups,
        panel="chats",
    )


async def admin_get_outbound(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.admin_outbound import check_outbound_status, get_outbound

    try:
        oid = int(args.get("outbound_id"))
    except (TypeError, ValueError):
        return _err("Нужен outbound_id.")
    row = await get_outbound(ctx.session, oid)
    if row is None:
        return _err("Исходящее не найдено.")
    detail = await check_outbound_status(ctx.session, row)
    ctx.log(f"outbound #{oid}")
    return _ok(
        **detail,
        panel="chats",
        followups=[
            _fu("Список", "исходящие — admin_list_outbound"),
            _fu("Чаты", "список чатов — admin_list_chats"),
        ],
    )


BCAST_TOOLS: list[Tool] = [
    Tool(
        "admin_list_broadcasts",
        "Список статей-рассылок + divert + задачи сегодня.",
        {"type": "object", "properties": {}},
        admin_list_broadcasts,
    ),
    Tool(
        "admin_get_broadcast",
        "Карточка статьи-рассылки (topic_id).",
        {
            "type": "object",
            "properties": {"topic_id": {"type": "integer"}},
            "required": ["topic_id"],
        },
        admin_get_broadcast,
    ),
    Tool(
        "admin_list_broadcast_slots",
        "Глобальный календарь слотов статей (дни недели, час, ближайшие даты).",
        {"type": "object", "properties": {}},
        admin_list_broadcast_slots,
    ),
    Tool(
        "admin_list_digest_jobs",
        "Задачи рассылок на сегодня (reminder/recap/week…).",
        {"type": "object", "properties": {}},
        admin_list_digest_jobs,
    ),
    Tool(
        "admin_create_broadcast",
        "Черновик: создать статью (title, brief?, scheduled_on?, group_chat_ids?, user_ids?).",
        {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "brief": {"type": "string"},
                "scheduled_on": {"type": "string"},
                "group_chat_ids": {"type": "array", "items": {"type": "integer"}},
                "user_ids": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["title"],
        },
        admin_create_broadcast,
    ),
    Tool(
        "admin_edit_broadcast",
        "Черновик: править статью (topic_id, title?/brief?/active?).",
        {
            "type": "object",
            "properties": {
                "topic_id": {"type": "integer"},
                "title": {"type": "string"},
                "brief": {"type": "string"},
                "active": {"type": "boolean"},
            },
            "required": ["topic_id"],
        },
        admin_edit_broadcast,
    ),
    Tool(
        "admin_schedule_broadcast",
        "Черновик: слот статьи (topic_id, scheduled_on=YYYY-MM-DD или clear_schedule).",
        {
            "type": "object",
            "properties": {
                "topic_id": {"type": "integer"},
                "scheduled_on": {"type": "string"},
                "clear_schedule": {"type": "boolean"},
            },
            "required": ["topic_id"],
        },
        admin_schedule_broadcast,
    ),
    Tool(
        "admin_set_broadcast_dest",
        "Черновик: получатели статьи (group_chat_ids / user_ids — id из БД).",
        {
            "type": "object",
            "properties": {
                "topic_id": {"type": "integer"},
                "group_chat_ids": {"type": "array", "items": {"type": "integer"}},
                "user_ids": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["topic_id"],
        },
        admin_set_broadcast_dest,
    ),
    Tool(
        "admin_delete_broadcast",
        "Черновик: удалить статью.",
        {
            "type": "object",
            "properties": {"topic_id": {"type": "integer"}},
            "required": ["topic_id"],
        },
        admin_delete_broadcast,
    ),
    Tool(
        "admin_set_broadcast_slots",
        "Черновик: глобальные дни/час слотов статей.",
        {
            "type": "object",
            "properties": {
                "weekdays": {"type": "array", "items": {"type": "integer"}},
                "hour": {"type": "integer"},
            },
        },
        admin_set_broadcast_slots,
    ),
    Tool(
        "admin_set_bcast_divert",
        "Черновик: divert всех рассылок в DM (enabled, telegram_id?).",
        {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "telegram_id": {"type": "integer"},
            },
            "required": ["enabled"],
        },
        admin_set_bcast_divert,
    ),
    Tool(
        "admin_force_broadcast",
        "Черновик: форс статьи. target=all|me|g<GroupChat.id>|u<user_id>.",
        {
            "type": "object",
            "properties": {
                "topic_id": {"type": "integer"},
                "target": {"type": "string"},
            },
            "required": ["topic_id"],
        },
        admin_force_broadcast,
    ),
    Tool(
        "admin_force_digest",
        "Черновик: форс дайджеста kind=rec|rai|wg|wdm, target=me|g<id>.",
        {
            "type": "object",
            "properties": {
                "kind": {"type": "string"},
                "target": {"type": "string"},
            },
            "required": ["kind"],
        },
        admin_force_digest,
    ),
    Tool(
        "admin_cancel_digest_today",
        "Черновик: отменить cron-задачу на сегодня (kind).",
        {
            "type": "object",
            "properties": {"kind": {"type": "string"}},
            "required": ["kind"],
        },
        admin_cancel_digest_today,
    ),
    Tool(
        "admin_restore_digest_today",
        "Черновик: вернуть cron-задачу на сегодня (kind).",
        {
            "type": "object",
            "properties": {"kind": {"type": "string"}},
            "required": ["kind"],
        },
        admin_restore_digest_today,
    ),
    Tool(
        "admin_list_chats",
        "Группы бота + юзеры для DM (query? — поиск по имени/id).",
        {
            "type": "object",
            "properties": {"query": {"type": "string"}},
        },
        admin_list_chats,
    ),
    Tool(
        "admin_send_message",
        "Черновик: текст в личку (user_id) или группу (group_chat_id) или chat_id.",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "user_id": {"type": "integer"},
                "group_chat_id": {"type": "integer"},
                "chat_id": {"type": "integer"},
            },
            "required": ["text"],
        },
        admin_send_message,
    ),
    Tool(
        "admin_list_outbound",
        "Последние исходящие сообщения админа.",
        {
            "type": "object",
            "properties": {"limit": {"type": "integer"}},
        },
        admin_list_outbound,
    ),
    Tool(
        "admin_get_outbound",
        "Статус исходящего + был ли ответ (outbound_id).",
        {
            "type": "object",
            "properties": {"outbound_id": {"type": "integer"}},
            "required": ["outbound_id"],
        },
        admin_get_outbound,
    ),
]

BCAST_PROGRESS_RU: dict[str, str] = {
    "admin_list_broadcasts": "рассылки",
    "admin_get_broadcast": "статья",
    "admin_list_broadcast_slots": "слоты",
    "admin_list_digest_jobs": "задачи сегодня",
    "admin_create_broadcast": "черновик статьи",
    "admin_edit_broadcast": "правка статьи",
    "admin_schedule_broadcast": "слот статьи",
    "admin_set_broadcast_dest": "получатели",
    "admin_delete_broadcast": "удаление статьи",
    "admin_set_broadcast_slots": "календарь слотов",
    "admin_set_bcast_divert": "divert",
    "admin_force_broadcast": "форс статьи",
    "admin_force_digest": "форс дайджеста",
    "admin_cancel_digest_today": "отмена задачи",
    "admin_restore_digest_today": "возврат задачи",
    "admin_list_chats": "чаты",
    "admin_send_message": "черновик сообщения",
    "admin_list_outbound": "исходящие",
    "admin_get_outbound": "статус исходящего",
}
