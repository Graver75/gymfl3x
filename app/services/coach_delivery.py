"""Helpers to request and deliver LLM coach feedback."""

from __future__ import annotations

import html
import logging
import time
from typing import Any

from aiogram import Bot
from aiogram.types import BufferedInputFile, Message

from app import ui_copy as ui
from app.db.session import SessionLocal
from app.services.coach_context import build_coach_context
from app.services.nn_client import (
    NnStatus,
    fetch_nn_meta,
    get_nn_status,
    request_coach,
    status_label,
)
from app.services.nn_dialog import (
    append_dialog_turn,
    history_for_api,
    load_dialog_history,
)
from app.services.user_actions import log_action

logger = logging.getLogger("gymflex.coach")

_AGENT_KINDS = frozenset({"chat", "chat_group", "chat_admin"})


def _agent_fail_user_text(error: str | None) -> str:
    """Map agent.error to a short user-facing reason (not the generic timeout blurb)."""
    e = (error or "").lower()
    if "context window" in e or "exceeds total tokens" in e or "too many tokens" in e:
        return (
            f"{ui.ICO_NN} Запрос не влез в контекст модели "
            f"(слишком много данных за один ход). Упрости запрос или разбей на части."
        )
    if "soft_block:ai_quota" in e or e.endswith("ai_quota"):
        return (
            f"{ui.ICO_NN} Лимит ИИ на этот месяц исчерпан. "
            f"Напиши админу, если нужен доп. пакет."
        )
    if "soft_block" in e:
        return f"{ui.ICO_NN} Запрос временно заблокирован лимитом."
    if "429" in e or "quota" in e or "rate" in e:
        return f"{ui.ICO_NN} Не удалось получить ответ (квота или лимит провайдера)."
    if "timeout" in e or "timed out" in e:
        return f"{ui.ICO_NN} Не удалось получить ответ (таймаут)."
    if error and error not in {"tools_fallback", "nn_disabled", "no_provider"}:
        short = (error or "").strip().replace("\n", " ")[:120]
        return f"{ui.ICO_NN} Не удалось получить ответ: {short}"
    return (
        f"{ui.ICO_NN} Не удалось получить ответ "
        f"(таймаут, квота или провайдер)."
    )


class _ThrottledProgress:
    """Edit waiting_message with agent step status; throttle Telegram edits."""

    def __init__(self, waiting: Message, *, min_interval: float = 1.2) -> None:
        self._waiting = waiting
        self._min_interval = min_interval
        self._last = 0.0
        self._last_text = ""
        self._n = 0

    async def __call__(self, text: str) -> None:
        text = (text or "").strip()
        if not text or text == self._last_text:
            return
        now = time.monotonic()
        # Always allow the first 2 updates so «старт → шаг 1» is visible
        if self._n >= 2 and self._last and (now - self._last) < self._min_interval:
            return
        self._last = now
        self._last_text = text
        self._n += 1
        try:
            await self._waiting.edit_text(text)
        except Exception:
            pass


def _is_today_question(question: str | None) -> bool:
    q = (question or "").lower().replace("ё", "е")
    keys = (
        "седня",
        "сегодня",
        "че треним",
        "что треним",
        "какой день",
        "что за день",
        "что по залу",
        "ну че у нас",
        "ну че сегодня",
        "ну че седня",
    )
    return any(k in q for k in keys)


def format_nn_status_line(status: NnStatus) -> str:
    return f"{ui.ICO_NN} Нейросеть: {status_label(status)}"


async def format_prompt_info_text(*, turns: int = 0) -> str:
    meta = await fetch_nn_meta()
    system = str(meta.get("system_prompt") or "").strip()
    schema = str(meta.get("data_schema_ru") or "").strip()
    model = meta.get("model") or "?"
    provider = meta.get("provider") or "?"
    from app.services.coach_prompts import DEFAULT_TASKS

    task_lines = "\n".join(f"· {k}" for k in DEFAULT_TASKS)
    parts = [
        f"{ui.ICO_NN} <b>Что уходит в нейросеть</b>",
        f"Провайдер: <code>{html.escape(str(provider))}</code> · "
        f"модель: <code>{html.escape(str(model))}</code>",
        f"Реплик в вашем диалоге: {turns} (без системного промпта)",
        "",
        "<b>Системный промпт · ядро + личность</b> "
        "(персона подставляется на каждый запрос):",
        f"<pre>{html.escape(system[:2200])}</pre>",
        "",
        "<b>Типы задач</b>:",
        html.escape(task_lines),
        "",
        "<b>Данные в JSON</b>",
        f"<pre>{html.escape(schema[:1200])}</pre>",
        "",
        "Админ: Нагрузка NN → Промпты ИИ — полный текст задач.",
    ]
    text = "\n".join(parts)
    if len(text) > 4000:
        text = text[:3990] + "…"
    return text


def _chat_reply_looks_cut(text: str) -> bool:
    """True if model trailed off mid-thought (ellipsis / unfinished heading)."""
    t = (text or "").strip()
    if not t:
        return True
    if len(t) < 80:
        return True
    if t.endswith("…") or t.endswith("..."):
        return True
    # Heading then nothing: "**Бабочка** — …"
    if t.rstrip().endswith("—") or t.rstrip().endswith("–"):
        return True
    return False


async def _deliver_coach_parts(
    *,
    bot: Bot,
    chat_id: int,
    waiting_message: Message | None,
    parts: list,
    reply_markup,
    send_kwargs: dict | None = None,
) -> Message | None:
    """Edit the placeholder with the first text part, then send the rest.

    A wide table is a photo. If Telegram rejects the HTML, that piece is
    retried as plain text so one bad tag does not drop the reply.
    """
    from app.services.coach_markdown import PhotoSegment, TextSegment, html_to_plain
    from app.services.telegram_safe import TELEGRAM_MESSAGE_LIMIT, chunk_telegram_text

    if not parts:
        if waiting_message is not None:
            try:
                await waiting_message.edit_text(f"{ui.ICO_NN} Пустой ответ.")
            except Exception:
                pass
        return

    # edit_text cannot turn the placeholder into a photo. Remove it when the
    # reply starts with a table image so the picture stays first.
    if isinstance(parts[0], PhotoSegment) and waiting_message is not None:
        try:
            await waiting_message.delete()
        except Exception:
            logger.debug("waiting message delete failed", exc_info=True)
            try:
                await waiting_message.edit_text(f"{ui.ICO_NN} Таблица")
            except Exception:
                pass
        waiting_message = None

    markup_left = reply_markup
    used_edit = False
    anchor: Message | None = None
    extra = dict(send_kwargs or {})

    async def _send_new(html: str | None, plain: str, *, kw: dict) -> Message | None:
        """HTML first, then plain text. Drop reply threading if Telegram rejects it."""
        plain_text = (plain or html_to_plain(html or "") or html or "")[
            :TELEGRAM_MESSAGE_LIMIT
        ]

        async def _once(*, use_html: bool, threaded: bool) -> Message:
            sk = extra if threaded else {}
            if use_html:
                return await bot.send_message(chat_id, html or "", **kw, **sk)
            return await bot.send_message(
                chat_id, plain_text, parse_mode=None, **kw, **sk
            )

        try:
            return await _once(use_html=True, threaded=True)
        except Exception as exc:
            logger.warning("Coach HTML send failed, plain fallback: %s", exc)
            try:
                return await _once(use_html=False, threaded=True)
            except Exception:
                if not extra:
                    logger.exception("Coach chunk send failed")
                    return None
                try:
                    return await _once(use_html=False, threaded=False)
                except Exception:
                    logger.exception("Coach chunk send failed")
                    return None

    async def _send_text(html: str, plain: str) -> bool:
        nonlocal markup_left, used_edit, waiting_message, anchor
        kw: dict = {}
        if markup_left is not None:
            kw["reply_markup"] = markup_left
        plain_text = (plain or html_to_plain(html) or html)[:TELEGRAM_MESSAGE_LIMIT]
        if waiting_message is not None and not used_edit:
            try:
                await waiting_message.edit_text(html, **kw)
                if markup_left is not None or anchor is None:
                    anchor = waiting_message
                markup_left = None
                used_edit = True
                return True
            except Exception as exc:
                logger.warning("Coach HTML send failed, plain fallback: %s", exc)
                try:
                    await waiting_message.edit_text(
                        plain_text, parse_mode=None, **kw
                    )
                    if markup_left is not None or anchor is None:
                        anchor = waiting_message
                    markup_left = None
                    used_edit = True
                    return True
                except Exception:
                    logger.exception("Coach plain edit failed")
                    waiting_message = None
        sent = await _send_new(html, plain_text, kw=kw)
        if sent is None:
            return False
        if kw.get("reply_markup") is not None or anchor is None:
            anchor = sent
        markup_left = None
        return True

    for part in parts:
        if isinstance(part, PhotoSegment):
            kw = {}
            if markup_left is not None:
                kw["reply_markup"] = markup_left
            try:
                sent_photo = await bot.send_photo(
                    chat_id,
                    BufferedInputFile(part.png, filename="table.png"),
                    **kw,
                    **extra,
                )
                if markup_left is not None or anchor is None:
                    anchor = sent_photo
                markup_left = None
                continue
            except Exception:
                logger.exception("Coach table photo failed, sending text fallback")
                alt_chunks = chunk_telegram_text(
                    part.alt_html, limit=TELEGRAM_MESSAGE_LIMIT
                ) or [part.alt_html[:TELEGRAM_MESSAGE_LIMIT]]
                for chunk in alt_chunks:
                    if not await _send_text(chunk, html_to_plain(chunk)):
                        return anchor
            continue
        if not isinstance(part, TextSegment) or not part.html.strip():
            continue
        if not await _send_text(part.html, part.plain):
            return anchor
    return anchor


async def run_coach_and_reply(
    *,
    bot: Bot,
    chat_id: int,
    user_id: int,
    kind: str,
    focus_session_id: int | None = None,
    focus_exercise_id: int | None = None,
    focus_exercise_name: str | None = None,
    live: dict[str, Any] | None = None,
    waiting_message: Message | None = None,
    fsm_state: Any | None = None,
    question: str | None = None,
    recent_screen: list[dict[str, Any]] | None = None,
    group_chat_db_id: int | None = None,
    program_draft_id: int | None = None,
    user_message_id: int | None = None,
) -> None:
    """Fetch coach text and send/edit a Telegram message. Never raises."""
    try:
        status = await get_nn_status(force=True)
        if status != NnStatus.online:
            text = (
                f"{format_nn_status_line(status)}\n"
                "Разбор недоступен — коуч выключен, нет ключа, офлайн или квота."
            )
            if waiting_message is not None:
                await waiting_message.edit_text(text)
            else:
                await bot.send_message(chat_id, text)
            return

        if waiting_message is None:
            waiting_message = await bot.send_message(
                chat_id,
                (
                    f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · старт…"
                    if kind in _AGENT_KINDS
                    else f"{ui.ICO_NN} Готовлю разбор…"
                ),
            )

        on_progress = _ThrottledProgress(waiting_message)

        group_crew_id: int | None = None
        async with SessionLocal() as session:
            athlete: dict[str, Any]
            if kind == "chat_group" and group_chat_db_id is not None:
                from app.db.models import User
                from app.services.ai_digests import build_chat_group_payload
                from app.services.crew import crew_member_user_ids, ensure_crew_for_group
                from app.services.nn_group_dialog import (
                    history_for_api as group_history_for_api,
                    load_group_dialog_history,
                )
                from sqlalchemy import select
                from app.db.models import GroupChat

                group = await session.get(GroupChat, group_chat_db_id)
                if group is None:
                    await waiting_message.edit_text("Группа не найдена в базе.")
                    return
                crew = await ensure_crew_for_group(session, group)
                member_ids = await crew_member_user_ids(session, crew.id)
                athletes = list(
                    (
                        await session.execute(
                            select(User)
                            .where(User.id.in_(member_ids))
                            .order_by(User.id.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                if not athletes:
                    await waiting_message.edit_text(
                        "В тусовке пока нет участников — сначала зайди в личку бота."
                    )
                    return
                athlete = await build_chat_group_payload(
                    session, athletes=athletes, speaker_user_id=user_id
                )
                athlete["edit_crew_id"] = crew.id
                athlete["edit_crew_name"] = crew.name
                history = group_history_for_api(
                    await load_group_dialog_history(session, group_chat_db_id)
                )
                speaker = next((a for a in athletes if a.id == user_id), None)
                user_label = (
                    (speaker.display_name if speaker else None)
                    or (speaker.short_code if speaker else None)
                    or "?"
                )
                group_crew_id = crew.id
            elif kind == "chat_admin":
                from app.services.agent.admin_context import build_admin_context

                group_crew_id = None
                athlete = await build_admin_context(session)
                history = history_for_api(
                    await load_dialog_history(
                        session,
                        user_id,
                        limit=4,
                        kinds=frozenset({"chat_admin"}),
                    )
                )
                user_label = "admin"
            else:
                group_crew_id = None
                athlete = await build_coach_context(
                    session,
                    user_id,
                    kind=kind,
                    focus_session_id=focus_session_id,
                    focus_exercise_id=focus_exercise_id,
                    focus_exercise_name=focus_exercise_name,
                    live=live,
                )
                if athlete.get("error"):
                    await waiting_message.edit_text(
                        "Не удалось собрать данные для разбора."
                    )
                    return

                if kind == "session" or kind == "live_set":
                    # Fresh JSON is enough; past tips only inflate tokens / echo
                    history = []
                elif kind == "chat" and _is_today_question(question):
                    # Prior chat often wrongly said «грудь» — don't let it override calendar
                    history = []
                else:
                    from app.services.nn_dialog_settings import get_dialog_history_limits

                    limits = await get_dialog_history_limits(session)
                    hist_limit = limits.chat if kind == "chat" else limits.digest
                    if hist_limit <= 0:
                        history = []
                    else:
                        # Chat: only prior chat turns (web-chat style).
                        # Digests: skip live_set noise.
                        kinds = (
                            frozenset({"chat"})
                            if kind == "chat"
                            else frozenset(
                                {"week", "month", "exercise", "chat", "session"}
                            )
                        )
                        history = history_for_api(
                            await load_dialog_history(
                                session, user_id, limit=hist_limit, kinds=kinds
                            )
                        )
                user_meta = athlete.get("user") or {}
                user_label = (
                    user_meta.get("name")
                    or user_meta.get("display_name")
                    or user_meta.get("code")
                    or user_meta.get("short_code")
                )

            focus: dict[str, Any] = {
                "session_id": focus_session_id,
                "exercise_id": focus_exercise_id,
                "exercise_name": focus_exercise_name,
            }
            # Do not merge live into focus — avoids duplicate payload in prompt/JSON

        from app.services.telegram_safe import typing_indicator

        submitted_draft_id: int | None = None
        named_result = None
        agent_actions: list[str] = []
        agent_tool_trace: list[dict[str, Any]] = []
        agent_followups: list[dict[str, str]] = []
        agent_panel: str | None = None
        agent_op_draft_id: int | None = None
        message_thread_id = getattr(waiting_message, "message_thread_id", None)
        reply_to_message_id = None
        replied = getattr(waiting_message, "reply_to_message", None)
        if replied is not None:
            reply_to_message_id = getattr(replied, "message_id", None)

        async with typing_indicator(bot, chat_id):
            if kind in _AGENT_KINDS:
                from app.services.agent.live import supersede_waiting_asks
                from app.services.agent.loop import run_agent_turn

                try:
                    async with SessionLocal() as sup_session:
                        await supersede_waiting_asks(
                            sup_session, user_id=user_id, chat_id=chat_id
                        )
                        await sup_session.commit()
                except Exception:
                    logger.debug("supersede pending ask failed", exc_info=True)

                agent = await run_agent_turn(
                    user_id=user_id,
                    question=question or "",
                    history=history,
                    recent_screen=recent_screen,
                    user_label=user_label,
                    kind=kind,
                    athlete_payload=(
                        athlete
                        if kind in {"chat_group", "chat_admin"}
                        else None
                    ),
                    on_progress=on_progress,
                    default_crew_id=group_crew_id,
                    bot=bot,
                    chat_id=chat_id,
                    group_chat_db_id=group_chat_db_id,
                    reply_to_message_id=reply_to_message_id,
                    message_thread_id=message_thread_id,
                    program_draft_id=program_draft_id,
                )
                if getattr(agent, "status", None) == "waiting_user":
                    await _settle_named_draft(
                        bot,
                        result=agent,
                        chat_id=chat_id,
                        user_id=user_id,
                        question=question,
                        bot_message_id=getattr(waiting_message, "message_id", None),
                        user_message_id=user_message_id,
                        is_private=kind == "chat",
                    )
                    await _remember_ask_turn(
                        kind=kind,
                        user_id=user_id,
                        group_chat_db_id=group_chat_db_id,
                        question=question,
                        ask_text=getattr(agent, "ask_text", None),
                    )
                    await _dismiss_waiting(waiting_message)
                    return
                raw = agent.text
                named_result = agent
                submitted_draft_id = agent.submitted_draft_id
                agent_actions = list(agent.actions or [])
                agent_tool_trace = list(agent.tool_trace or [])
                agent_followups = list(getattr(agent, "followups", None) or [])
                agent_panel = getattr(agent, "panel", None)
                agent_op_draft_id = getattr(agent, "op_draft_id", None)
                if agent.status != "ok" and not raw:
                    await waiting_message.edit_text(
                        _agent_fail_user_text(getattr(agent, "error", None))
                    )
                    return
                # Chat often regurgitates a wrong prior day then cuts with «…» —
                # one forced retry with empty history + explicit today hint.
                if (
                    kind == "chat"
                    and _chat_reply_looks_cut(raw or "")
                    and not agent_actions
                    and not agent_tool_trace
                ):
                    today = (
                        (athlete.get("today") or {}) if isinstance(athlete, dict) else {}
                    )
                    tpl = today.get("tpl") or "см. schedule today=true"
                    retry_q = (
                        f"{(question or '').strip()}\n\n"
                        f"[система] Предыдущий черновик оборван/сомнителен. "
                        f"Сегодня по календарю: {tpl} ({today.get('date')}). "
                        "Ответь заново целиком, без «…» посередине."
                    )
                    agent2 = await run_agent_turn(
                        user_id=user_id,
                        question=retry_q,
                        history=[],
                        recent_screen=None,
                        program_draft_id=program_draft_id,
                        user_label=user_label,
                        kind=kind,
                        on_progress=on_progress,
                        default_crew_id=group_crew_id,
                        bot=bot,
                        chat_id=chat_id,
                        group_chat_db_id=group_chat_db_id,
                    )
                    raw2 = agent2.text
                    if raw2 and (
                        not _chat_reply_looks_cut(raw2)
                        or len(raw2.strip()) > len((raw or "").strip())
                    ):
                        raw = raw2
                        named_result = agent2
                        submitted_draft_id = (
                            agent2.submitted_draft_id or submitted_draft_id
                        )
                        if agent2.actions:
                            agent_actions = list(agent2.actions)
                        if agent2.tool_trace:
                            agent_tool_trace = list(agent2.tool_trace)
            else:
                raw = await request_coach(
                    kind=kind,
                    athlete=athlete,
                    focus=focus,
                    history=history,
                    user_id=user_id,
                    user_label=user_label,
                    question=question,
                    recent_screen=None,
                )
            if not raw:
                await waiting_message.edit_text(
                    f"{ui.ICO_NN} Не удалось получить разбор (таймаут, квота или провайдер)."
                )
                return

            quick_btn_specs: list[dict[str, str]] = []
            if kind in _AGENT_KINDS:
                from app.services.agent.quick_btns import (
                    MAX_BTNS_ADMIN,
                    heuristic_buttons,
                    parse_gf_btns,
                )

                raw, model_btns = parse_gf_btns(
                    raw,
                    max_btns=MAX_BTNS_ADMIN if kind == "chat_admin" else None,
                )
                if submitted_draft_id and kind != "chat_admin":
                    quick_btn_specs = []
                elif kind == "chat_admin":
                    from app.services.agent.admin_chat_kb import (
                        heuristic_admin_buttons,
                        merge_admin_followups,
                        panel_from_tools,
                    )

                    quick_btn_specs = merge_admin_followups(
                        tool_followups=agent_followups,
                        model_btns=model_btns,
                        heuristic=(
                            None
                            if agent_followups
                            else heuristic_admin_buttons(
                                reply_text=raw or "",
                                question=question,
                            )
                        ),
                    )
                    agent_panel = panel_from_tools(
                        agent_tool_trace, explicit=agent_panel
                    )
                else:
                    from app.services.agent.quick_btns import drop_vote_buttons
                    from app.services.program_vote import is_program_vote_enabled

                    try:
                        async with SessionLocal() as vs:
                            vote_on = await is_program_vote_enabled(vs)
                    except Exception:
                        vote_on = False
                    if not model_btns:
                        quick_btn_specs = heuristic_buttons(
                            reply_text=raw or "",
                            question=question,
                            has_submitted_draft=False,
                            vote_enabled=vote_on,
                        )
                    else:
                        quick_btn_specs = model_btns
                    if not vote_on:
                        quick_btn_specs = drop_vote_buttons(quick_btn_specs)

            if kind == "live_set":
                from app.services.week_plan import parse_gf_next, sanitize_gf_suggest

                raw, suggest, explicit_none = parse_gf_next(raw)
                is_bw = bool(live and (live.get("bw") or live.get("bodyweight")))
                suggest = sanitize_gf_suggest(suggest, bodyweight=is_bw)
                pw = (live or {}).get("pinned_weight")
                if (
                    suggest
                    and pw is not None
                    and not is_bw
                    and not int((live or {}).get("drop_index") or 0)
                    and suggest.get("kg") is not None
                ):
                    suggest["kg"] = float(pw)
                if not (raw or "").strip():
                    raw = "Без текста — только служебная метка. Продолжай лог."
                if fsm_state is not None:
                    try:
                        if explicit_none:
                            await fsm_state.update_data(live_suggest=None)
                        elif suggest is not None:
                            cur = await fsm_state.get_data()
                            live_ex = live.get("exercise_id") if live else focus_exercise_id
                            live_sid = live.get("session_id") if live else focus_session_id
                            stale = False
                            if (
                                live_ex is not None
                                and cur.get("exercise_id") is not None
                                and cur.get("exercise_id") != live_ex
                            ):
                                stale = True
                            if (
                                live_sid is not None
                                and cur.get("session_id") is not None
                                and cur.get("session_id") != live_sid
                            ):
                                stale = True
                            if stale:
                                logger.info(
                                    "Skip stale live_suggest ex=%s sid=%s fsm_ex=%s fsm_sid=%s",
                                    live_ex,
                                    live_sid,
                                    cur.get("exercise_id"),
                                    cur.get("session_id"),
                                )
                            else:
                                for_set = None
                                if live and live.get("current_set") is not None:
                                    try:
                                        for_set = int(live["current_set"])
                                    except (TypeError, ValueError):
                                        for_set = None
                                payload = dict(suggest)
                                if for_set is not None:
                                    payload["for_set"] = for_set
                                if live_ex is not None:
                                    payload["exercise_id"] = live_ex
                                fsm_updates: dict[str, Any] = {"live_suggest": payload}
                                if is_bw:
                                    fsm_updates["draft_weight"] = 0.0
                                elif suggest.get("kg") is not None:
                                    fsm_updates["draft_weight"] = float(suggest["kg"])
                                    fsm_updates["ai_plan_kg"] = float(suggest["kg"])
                                if suggest.get("reps") is not None:
                                    fsm_updates["ai_plan_reps"] = int(suggest["reps"])
                                    fsm_updates["smart_default_reps"] = int(suggest["reps"])
                                if suggest.get("rpe") is not None:
                                    fsm_updates["ai_plan_rpe"] = int(suggest["rpe"])
                                await fsm_state.update_data(**fsm_updates)
                    except Exception:
                        logger.exception("Failed to store live_suggest in FSM")

            history_assistant = raw
            if kind == "chat_admin":
                # Keep stored admin thread short so later replies don't restitch
                # prior cards into one blob. Fresh JSON snapshot is enough.
                user_summary = (question or "").strip()[:500]
                full = (raw or "").strip()
                # Proposals/questions sit at the end — keep the tail for «давай».
                if len(full) > 1400:
                    full = f"{full[:300]}\n…\n{full[-1000:]}"
                history_assistant = full
            elif kind in _AGENT_KINDS and question:
                user_summary = question.strip()
                if agent_actions:
                    action_note = "; ".join(agent_actions[:8])
                    if len(agent_actions) > 8:
                        action_note += f"; +{len(agent_actions) - 8}"
                    history_assistant = f"{raw}\n\n[действия: {action_note}]"
            elif kind == "live_set" and live:
                user_summary = (
                    f"[live_set] ex={live.get('exercise_name') or focus_exercise_name} "
                    f"set={live.get('current_set')} kg={live.get('draft_weight')} "
                    f"done={live.get('sets_done')}"
                )
            else:
                user_summary = (
                    f"[разбор:{kind}] "
                    f"ex={focus_exercise_name or focus.get('exercise_name')} "
                    f"sid={focus_session_id} "
                    f"sessions={len((athlete.get('sessions') or []))} "
                    f"window={athlete.get('window_days')}"
                )
            try:
                async with SessionLocal() as session:
                    if kind == "chat_group" and group_chat_db_id is not None:
                        from app.services.nn_group_dialog import append_group_turn

                        await append_group_turn(
                            session,
                            group_chat_db_id,
                            role="user",
                            content=user_summary,
                            author_user_id=user_id,
                        )
                        await append_group_turn(
                            session,
                            group_chat_db_id,
                            role="assistant",
                            content=history_assistant,
                        )
                    else:
                        await append_dialog_turn(
                            session,
                            user_id,
                            role="user",
                            content=user_summary,
                            kind=kind,
                        )
                        await append_dialog_turn(
                            session,
                            user_id,
                            role="assistant",
                            content=history_assistant,
                            kind=kind,
                        )
                    await session.commit()
            except Exception:
                logger.exception("Dialog history save failed (reply still sent)")

            from app.services.coach_markdown import (
                append_text,
                expand_outbound,
                prepend_text,
                render_coach_message,
            )

            if named_result is not None and kind in _AGENT_KINDS:
                try:
                    from app.services.program_draft_edit import augment_draft_reply

                    async with SessionLocal() as session:
                        raw = await augment_draft_reply(
                            session,
                            raw=raw or "",
                            result=named_result,
                            question=question,
                            user_id=user_id,
                            bot=bot,
                        )
                except Exception:
                    logger.exception("draft reply note failed")

            pretty = kind in {
                "chat",
                "chat_group",
                "session",
                "week",
                "month",
                "exercise",
                "session_group",
                "week_group",
            }
            segments = render_coach_message(raw, pretty=pretty, images=True)
            if kind in _AGENT_KINDS:
                # Chat replies look like a person talking — no “Ответ тренера” header.
                title = None
            elif kind == "live_set":
                title = "Совет по подходу"
            elif kind == "session":
                title = "Разбор тренировки"
            elif kind == "week":
                title = "Недельный разбор"
            else:
                title = "ИИ-разбор"
            if title is not None:
                prepend_text(
                    segments,
                    f"{ui.ICO_NN} <b>{title}</b>",
                    f"{ui.ICO_NN} {title}",
                )
            # Temporary debug: show which tools fired (not saved to dialog history).
            tools_footer = ""
            tools_footer_plain = ""
            if kind in _AGENT_KINDS and agent_tool_trace:
                from app.services.agent.tools_footer import (
                    format_agent_tools_footer,
                    format_agent_tools_footer_plain,
                )

                tools_footer = format_agent_tools_footer(agent_tool_trace)
                tools_footer_plain = format_agent_tools_footer_plain(agent_tool_trace)
                if tools_footer:
                    append_text(segments, tools_footer, tools_footer_plain)

            reply_markup = None
            if kind == "chat_admin":
                try:
                    from app.services.agent.admin_chat_kb import (
                        FOLLOWUP_PER_ROW,
                        admin_chat_reply_kb,
                    )
                    from app.services.agent.admin_ops import get_draft
                    from app.services.agent.quick_btns import (
                        quick_reply_rows,
                        store_quick_replies,
                    )

                    quick_rows = []
                    op_summary = None
                    if quick_btn_specs:
                        async with SessionLocal() as session:
                            rows = await store_quick_replies(
                                session,
                                user_id=user_id,
                                chat_id=chat_id,
                                buttons=quick_btn_specs,
                                kind=kind,
                                max_btns=9,
                            )
                            await session.commit()
                            quick_rows = quick_reply_rows(
                                rows, per_row=FOLLOWUP_PER_ROW
                            )
                    op_card_html = None
                    if agent_op_draft_id is not None:
                        from app.services.agent.admin_ops import format_op_draft_html

                        async with SessionLocal() as session:
                            drow = await get_draft(session, int(agent_op_draft_id))
                            if drow is not None and drow.status == "open":
                                op_summary = drow.summary
                                try:
                                    op_card_html = await format_op_draft_html(
                                        session, drow
                                    )
                                except Exception:
                                    logger.debug(
                                        "op draft preview failed", exc_info=True
                                    )
                                    op_card_html = None
                            else:
                                agent_op_draft_id = None
                    if agent_op_draft_id is not None:
                        card = op_card_html or (
                            f"<b>Черновик #{agent_op_draft_id}</b>\n"
                            f"{ui.esc(op_summary or '—')}\n"
                            f"<i>Применить или отклонить кнопками ниже.</i>"
                        )
                        append_text(
                            segments,
                            f"<blockquote>{card}</blockquote>",
                            ui.coach_plain(card),
                        )
                    reply_markup = admin_chat_reply_kb(
                        quick_rows,
                        panel=agent_panel,
                        op_draft_id=agent_op_draft_id,
                        op_summary=op_summary,
                    )
                except Exception:
                    logger.exception("Admin chat keyboard failed")
                    from app.services.agent.admin_chat_kb import admin_chat_home_kb

                    reply_markup = admin_chat_home_kb()
            elif kind in _AGENT_KINDS and quick_btn_specs:
                try:
                    from app.services.agent.quick_btns import (
                        quick_replies_kb,
                        store_quick_replies,
                    )

                    async with SessionLocal() as session:
                        rows = await store_quick_replies(
                            session,
                            user_id=user_id,
                            chat_id=chat_id,
                            buttons=quick_btn_specs,
                            kind=kind,
                            group_chat_db_id=group_chat_db_id,
                            crew_id=group_crew_id,
                        )
                        await session.commit()
                        reply_markup = quick_replies_kb(rows)
                except Exception:
                    logger.exception("Quick reply buttons store failed")
                    reply_markup = None

            outbound = expand_outbound(segments)
            from app.services.agent.live import thread_kwargs

            await _deliver_coach_parts(
                bot=bot,
                chat_id=chat_id,
                waiting_message=waiting_message,
                parts=outbound,
                reply_markup=reply_markup,
                send_kwargs=thread_kwargs(
                    kind=kind,
                    reply_to_message_id=reply_to_message_id,
                    message_thread_id=message_thread_id,
                ),
            )
            if named_result is not None and kind in _AGENT_KINDS:
                await _settle_named_draft(
                    bot,
                    result=named_result,
                    chat_id=chat_id,
                    user_id=user_id,
                    question=question,
                    bot_message_id=getattr(waiting_message, "message_id", None),
                    user_message_id=user_message_id,
                    is_private=kind == "chat",
                )

        if kind in _AGENT_KINDS and kind != "chat_admin" and submitted_draft_id:
            try:
                from app.db.models import AgentDraft
                from app.handlers.agent import send_draft_card
                from app.services.agent.drafts import base_dict, draft_dict
                from app.services.program_proposal import compute_diff

                async with SessionLocal() as session:
                    row = await session.get(AgentDraft, submitted_draft_id)
                    if row is not None and row.status == "submitted":
                        diff = compute_diff(base_dict(row), draft_dict(row))
                        await send_draft_card(bot, chat_id, row.id, diff)
            except Exception:
                logger.exception("Agent draft card send failed")

        if kind == "live_set":
            await log_action(
                user_id,
                "coach.live",
                detail=(
                    focus_exercise_name
                    or (live or {}).get("exercise_name")
                    or None
                ),
                entity_type="session",
                entity_id=focus_session_id,
            )
        elif kind in _AGENT_KINDS:
            await log_action(
                user_id,
                "coach.chat_group" if kind == "chat_group" else "coach.chat",
                detail=(question or "")[:120] or None,
            )
        else:
            await log_action(
                user_id,
                "coach.digest",
                detail=kind,
                entity_type="session" if focus_session_id else None,
                entity_id=focus_session_id,
            )
    except Exception:
        logger.exception("Coach delivery failed")
        try:
            if waiting_message is not None:
                await waiting_message.edit_text(
                    f"{ui.ICO_NN} Ошибка при разборе. Попробуй позже."
                )
        except Exception:
            pass


from app.services.coach_ask import (  # noqa: E402
    dismiss_waiting as _dismiss_waiting,
    remember_ask_turn as _remember_ask_turn,
)


async def _settle_named_draft(
    bot: Bot,
    *,
    result: Any,
    chat_id: int,
    user_id: int,
    question: str | None,
    bot_message_id: int | None,
    user_message_id: int | None,
    is_private: bool,
) -> None:
    """Refresh the posted draft card and keep the edit thread alive."""
    del question  # approval is recorded in augment_draft_reply before send
    if getattr(result, "program_draft_id", None) is None:
        return
    from app.services.program_draft_edit import finish_draft_turn

    await finish_draft_turn(
        bot,
        result=result,
        chat_id=chat_id,
        user_id=user_id,
        bot_message_id=bot_message_id,
        user_message_id=user_message_id,
        is_private=is_private,
    )
