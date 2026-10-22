"""Preview + apply helpers for broadcast / outbound admin op drafts."""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import GroupChat, User

logger = logging.getLogger("gymflex.agent.admin_bcast")

BCAST_ACTIONS = frozenset(
    {
        "article_create",
        "article_edit",
        "article_schedule",
        "article_dest",
        "article_delete",
        "article_slots",
        "bcast_divert",
        "article_force",
        "digest_force",
        "digest_cancel",
        "digest_restore",
        "send_message",
    }
)

BCAST_TITLES_RU: dict[str, str] = {
    "article_create": "Создать статью",
    "article_edit": "Править статью",
    "article_schedule": "Слот статьи",
    "article_dest": "Получатели статьи",
    "article_delete": "Удалить статью",
    "article_slots": "Календарь слотов",
    "bcast_divert": "Divert рассылок",
    "article_force": "Форс статьи",
    "digest_force": "Форс дайджеста",
    "digest_cancel": "Отменить задачу сегодня",
    "digest_restore": "Вернуть задачу сегодня",
    "send_message": "Отправить сообщение",
}


def _ba(before: str, after: str) -> str:
    from app import ui_copy as ui

    return (
        f"<b>Было</b>\n{ui.esc(before)}\n\n"
        f"<b>Станет</b>\n{ui.esc(after)}"
    )


def _parse_day(raw: Any) -> date | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    s = str(raw).strip()[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


async def preview_bcast(
    session: AsyncSession, action: str, args: dict[str, Any]
) -> str:
    from app import ui_copy as ui
    from app.services import articles as art
    from app.services.broadcast_admin import FORCE_KINDS, get_test_dm_telegram_id

    if action == "article_create":
        title = str(args.get("title") or "Без названия")[:100]
        brief = str(args.get("brief") or "")[:1200]
        day = _parse_day(args.get("scheduled_on"))
        slot = art.format_slot_date(day) if day else "авто"
        chats = args.get("group_chat_ids") or []
        users = args.get("user_ids") or []
        dest = (
            f"{len(chats)} гр. · {len(users)} чел."
            if (chats or users)
            else "без получателей"
        )
        return _ba(
            "(статьи нет)",
            f"«{title}»\n{brief or '—'}\nслот {slot}\n{dest}",
        )

    if action == "article_edit":
        tid = int(args["topic_id"])
        t = await art.get_topic(session, tid)
        before = (
            f"#{tid} «{t.title}»\n{(t.brief or '')[:800]}"
            if t
            else f"#{tid} ?"
        )
        parts = []
        if args.get("title") is not None:
            parts.append(f"title → {str(args['title'])[:100]}")
        if args.get("brief") is not None:
            parts.append(f"brief → {str(args['brief'])[:800]}")
        if "active" in args and args["active"] is not None:
            parts.append("вкл" if args["active"] else "пауза")
        after = "\n".join(parts) if parts else "(без изменений)"
        return _ba(before, after)

    if action == "article_schedule":
        tid = int(args["topic_id"])
        t = await art.get_topic(session, tid)
        hour = await art.get_slot_hour(session)
        before = art.topic_schedule_label(t, hour=hour) if t else "?"
        if args.get("clear_schedule"):
            after = "слот снят"
        else:
            day = _parse_day(args.get("scheduled_on"))
            after = art.format_slot_date(day) if day else "?"
        return _ba(f"#{tid} · {before}", f"#{tid} · {after}")

    if action == "article_dest":
        tid = int(args["topic_id"])
        t = await art.get_topic(session, tid)
        before = art.topic_dest_summary(t) if t else "?"
        chats = args.get("group_chat_ids")
        users = args.get("user_ids")
        bits = []
        if chats is not None:
            bits.append(f"{len(chats)} гр.")
        if users is not None:
            bits.append(f"{len(users)} чел.")
        after = " · ".join(bits) if bits else before
        return _ba(f"#{tid}\n{before}", f"#{tid}\n{after}")

    if action == "article_delete":
        tid = int(args["topic_id"])
        t = await art.get_topic(session, tid)
        title = t.title if t else "?"
        return _ba(f"#{tid} «{title}»", "удалена")

    if action == "article_slots":
        days = await art.get_slot_weekdays(session)
        hour = await art.get_slot_hour(session)
        before = art.format_global_slots_line(days, hour)
        new_days = args.get("weekdays")
        new_hour = args.get("hour")
        d2 = [int(x) for x in new_days] if new_days is not None else days
        h2 = int(new_hour) if new_hour is not None else hour
        after = art.format_global_slots_line(d2, h2)
        return _ba(before, after)

    if action == "bcast_divert":
        cur = await get_test_dm_telegram_id(session)
        before = f"divert → tg {cur}" if cur else "divert выкл"
        en = bool(args.get("enabled"))
        tid = args.get("telegram_id")
        if en:
            after = f"divert → tg {tid or 'админ'}"
        else:
            after = "divert выкл"
        return _ba(before, after)

    if action == "article_force":
        tid = int(args["topic_id"])
        t = await art.get_topic(session, tid)
        title = t.title if t else "?"
        target = str(args.get("target") or "all")
        return _ba(
            f"#{tid} «{title}» · не форсировано",
            f"форс отправки · target={target}",
        )

    if action == "digest_force":
        kind = str(args.get("kind") or "?")
        label = FORCE_KINDS.get(kind, kind)
        tgt = str(args.get("target_label") or args.get("target") or "?")
        return _ba(f"{label}\nне отправлено", f"{label}\n→ {tgt}")

    if action in {"digest_cancel", "digest_restore"}:
        kind = str(args.get("kind") or "?")
        after = "отменено на сегодня" if action == "digest_cancel" else "возвращено на сегодня"
        return _ba(f"задача «{kind}»", after)

    if action == "send_message":
        from app import ui_copy as ui

        full = str(args.get("text") or "").strip()
        shown = full if len(full) <= 2500 else full[:2499] + "…"
        if args.get("user_id") is not None:
            u = await session.get(User, int(args["user_id"]))
            name = u.display_name if u else f"#{args['user_id']}"
            who = f"👤 {ui.esc(name)} · личка"
        elif args.get("group_chat_id") is not None:
            g = await session.get(GroupChat, int(args["group_chat_id"]))
            title = (g.title if g else None) or f"#{args['group_chat_id']}"
            who = f"👥 {ui.esc(title)} · группа"
        elif args.get("chat_id") is not None:
            who = f"💬 chat <code>{int(args['chat_id'])}</code>"
        else:
            who = "?"
        return (
            f"<b>Кому</b>\n{who}\n\n"
            f"<b>Текст</b> · {len(full)} симв.\n"
            f"{ui.esc(shown)}"
        )

    return ""


async def apply_bcast(
    session: AsyncSession,
    *,
    action: str,
    args: dict[str, Any],
    admin_user_id: int,
    bot: Any | None = None,
) -> dict[str, Any]:
    from app.services import articles as art
    from app.services.broadcast_admin import FORCE_KINDS, force_broadcast
    from app.services.scheduled_tasks import cancel_today, restore_today

    if action == "article_create":
        title = str(args.get("title") or "").strip()
        if len(title) < 1:
            return {"ok": False, "error": "Нужен title."}
        day = _parse_day(args.get("scheduled_on"))
        topic = await art.create_topic(
            session,
            title=title,
            brief=str(args.get("brief") or ""),
            scheduled_on=day,
        )
        chats = args.get("group_chat_ids")
        users = args.get("user_ids")
        if chats is not None:
            await art.set_topic_chats(session, topic, [int(x) for x in chats])
        if users is not None:
            await art.set_topic_users(session, topic, [int(x) for x in users])
        topic = await art.get_topic(session, topic.id) or topic
        return {
            "ok": True,
            "message": f"Статья #{topic.id} «{topic.title}» создана.",
            "topic_id": int(topic.id),
        }

    if action == "article_edit":
        tid = int(args["topic_id"])
        topic = await art.get_topic(session, tid)
        if topic is None:
            return {"ok": False, "error": "Статья не найдена."}
        await art.update_topic_fields(
            session,
            topic,
            title=args.get("title"),
            brief=args.get("brief"),
            active=args.get("active"),
        )
        return {"ok": True, "message": f"Статья #{tid} обновлена.", "topic_id": tid}

    if action == "article_schedule":
        tid = int(args["topic_id"])
        topic = await art.get_topic(session, tid)
        if topic is None:
            return {"ok": False, "error": "Статья не найдена."}
        if args.get("clear_schedule"):
            await art.update_topic_fields(session, topic, clear_schedule=True)
            return {"ok": True, "message": f"Слот статьи #{tid} снят."}
        day = _parse_day(args.get("scheduled_on"))
        if day is None:
            return {"ok": False, "error": "Нужен scheduled_on (YYYY-MM-DD)."}
        try:
            await art.assign_topic_slot(session, topic, day)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "message": f"Статья #{tid} → {art.format_slot_date(day)}.",
        }

    if action == "article_dest":
        tid = int(args["topic_id"])
        topic = await art.get_topic(session, tid)
        if topic is None:
            return {"ok": False, "error": "Статья не найдена."}
        if args.get("group_chat_ids") is not None:
            await art.set_topic_chats(
                session, topic, [int(x) for x in args["group_chat_ids"]]
            )
        if args.get("user_ids") is not None:
            await art.set_topic_users(
                session, topic, [int(x) for x in args["user_ids"]]
            )
        topic = await art.get_topic(session, tid) or topic
        return {
            "ok": True,
            "message": f"Получатели #{tid}: {art.topic_dest_summary(topic)}.",
        }

    if action == "article_delete":
        tid = int(args["topic_id"])
        topic = await art.get_topic(session, tid)
        if topic is None:
            return {"ok": False, "error": "Статья не найдена."}
        title = topic.title
        await art.delete_topic(session, topic)
        return {"ok": True, "message": f"Статья #{tid} «{title}» удалена."}

    if action == "article_slots":
        if args.get("weekdays") is not None:
            await art.set_slot_weekdays(session, [int(x) for x in args["weekdays"]])
        if args.get("hour") is not None:
            await art.set_slot_hour(session, int(args["hour"]))
        days = await art.get_slot_weekdays(session)
        hour = await art.get_slot_hour(session)
        return {
            "ok": True,
            "message": f"Слоты: {art.format_global_slots_line(days, hour)}",
        }

    if action == "bcast_divert":
        from app.db.models import AppSetting
        from app.services.broadcast_admin import SETTING_TEST_DM

        enabled = bool(args.get("enabled"))
        if not enabled:
            value = "0"
            msg = "Divert выключен."
        else:
            tid = args.get("telegram_id")
            if tid is None:
                admin = await session.get(User, int(admin_user_id))
                if admin is None:
                    return {"ok": False, "error": "Админ не найден."}
                tid = int(admin.telegram_id)
            value = str(int(tid))
            msg = f"Divert → tg {int(tid)}."
        row = await session.get(AppSetting, SETTING_TEST_DM)
        if row is None:
            session.add(AppSetting(key=SETTING_TEST_DM, value=value))
        else:
            row.value = value
        await session.flush()
        return {"ok": True, "message": msg}

    if action == "article_force":
        if bot is None:
            return {"ok": False, "error": "Нет bot для отправки."}
        tid = int(args["topic_id"])
        target = str(args.get("target") or "all")
        only_g = args.get("only_group_chat_id")
        only_u = args.get("only_user_id")
        # target shortcuts: me | all | g<id> | u<id>
        override = None
        override_label = None
        if target == "me":
            admin = await session.get(User, int(admin_user_id))
            if admin is None:
                return {"ok": False, "error": "Админ не найден."}
            override = int(admin.telegram_id)
            override_label = admin.display_name
        elif target.startswith("g") and target[1:].isdigit():
            only_g = int(target[1:])
        elif target.startswith("u") and target[1:].isdigit():
            only_u = int(target[1:])
        status = await art.post_article(
            bot,
            tid,
            force=True,
            only_group_chat_id=int(only_g) if only_g is not None else None,
            only_user_id=int(only_u) if only_u is not None else None,
            override_chat_id=override,
            override_label=override_label,
        )
        return {"ok": True, "message": status or f"Статья #{tid} отправлена."}

    if action == "digest_force":
        if bot is None:
            return {"ok": False, "error": "Нет bot для отправки."}
        kind = str(args.get("kind") or "")
        if kind not in FORCE_KINDS or kind == "art":
            return {"ok": False, "error": f"Неизвестный kind (rec/rai/wg/wdm)."}
        admin = await session.get(User, int(admin_user_id))
        if admin is None:
            return {"ok": False, "error": "Админ не найден."}
        target = str(args.get("target") or "me")
        if target == "me" or kind == "wdm":
            chat_id = int(admin.telegram_id)
            label = admin.display_name
        elif target.startswith("g") and target[1:].isdigit():
            g = await session.get(GroupChat, int(target[1:]))
            if g is None:
                return {"ok": False, "error": "Группа не найдена."}
            chat_id = int(g.chat_id)
            label = g.title or str(g.chat_id)
        elif args.get("chat_id") is not None:
            chat_id = int(args["chat_id"])
            label = str(args.get("target_label") or chat_id)
        else:
            return {"ok": False, "error": "target=me|g<GroupChat.id>."}
        msg = await force_broadcast(
            bot,
            kind=kind,
            target_chat_id=chat_id,
            target_label=label,
            admin_user=admin,
        )
        return {"ok": True, "message": msg}

    if action == "digest_cancel":
        kind = str(args.get("kind") or "")
        await cancel_today(session, kind)
        return {"ok": True, "message": f"Задача «{kind}» отменена на сегодня."}

    if action == "digest_restore":
        kind = str(args.get("kind") or "")
        await restore_today(session, kind)
        return {"ok": True, "message": f"Задача «{kind}» возвращена на сегодня."}

    if action == "send_message":
        if bot is None:
            return {"ok": False, "error": "Нет bot для отправки."}
        from app.services.admin_outbound import send_admin_message

        text = str(args.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "Пустой text."}
        row = await send_admin_message(
            bot,
            session,
            admin_user_id=int(admin_user_id),
            text=text,
            chat_id=int(args["chat_id"]) if args.get("chat_id") is not None else None,
            user_id=int(args["user_id"]) if args.get("user_id") is not None else None,
            group_chat_db_id=(
                int(args["group_chat_id"])
                if args.get("group_chat_id") is not None
                else None
            ),
        )
        if row.status != "sent":
            return {
                "ok": False,
                "error": f"{row.status}: {row.error or 'не отправилось'}",
                "outbound_id": int(row.id),
            }
        return {
            "ok": True,
            "message": (
                f"Отправлено ({row.dest_kind}) chat={row.chat_id} "
                f"msg={row.tg_message_id} · outbound #{row.id}."
            ),
            "outbound_id": int(row.id),
        }

    return {"ok": False, "error": f"Неизвестное bcast действие: {action}"}
