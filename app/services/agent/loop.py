"""Agent turn: native tool loop or GF_ACTION text fallback."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.config import get_settings
from app.db.session import SessionLocal
from app.services.agent.context import AgentContext
from app.services.agent.drafts import get_open_draft
from app.services.agent.gf_action import parse_gf_actions
from app.services.agent.quick_btns import GF_BTNS_PROMPT
from app.services.agent.tools import (
    ALWAYS_ON_TOOLS,
    execute_tool,
    gemini_function_declarations,
    openai_tools_schema,
    tool_progress_label,
    tools_text_catalog,
)
from app.services.coach_prompts import resolve_system_prompt_for, user_prompt_for
from app.services.coach_usage import is_quota_exhausted, record_usage
from app.services.llm_providers import (
    chat_coach_thinking,
    generate_with_provider,
    generate_with_provider_tools,
    get_active_provider_id,
    get_provider_spec,
    mark_tools_unsupported,
    provider_configured,
    provider_supports_tools,
)
from app.services.llm_retry import (
    CONTINUE_USER_PROMPT,
    agent_max_tokens,
    continue_length_cut,
    is_length_finish,
    log_length_cut,
    should_continue_length_cut,
    should_retry_empty_or_length,
)
logger = logging.getLogger("gymflex.agent")

AGENT_PROMPT_BLOCK = """
## Агентские команды (tools) — ПРИОРИТЕТ НАД форматом карточек
Ты РЕДАКТИРУЕШЬ программу через tools, а не советуешь карточками.
Если юзер просит изменить / добавить / убрать / составить / создать / заменить:
- НЕ пиши «Факт/Совет/Итог» и НЕ имитируй действия текстом вроде [действия: …].
- ОБЯЗАТЕЛЬНО вызови настоящие tools (или строки GF_ACTION).
- Цепочка: open_draft → get_program (если нужны ключи) → правки → submit_draft.
- После успеха: 1–3 предложения. Diff и кнопку «Применить» покажет бот.

Правила:
1) Профиль — get_profile / update_profile.
2) day_key / ex_key бери из ответа get_program/open_draft (id:… / new:…).
   Можно передать имя дня/упражнения — бот сам найдёт.
3) Не применяй сам — только submit_draft.
4) Новая программа (только ЛИЧКА): open_draft(new_program_name=…).
5) Нет в каталоге — add_exercise создаст custom.
6) Не тащи старые просьбы из истории, если юзер сейчас просит другое.
7) Совет без tools — только на явный вопрос «что думаешь», без «измени/замени».
8) В ОБЩЕМ чате: правь ТОЛЬКО программу тусовки (open_draft без new_program_name).
   Apply применит сразу (голосование — только если админ включил).
   Не создавай новую solo-программу.
9) Если уже идёт голосование — open_draft подхватит ЕГО черновик; правь дальше
   (например «замени присед на присед в смите») и снова submit_draft.
10) Замена упражнения: предпочтительно replace_exercise(ex_key, name, …)
    на той же позиции — не remove+add+move.
11) Суперсет (≥2 упражнения одного дня): set_superset(ex_keys=[…])
    или ex_key_a+ex_key_b; снять — clear_superset(ex_key|pair_key).
12) Много правок сразу в scratch — edit_draft(ops=[...]).
    Именованный черновик (сессия «Править» / ответ на карточку) —
    edit_program_draft с теми же op, не edit_draft и не save_program_draft.
13) Сегодняшний день без правки графика — override_today(day_key).
14) Тренажёр занят в сессии — replace_today_exercise.
15) Записать подход текстом — log_set(name, kg, reps).
16) Прогресс / история / «как идёт жим» — СНАЧАЛА get_progress_summary
    и/или get_exercise_history. Не выдумывай цифры только из athlete JSON.
17) Ротация (fullbody A/B, A/B/C — без привязки к дню недели):
    set_schedule_mode(mode="rotation"), дни — add_day/rename_day,
    порядок круга — reorder_days(day_keys=[...все дни...]).
    reminder_weekdays — только когда напоминать (0=Пн..6=Вс).
    Следующий день у каждого свой (your_next_day в get_program).
    Вернуть график пн–вс: set_schedule_mode(mode="weekdays") и set_schedule.
""".strip()

_GROUP_EDIT_BLOCK = (
    "\n\n[система] Ты в общем чате тусовки. "
    "open_draft() без аргументов — программа ЭТОГО чата (crew_id ниже); "
    "если уже есть голосование — продолжи с него. "
    "НЕ вызывай new_program_name. Правки → submit_draft → Apply "
    "(сразу в программу, либо голосование — если включено админом). "
    "Вариант на выбор без смены программы — save_program_draft, не submit_draft. "
    "Голосование между вариантами запускают в чате командой /drafts."
)

PROGRAM_VARIANT_NOTE = """
## Именованные варианты программы
Это не open_draft. open_draft → submit_draft применяет правку (или да/нет, если голосование включено).
save_program_draft(name, program=...) сохраняет целый вариант и НЕ трогает живую программу.
from_open_draft=true — снять уже собранный open_draft как вариант.
Несколько вариантов в тусовке сравнивают голосованием: команда /drafts в чате.
Когда просят «сохрани как вариант», «черновик программы», «давай на выбор» — вызови save_program_draft, не ограничивайся текстом.
Поправить уже сохранённый вариант (ответ на карточку, кнопка «Править», «в Смите», «убрать») — edit_program_draft, не новый save_program_draft.
""".strip()

_VOTE_OFF_NOTE = """
## Голосования ВЫКЛЮЧЕНЫ админом
- Голосований за программу нет: «Применить» сразу меняет программу.
- Не упоминай голосование, «кто не проголосовал», «единогласно приняли».
- Старые сообщения чата про голосования/суперсеты/состав дня — устарели.
  Что сейчас в программе (включая суперсеты, поле superset) — только из get_program.
""".strip()

_GF_ACTION_EXAMPLE = """
Пример (каждая команда — отдельная строка, строго JSON):
GF_ACTION: {"name": "open_draft", "args": {}}
GF_ACTION: {"name": "remove_exercise", "args": {"ex_key": "Хаммер плечи"}}
GF_ACTION: {"name": "add_exercise", "args": {"day_key": "День спины", "name": "Махи гантелями на среднюю дельту", "sets": 3, "reps_min": 12, "reps_max": 15, "weight_step": 1}}
GF_ACTION: {"name": "submit_draft", "args": {}}
Потом короткий текст пользователю. Без строки [действия: …].
""".strip()

ONBOARDING_BLOCK = """
## Онбординг
Юзер ещё не прошёл анкету. Познакомься коротко, узнай:
имя, вес (кг), стаж в месяцах (или годах — переведи), пол (М/Ж → sex=male|female),
цель, сколько дней в неделю.
Вызови update_profile когда появятся имя+вес+стаж+пол — без sex анкета не закроется.
Потом предложи собрать программу через open_draft(new_program_name=…) и упражнения.
Не устраивай допрос списком — 1–2 вопроса за сообщение; пол спроси естественно.
""".strip()

_EDIT_INTENT_RE = None
_CONFIRM_INTENT_RE = None
_SUGGESTION_RE = None


def _edit_intent(question: str | None) -> bool:
    """True if user asks to change/create a program (must use tools)."""
    global _EDIT_INTENT_RE
    import re

    if _EDIT_INTENT_RE is None:
        _EDIT_INTENT_RE = re.compile(
            r"(?i)\b("
            r"измени|поменяй|замени|убери|удали|добавь|вставь|"
            r"составь|создай|сделай\s+программ|редактир|"
            r"переимен|поставь|назначь|новый\s+день|новый\s+шаблон|"
            r"хочу\s+вместо|а\s+без\s+\w+\s+можно|"
            r"суперсет\w*|супер-сет\w*|superset|объедини|соедини|"
            r"раздели|разъедини|переставь|перемести|"
            r"сохран\w*.{0,24}черновик|сохран\w*.{0,24}вариант|"
            r"вариант\w*\s+програм\w*|черновик\w*\s+програм\w*|"
            r"open_draft|submit_draft|replace_exercise|set_superset|clear_superset|"
            r"save_program_draft"
            r")\b"
        )
    return bool(_EDIT_INTENT_RE.search(question or ""))


_DATA_INTENT_RE = None


def _data_tool_intent(question: str | None) -> bool:
    """True if user asks for DB facts (progress/history/votes) — must call tools."""
    global _DATA_INTENT_RE
    import re

    if _DATA_INTENT_RE is None:
        _DATA_INTENT_RE = re.compile(
            r"(?i)("
            r"прогресс|история|динамик|рейтинг|посещаем|явк|"
            r"баг|багрепорт|баг.?репорт|не\s+работает|сломал|"
            r"excel|xlsx|выгруз|таблиц|"
            r"как\s+ид[её]т|сколько\s+(жал|тянул|поднял)|"
            r"последн\w*\s+(подход|сет|трениров|жим)|"
            r"кто\s+(ещё\s+)?не\s+голос|статус\s+голос|голосован|"
            r"get_progress|get_crew_attendance|get_exercise_history|"
            r"get_vote_status|report_bug|export_excel"
            r")"
        )
    return bool(_DATA_INTENT_RE.search(question or ""))


def _confirm_intent(question: str | None, history: list[dict[str, str]] | None) -> bool:
    """«Давай / го / ок» after assistant suggested a program change."""
    global _CONFIRM_INTENT_RE, _SUGGESTION_RE
    import re

    if _CONFIRM_INTENT_RE is None:
        _CONFIRM_INTENT_RE = re.compile(
            r"(?i)^\s*("
            r"давай(?:\s+так)?|го|ок(?:ей)?|хорошо|согласен|"
            r"да,?\s*сделай(?:\s+так)?|да\s+давай|меняй|применяй|"
            r"сделай\s+как\s+предложил|как\s+ты\s+сказал"
            r")\b"
        )
    if _SUGGESTION_RE is None:
        _SUGGESTION_RE = re.compile(
            r"(?i)("
            r"предлагаю|можно\s+замени|вместо|убер|добав|"
            r"имеет\s+смысл|я\s+бы\s+|стоит\s+постав"
            r")"
        )
    q = (question or "").strip()
    if not q or not _CONFIRM_INTENT_RE.search(q):
        return False
    for turn in reversed(history or []):
        if (turn.get("role") or "") != "assistant":
            continue
        content = turn.get("content") or ""
        return bool(_SUGGESTION_RE.search(content))
    return False


_EDIT_FORCE_BLOCK = (
    "\n\n[система] Юзер просит ИЗМЕНИТЬ программу. "
    "Сначала вызови tools (open_draft → правки → submit_draft). "
    "Для замены упражнения — replace_exercise. "
    "Если просят СОХРАНИТЬ вариант / черновик программы на выбор, не меняя живую — "
    "save_program_draft(name, program=...), не submit_draft. "
    "Ответ только текстом-советом без tools — ОШИБКА."
)

_ADVICE_FORCE_BLOCK = (
    "\n\n[система] Это вопрос-СОВЕТ / оценка, НЕ правка программы. "
    "Можно читать: get_program, get_exercise_history, get_progress_summary, "
    "search_exercises, get_vote_status, get_profile, list_programs. "
    "НЕ вызывай open_draft, submit_draft, add/remove/update/replace. "
    "НЕ создавай черновик. НЕ вспоминай старые просьбы «составь программу»."
)

_DATA_FORCE_BLOCK = (
    "\n\n[система] Юзер просит ФАКТЫ из базы (прогресс / история / голосование). "
    "СНАЧАЛА вызови tool: get_progress_summary и/или get_exercise_history "
    "(или get_vote_status). Ответ без tool — ОШИБКА. "
    "Цифры бери только из ответа tool, не из памяти athlete JSON."
)

AGENT_DATA_POLICY = """
## Источники данных (агентский чат) — важнее правил «только из JSON» выше
- JSON здесь КОРОТКИЙ: today, schedule, user, adherence, exercise_state (ww/pw),
  last_sessions, last_same_day (прошлый раз по сегодняшнему дню), memory.
- Полная история подходов, прогресс, программа целиком, голосование — ТОЛЬКО через tools
  (get_exercise_history, get_progress_summary, get_program, get_vote_status).
- «Цифры только из JSON» = только из JSON и ответов tools. Нет данных — вызови tool,
  а не выдумывай и не пиши «нет данных», пока не проверил tool.
- Не зови tools, если ответ уже есть в коротком JSON (сегодня, расписание, рабочий вес).
- Баг / не работает / сломалось / ошибка UI → сразу report_bug(description=…);
  подтверди юзеру номер репорта. Не путай с вылетами хендлеров (это админские tools).
- «Выгрузи в excel / xlsx / таблицу» → export_excel(filename, sheets=
  [{name, headers, rows}, …]); файл уходит документом в чат.
  Сгенерированный контент (анекдоты и т.п.) клади СРАЗУ в rows одного
  export_excel — не копи накопленный текст в историю tools за много раундов
  (иначе context window).
""".strip()

LIVE_DIALOG_BLOCK = """
## Живой диалог (send_update / ask_user)
Пока ты молчишь, пользователь видит только «печатает…». Не делай отдельный ход
ради приветствия — это лишний вызов модели.

1) Длинная задача (несколько tools, программа, история, сравнение):
   ПЕРВЫМ вызовом send_update — одна короткая фраза, что сделаешь.
   Пример: «Сейчас гляну твою программу и историю, потом предложу варианты».
   Если в том же шаге уже написал такую фразу текстом — второй раз не шли.
2) send_update(text) — прогресс или промежуточная находка, потом продолжай tools.
   Не спамь: один ack и ещё пара сообщений. Финальный ответ — обычным текстом,
   не через send_update. Если delivered=false (лимит) — больше не вызывай его.
3) ask_user(question, options, allow_text) — только когда без ответа человека
   нельзя честно выбрать: два равноценных плана, неясная цель, противоречие.
   Не спрашивай очевидное, то что уже есть в профиле или JSON, «продолжить?»,
   подтверждение правки (для этого кнопка «Применить») и мелочи, где можно
   самому взять разумный вариант и оговорить его.
   Один вопрос за раз. options — 2–4 короткие подписи кнопок.
   allow_text=true, если уместен свой ответ словами; false — только кнопки.
   В том же шаге после ask_user других tools не вызывай: ход встанет на паузу,
   ответ придёт в result этого tool.
4) Короткий ответ без tools — сразу текст, без send_update и без вопроса.
""".strip()

_JSON_ONLY_FOOTER = (
    "НАПОМИНАНИЕ: каждая цифра и каждый факт в ответе — только из JSON выше. "
    "Ничего не выдумывай."
)
_AGENT_FOOTER = (
    "НАПОМИНАНИЕ: каждая цифра и каждый факт — только из JSON выше или из ответов tools. "
    "Ничего не выдумывай."
)

_ADVICE_SYSTEM_NOTE = """
## Этот ход — только совет (read-only tools)
Можно смотреть программу/историю/прогресс/голосование. Нельзя менять черновик.
Исключения: report_bug (баг) и export_excel (файл в чат) — всегда можно.
Прогресс и история подходов — только через get_progress_summary /
get_exercise_history, не из головы.
Не имитируй [действия:] и не обещай кнопку «Применить».
""".strip()


@dataclass
class AgentTurnResult:
    text: str | None = None
    submitted_draft_id: int | None = None
    actions: list[str] = field(default_factory=list)
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    followups: list[dict[str, str]] = field(default_factory=list)
    panel: str | None = None
    op_draft_id: int | None = None
    admin_card_html: str | None = None
    status: str = "ok"
    error: str | None = None
    onboarding_just_finished: bool = False
    # ask_user: checkpoint (messages + pending tool call) until the user answers.
    pause_state: dict[str, Any] | None = None
    ask_text: str | None = None
    paused_run_id: int | None = None
    program_draft_id: int | None = None
    draft_edit_note: str | None = None


def _history_to_openai(history: list[dict[str, str]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for turn in history or []:
        role = turn.get("role") or "user"
        if role not in {"user", "assistant", "system"}:
            role = "user"
        content = (turn.get("content") or "").strip()
        if content:
            out.append({"role": role, "content": content})
    return out


def _history_to_gemini(history: list[dict[str, str]]) -> list[dict[str, Any]]:
    contents: list[dict[str, Any]] = []
    for turn in history or []:
        role = turn.get("role") or "user"
        g_role = "model" if role == "assistant" else "user"
        content = (turn.get("content") or "").strip()
        if content:
            contents.append({"role": g_role, "parts": [{"text": content}]})
    return contents


async def _build_system(
    kind: str,
    *,
    onboarding_done: bool,
    use_native: bool,
    allow_mutate: bool = True,
    allowed_tools: set[str] | frozenset[str] | None = None,
    user_id: int | None = None,
    group_chat_id: int | None = None,
) -> str:
    base = await resolve_system_prompt_for(
        kind, user_id=user_id, group_chat_id=group_chat_id
    )
    parts = [base, "", AGENT_DATA_POLICY, "", LIVE_DIALOG_BLOCK]
    if allow_mutate:
        parts.extend(["", AGENT_PROMPT_BLOCK])
        if not onboarding_done:
            parts.extend(["", ONBOARDING_BLOCK])
    else:
        parts.extend(["", _ADVICE_SYSTEM_NOTE])
    if allow_mutate and kind in {"chat", "chat_group"}:
        parts.extend(["", PROGRAM_VARIANT_NOTE])
    # Quick-reply buttons for both advice and edit turns
    parts.extend(["", GF_BTNS_PROMPT])
    if not use_native and allowed_tools is not None:
        parts.extend(
            [
                "",
                "## Текстовый протокол (native tools недоступны)",
                tools_text_catalog(allowed_tools),
                _GF_ACTION_EXAMPLE if allow_mutate else "",
                "Пиши ТОЛЬКО строки GF_ACTION: {json} — по одной на вызов. "
                "Пользователь их не увидит. Не пиши [действия: …]."
                if allow_mutate
                else "Для совета GF_ACTION только read-only (get_* / search / list).",
            ]
        )
    elif not use_native and allow_mutate:
        parts.extend(
            [
                "",
                "## Текстовый протокол (native tools недоступны)",
                tools_text_catalog(),
                _GF_ACTION_EXAMPLE,
                "Пиши ТОЛЬКО строки GF_ACTION: {json} — по одной на вызов. "
                "Пользователь их не увидит. Не пиши [действия: …].",
            ]
        )
    system = "\n".join(parts)
    from app.services.agent.self_feedback import feedback_system_suffix

    extra = feedback_system_suffix()
    if extra:
        system = f"{system}\n\n{extra}"
    return system


def _visible_tool_progress(names: list[str]) -> str | None:
    """Progress line for the user. Hide the developer-only feedback tool."""
    from app.services.agent.self_feedback import REPORT_FRICTION

    labels = [
        tool_progress_label(name)
        for name in names
        if name and name != REPORT_FRICTION
    ]
    if not labels:
        return None
    label_line = " · ".join(labels[:3])
    if len(labels) > 3:
        label_line += f" · +{len(labels) - 3}"
    return label_line


def _looks_like_fake_actions(text: str | None) -> bool:
    if not text:
        return False
    low = text.lower()
    if "[действия:" in low:
        return True
    # Claimed tool chain without real protocol
    if "submit_draft" in low and "gf_action" not in low:
        return True
    return False


def _strip_fake_action_noise(text: str | None) -> str:
    import re

    if not text:
        return ""
    out = re.sub(r"(?is)\[действия:\s*.*?\]", "", text)
    out = re.sub(r"(?im)^[ \t]*\[действия:.*$", "", out)
    return out.strip()


async def _athlete_json(user_id: int) -> tuple[dict[str, Any], str]:
    from app.services.coach_context import build_coach_context

    from app.services.agent.slim_context import slim_athlete

    async with SessionLocal() as session:
        athlete = slim_athlete(
            await build_coach_context(session, user_id, kind="chat")
        )
        user_meta = athlete.get("user") or {}
        label = (
            user_meta.get("name")
            or user_meta.get("display_name")
            or user_meta.get("code")
            or "?"
        )
    return athlete, str(label)


ProgressCallback = Callable[[str], Awaitable[None]]


async def _emit_progress(
    on_progress: ProgressCallback | None,
    text: str,
) -> None:
    if on_progress is None:
        return
    try:
        await on_progress(text)
    except Exception:
        logger.debug("agent progress callback failed", exc_info=True)


async def run_agent_turn(
    *,
    user_id: int,
    question: str,
    history: list[dict[str, str]] | None = None,
    recent_screen: list[dict[str, Any]] | None = None,
    user_label: str | None = None,
    kind: str = "chat",
    athlete_payload: dict[str, Any] | None = None,
    on_progress: ProgressCallback | None = None,
    default_crew_id: int | None = None,
    bot: Any | None = None,
    chat_id: int | None = None,
    group_chat_db_id: int | None = None,
    reply_to_message_id: int | None = None,
    message_thread_id: int | None = None,
    program_draft_id: int | None = None,
) -> AgentTurnResult:
    """One user message → possibly multi-step tool loop → final text."""
    import time

    started = time.monotonic()
    settings = get_settings()
    is_admin_chat = kind == "chat_admin"
    prompt_kind = (
        "chat_admin"
        if is_admin_chat
        else (kind if kind in {"chat", "chat_group"} else "chat")
    )
    if not settings.nn_enabled:
        return AgentTurnResult(status="error", error="nn_disabled")

    try:
        async with SessionLocal() as session:
            exhausted, reason = await is_quota_exhausted(session)
            if exhausted:
                return AgentTurnResult(status="error", error=f"soft_block:{reason}")
            from app.services.ai_quota import check_quota

            ok_ai, _ai_reason, _snap = await check_quota(
                session,
                kind=prompt_kind,
                user_id=user_id,
                group_chat_id=group_chat_db_id,
            )
            if not ok_ai:
                return AgentTurnResult(status="error", error="soft_block:ai_quota")
    except Exception:
        logger.debug("quota check failed", exc_info=True)

    pid = await get_active_provider_id()
    spec = get_provider_spec(pid)
    if spec is None or not provider_configured(spec):
        return AgentTurnResult(status="error", error="provider_not_configured")

    use_native = bool(spec.supports_tools and provider_supports_tools(pid))
    max_steps = max(1, int(settings.agent_max_steps or 6))
    if is_admin_chat:
        max_steps = max(max_steps, 8)

    if athlete_payload is not None:
        athlete = athlete_payload
        label = user_label or "?"
    elif is_admin_chat:
        from app.services.agent.admin_context import build_admin_context

        async with SessionLocal() as session:
            athlete = await build_admin_context(session)
        label = user_label or "admin"
    else:
        athlete, label = await _athlete_json(user_id)
        label = user_label or label

    from app import ui_copy as ui

    async with SessionLocal() as session:
        # Reload user in this session
        from sqlalchemy import select
        from app.db.models import User

        user = (
            await session.execute(select(User).where(User.id == user_id))
        ).scalar_one_or_none()
        if user is None:
            return AgentTurnResult(status="error", error="user_not_found")

        from app.services.agent.tool_policy import (
            get_enabled,
            place_from_kind,
            resolve_allowed,
        )

        policy_place = place_from_kind(prompt_kind)
        policy_enabled = await get_enabled(session, policy_place)
        bound_draft = None

        if is_admin_chat:
            from app.services.agent.admin_tools import ADMIN_PROMPT_BLOCK
            from app.services.agent.admin_chat_kb import ADMIN_GF_BTNS_PROMPT

            wants_edit = False
            wants_data = True
            allow_mutate = True
            allowed_tools = resolve_allowed(
                policy_place, policy_enabled, allow_mutate=True
            )
            allowed_tools |= set(ALWAYS_ON_TOOLS)
            use_native = use_native and bool(allowed_tools)
            draft = None
            group_bound = False
            ctx = AgentContext(
                session=session,
                user=user,
                draft=None,
                allowed_tools=allowed_tools,
                bot=bot,
                kind=prompt_kind,
                chat_id=chat_id,
                recent_screen=recent_screen,
                question=question,
                history=history,
                group_chat_db_id=group_chat_db_id,
            )
            base = await resolve_system_prompt_for(
                "chat_admin",
                user_id=user_id,
                group_chat_id=group_chat_db_id,
            )
            system_parts = [
                base,
                "",
                ADMIN_PROMPT_BLOCK,
                "",
                LIVE_DIALOG_BLOCK,
                "",
                ADMIN_GF_BTNS_PROMPT,
            ]
            if not use_native:
                system_parts.extend(
                    [
                        "",
                        "## Текстовый протокол",
                        tools_text_catalog(allowed_tools),
                        "Пиши GF_ACTION: {json} по одной на вызов, потом текст админу.",
                    ]
                )
            system = "\n".join(system_parts)
            from app.services.agent.self_feedback import feedback_system_suffix

            extra_fb = feedback_system_suffix()
            if extra_fb:
                system = f"{system}\n\n{extra_fb}"
        else:
            bound_draft = None
            if program_draft_id is not None:
                from app.db.models import ProgramDraft

                candidate = await session.get(ProgramDraft, int(program_draft_id))
                if candidate is not None and candidate.status == "open":
                    bound_draft = candidate
            wants_edit = _edit_intent(question) or _confirm_intent(
                question, history
            )
            if bound_draft is not None:
                from app.services.program_draft_edit import looks_like_draft_edit

                if looks_like_draft_edit(question):
                    wants_edit = True
            wants_data = (not wants_edit) and _data_tool_intent(question)
            # Mutate only on edit/onboarding; a named-draft session may edit too.
            allow_mutate = (
                wants_edit
                or not bool(user.onboarding_done)
                or bound_draft is not None
            )
            allowed_tools = resolve_allowed(
                policy_place, policy_enabled, allow_mutate=allow_mutate
            )
            allowed_tools |= set(ALWAYS_ON_TOOLS)
            if bound_draft is not None:
                allowed_tools = _named_draft_allowed(allowed_tools, policy_enabled)
            use_native = use_native and bool(allowed_tools)

            draft = await get_open_draft(session, user_id) if allow_mutate else None
            group_bound = prompt_kind == "chat_group" and default_crew_id is not None
            ctx = AgentContext(
                session=session,
                user=user,
                draft=draft,
                default_crew_id=default_crew_id,
                forbid_new_program=group_bound,
                allowed_tools=allowed_tools,
                bot=bot,
                kind=prompt_kind,
                chat_id=chat_id,
                recent_screen=recent_screen,
                question=question,
                history=history,
                group_chat_db_id=group_chat_db_id,
                program_draft_id=int(bound_draft.id) if bound_draft is not None else None,
            )
            system = await _build_system(
                prompt_kind,
                onboarding_done=bool(user.onboarding_done),
                use_native=use_native,
                allow_mutate=allow_mutate,
                allowed_tools=allowed_tools,
                user_id=user_id,
                group_chat_id=group_chat_db_id,
            )
        if group_bound and allow_mutate:
            system = (
                f"{system}\n\n## Программа этого чата\n"
                f"edit_crew_id={int(default_crew_id)}. "
                "open_draft() без аргументов открывает её. "
                "new_program_name запрещён."
            )
        if not is_admin_chat:
            from app.services.program_vote import is_program_vote_enabled

            try:
                vote_on = await is_program_vote_enabled(session)
            except Exception:
                vote_on = False
            if not vote_on:
                system = f"{system}\n\n{_VOTE_OFF_NOTE}"
            if bound_draft is not None:
                from app.services.program_draft_edit import named_draft_edit_block

                system = (
                    f"{system}\n\n"
                    + named_draft_edit_block(
                        int(bound_draft.id),
                        str(bound_draft.name or ""),
                        int(bound_draft.version or 1),
                    )
                )

        from app.services.agent.slim_context import (
            AGENT_DM_JSON_CAP,
            AGENT_GROUP_JSON_CAP,
            slim_group_payload,
        )

        if prompt_kind == "chat_group" and isinstance(athlete, dict):
            from app.services.agent.payload_trim import trim_chat_group_payload

            athlete = trim_chat_group_payload(athlete, question=question or "")
            athlete = slim_group_payload(athlete, question=question or "")
        try:
            athlete_json = json.dumps(athlete, ensure_ascii=False, default=str)
        except Exception:
            athlete_json = str(athlete)
        # Athlete JSON only in the first user message (not resent on tool steps).
        cap = AGENT_GROUP_JSON_CAP if prompt_kind == "chat_group" else AGENT_DM_JSON_CAP
        ctx_chars = len(athlete_json)
        if ctx_chars > cap:
            athlete_json = athlete_json[: cap - 10] + "…"

        user_text = await user_prompt_for(
            prompt_kind,
            athlete_json,
            {},
            locale="ru",
            question=question,
            recent_screen=recent_screen,
        )
        user_text = user_text.replace(_JSON_ONLY_FOOTER, _AGENT_FOOTER)

        def _clean_hist(src: list[dict[str, str]] | None, cap_n: int) -> list[dict[str, str]]:
            out: list[dict[str, str]] = []
            for turn in src or []:
                content = _strip_fake_action_noise(turn.get("content") or "")
                if not content:
                    continue
                if "[действия:" in (turn.get("content") or "").lower():
                    continue
                out.append(
                    {"role": turn.get("role") or "user", "content": content}
                )
            if len(out) > cap_n:
                out = out[-cap_n:]
            return out

        if is_admin_chat:
            user_text = (
                user_text
                + "\n\n[система] Админ-чат: сначала вызови нужный admin_* tool, "
                "потом ответь кратко. Цифры только из tools / JSON-сводки."
            )
            hist = _clean_hist(history, 4)
            await _emit_progress(
                on_progress, f"{ui.ICO_NN} Админ-агент · смотрю…"
            )
        elif wants_edit:
            user_text = user_text + _EDIT_FORCE_BLOCK
            if group_bound:
                user_text = (
                    user_text
                    + _GROUP_EDIT_BLOCK
                    + f"\nedit_crew_id={int(default_crew_id)}."
                )
            # Keep last 2 turns so «давай» after advice still has context
            hist = _clean_hist(history, 2)
            await _emit_progress(
                on_progress, f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · правка программы…"
            )
        elif not allow_mutate:
            user_text = user_text + _ADVICE_FORCE_BLOCK
            if wants_data:
                user_text = user_text + _DATA_FORCE_BLOCK
            hist = _clean_hist(history, 4)
            await _emit_progress(
                on_progress,
                (
                    f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · смотрю данные…"
                    if wants_data
                    else f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · разбираю вопрос…"
                ),
            )
        else:
            hist_cap = 10 if prompt_kind == "chat_group" else 6
            hist = _clean_hist(history, hist_cap)
            await _emit_progress(
                on_progress, f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · онбординг…"
            )

        _attach_live_chat(
            ctx,
            bot=bot,
            chat_id=chat_id,
            kind=prompt_kind,
            reply_to_message_id=reply_to_message_id,
            message_thread_id=message_thread_id,
        )

        result = await _run_loop(
            ctx=ctx,
            provider_id=pid,
            system=system,
            user_text=user_text,
            history=hist,
            use_native=use_native,
            max_steps=max_steps,
            user_id=user_id,
            user_label=label,
            on_progress=on_progress,
            prompt_kind=prompt_kind,
            allowed_tools=allowed_tools,
            allow_mutate=allow_mutate,
        )
        if result.status == "waiting_user" and result.pause_state:
            saved = await _persist_paused_turn(
                session,
                ctx=ctx,
                result=result,
                user_id=user_id,
                user_label=label,
                question=question,
                kind=prompt_kind,
                chat_id=chat_id,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
                group_chat_db_id=group_chat_db_id,
                default_crew_id=default_crew_id,
                bot=bot,
                ctx_chars=ctx_chars,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            return saved
        # Model skipped DB tools on a progress/history question — one retry
        if (
            wants_data
            and result.status == "ok"
            and not ctx.tool_trace
        ):
            logger.info(
                "data intent without tools user=%s — force retry", user_id
            )
            await _emit_progress(
                on_progress,
                (
                    f"{ui.ICO_NN} Админ-агент · tools…"
                    if is_admin_chat
                    else f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · запрашиваю прогресс…"
                ),
            )
            if is_admin_chat:
                retry_text = (
                    (question or "").strip()
                    + "\n\n[система] ОБЯЗАТЕЛЬНО вызови подходящий admin_* tool "
                    "(admin_overview / admin_list_proposals / admin_missing_today / …). "
                    "Без tool отвечать нельзя."
                )
            else:
                retry_text = (
                    (question or "").strip()
                    + "\n\n[система] ОБЯЗАТЕЛЬНО вызови get_progress_summary "
                    "(и при нужде get_exercise_history). "
                    "Без tool отвечать нельзя. Потом коротко перескажи цифры."
                )
            result = await _run_loop(
                ctx=ctx,
                provider_id=pid,
                system=system,
                user_text=retry_text,
                history=hist,
                use_native=use_native,
                max_steps=max_steps,
                user_id=user_id,
                user_label=label,
                on_progress=on_progress,
                prompt_kind=prompt_kind,
                allowed_tools=allowed_tools,
                allow_mutate=allow_mutate,
            )
        # Model ignored tools on an edit request — one hard retry via GF_ACTION
        if (
            (not is_admin_chat)
            and wants_edit
            and result.status == "ok"
            and not result.actions
            and not result.submitted_draft_id
        ):
            logger.info(
                "edit intent without tools user=%s — GF_ACTION retry", user_id
            )
            if use_native:
                mark_tools_unsupported(pid)
            system_fb = await _build_system(
                prompt_kind,
                onboarding_done=bool(user.onboarding_done),
                use_native=False,
                allow_mutate=True,
                allowed_tools=allowed_tools,
                user_id=user_id,
                group_chat_id=group_chat_db_id,
            )
            if bound_draft is not None:
                from app.services.program_draft_edit import named_draft_edit_block

                system_fb = (
                    f"{system_fb}\n\n"
                    + named_draft_edit_block(
                        int(bound_draft.id),
                        str(bound_draft.name or ""),
                        int(bound_draft.version or 1),
                    )
                )
            await _emit_progress(
                on_progress, f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · повтор через команды…"
            )
            if bound_draft is not None:
                retry_hint = (
                    "Вызови edit_program_draft(ops=[...]) по просьбе. "
                    "Не open_draft, не submit_draft, не save_program_draft."
                )
            else:
                retry_hint = (
                    "Цепочка: open_draft → replace/remove/add/update → submit_draft."
                )
            retry_text = (
                (question or "").strip()
                + "\n\n[система] Ответь ТОЛЬКО строками GF_ACTION (см. пример в system), "
                "без карточек и без [действия:]. "
                + retry_hint
            )
            result2 = await _text_loop(
                ctx=ctx,
                provider_id=pid,
                system=system_fb,
                user_text=retry_text,
                history=hist,
                max_steps=max_steps,
                user_id=user_id,
                user_label=label,
                on_progress=on_progress,
                allowed_tools=allowed_tools,
                allow_mutate=True,
                kind=prompt_kind,
            )
            if result2.actions or result2.submitted_draft_id:
                result = result2
            else:
                result = AgentTurnResult(
                    text=(
                        "Не смог применить правку командами. "
                        "Напиши ещё раз одной фразой: какой день, что убрать, что добавить."
                    ),
                    status="ok",
                    actions=[],
                )
        elif wants_edit and result.text and _looks_like_fake_actions(result.text):
            if not result.actions and not result.submitted_draft_id:
                result.text = (
                    "Не смог применить правку командами. "
                    "Напиши ещё раз одной фразой: какой день, что убрать, что добавить."
                )
            else:
                result.text = _strip_fake_action_noise(result.text) or result.text
        elif result.text:
            result.text = _strip_fake_action_noise(result.text) or result.text

        if not allow_mutate and result.text:
            result.text = _strip_fake_action_noise(result.text) or result.text
            if result.submitted_draft_id:
                result.submitted_draft_id = None

        # Prefer followups/panel accumulated on ctx (tools) over loop-local result
        if ctx.followups and not result.followups:
            result.followups = list(ctx.followups)
        elif ctx.followups:
            # merge unique, tools first
            seen = {b.get("q") for b in result.followups}
            for b in ctx.followups:
                if b.get("q") not in seen:
                    result.followups.append(b)
        if ctx.panel and not result.panel:
            result.panel = ctx.panel
        if ctx.op_draft_id and not result.op_draft_id:
            result.op_draft_id = ctx.op_draft_id
        if getattr(ctx, "admin_card_html", None) and not result.admin_card_html:
            result.admin_card_html = ctx.admin_card_html
        _stamp_named_draft(result, ctx)

        from app.services.agent.self_feedback import (
            collect_run_feedback,
            maybe_reflect,
            scrub_user_reply,
        )

        if result.text:
            cleaned = scrub_user_reply(result.text)
            if cleaned != result.text:
                result.text = cleaned or None
        reflected: list[dict[str, Any]] = []
        if result.status == "ok":
            reflected = await maybe_reflect(ctx, provider_id=pid)
        feedback_items = collect_run_feedback(ctx, extra=reflected)

        await _persist_agent_run(
            session,
            user_id=user_id,
            user_label=label,
            kind=prompt_kind,
            question=question,
            result=result,
            tool_trace=list(ctx.tool_trace),
            ctx_chars=ctx_chars,
            elapsed_ms=int((time.monotonic() - started) * 1000),
            ctx=ctx,
            feedback_items=feedback_items,
            bot=bot,
        )
        await session.commit()
        return result


async def _persist_agent_run(
    session,
    *,
    user_id: int,
    user_label: str,
    kind: str,
    question: str | None,
    result: AgentTurnResult,
    tool_trace: list[dict[str, Any]],
    ctx_chars: int | None = None,
    elapsed_ms: int | None = None,
    ctx: AgentContext | None = None,
    feedback_items: list[dict[str, Any]] | None = None,
    bot: Any | None = None,
) -> None:
    try:
        from app.db.models import AgentRun, AgentRunFeedback

        row = AgentRun(
            user_id=user_id,
            user_label=(user_label or "")[:64] or None,
            kind=kind,
            question=(question or "")[:4000] or None,
            status=result.status,
            error=(result.error or None),
            submitted_draft_id=result.submitted_draft_id,
            actions_json=json.dumps(result.actions or [], ensure_ascii=False),
            steps_json=json.dumps(tool_trace or [], ensure_ascii=False, default=str)[
                :50_000
            ],
            final_text=((result.text or "")[:4000] or None),
            ctx_chars=ctx_chars,
            elapsed_ms=elapsed_ms,
            prompt_tokens=int(getattr(ctx, "prompt_tokens", 0) or 0),
            output_tokens=int(getattr(ctx, "output_tokens", 0) or 0),
            finish_reason=(
                str(getattr(ctx, "finish_reason", "") or "")[:32] or None
            ),
        )
        session.add(row)
        await session.flush()
        for item in feedback_items or []:
            detail = item.get("detail")
            session.add(
                AgentRunFeedback(
                    agent_run_id=row.id,
                    kind=str(item.get("kind") or "note")[:24],
                    severity=str(item.get("severity") or "low")[:8],
                    tool_name=(str(item.get("tool_name") or "")[:64] or None),
                    title=str(item.get("title") or "")[:200],
                    body=str(item.get("body") or "")[:4000],
                    detail_json=(
                        json.dumps(detail, ensure_ascii=False)[:4000] if detail else None
                    ),
                    dedupe_key=str(item.get("dedupe_key") or "")[:64],
                    source=str(item.get("source") or "friction")[:24],
                )
            )
        if feedback_items:
            await session.flush()
            from app.services.agent.self_feedback import notify_high_feedback

            await notify_high_feedback(bot, session, row, feedback_items)
    except Exception:
        logger.debug("agent_run persist failed", exc_info=True)


async def _persist_paused_turn(
    session,
    *,
    ctx: AgentContext,
    result: AgentTurnResult,
    user_id: int,
    user_label: str,
    question: str | None,
    kind: str,
    chat_id: int | None,
    message_thread_id: int | None,
    reply_to_message_id: int | None,
    group_chat_db_id: int | None,
    default_crew_id: int | None,
    bot: Any | None,
    ctx_chars: int | None,
    elapsed_ms: int | None,
) -> AgentTurnResult:
    """Save the paused transcript and post the question. Never raises."""
    from app.services.agent.live import format_ask_text, insert_paused_run, post_ask_message

    _stamp_named_draft(result, ctx)

    state = dict(result.pause_state or {})
    ask = state.get("ask") or {}
    options = [str(x) for x in (ask.get("options") or [])]
    allow_text = bool(ask.get("allow_text", True))
    ask_text = format_ask_text(
        str(ask.get("question") or ""),
        options=options,
        allow_text=allow_text,
    )
    result.ask_text = ask_text
    try:
        row = await insert_paused_run(
            session,
            user_id=user_id,
            chat_id=chat_id,
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            kind=kind,
            group_chat_db_id=group_chat_db_id,
            default_crew_id=default_crew_id,
            question=str(ask.get("question") or ""),
            options=options,
            allow_text=allow_text,
            source_question=question,
            state=state,
        )
        logged = AgentTurnResult(
            text=ask_text,
            status="waiting_user",
            actions=list(result.actions),
            tool_trace=list(result.tool_trace),
            followups=list(result.followups),
            panel=result.panel,
            op_draft_id=result.op_draft_id,
            submitted_draft_id=result.submitted_draft_id,
        )
        await _persist_agent_run(
            session,
            user_id=user_id,
            user_label=user_label,
            kind=kind,
            question=question,
            result=logged,
            tool_trace=list(ctx.tool_trace),
            ctx_chars=ctx_chars,
            elapsed_ms=elapsed_ms,
            ctx=ctx,
            bot=bot,
        )
        await session.commit()
        msg_id = await post_ask_message(bot, row)
        if msg_id:
            row.ask_message_id = int(msg_id)
            await session.commit()
        elif not allow_text:
            row.allow_text = True
            await session.commit()
        result.paused_run_id = int(row.id)
        result.status = "waiting_user"
        return result
    except Exception:
        logger.exception("paused agent run persist failed")
        result.status = "ok"
        result.text = ask_text or "Уточни, пожалуйста, запрос одним сообщением."
        result.pause_state = None
        return result


async def continue_paused_agent(
    *,
    paused_id: int,
    answer_payload: dict[str, Any],
    bot: Any | None = None,
    on_progress: ProgressCallback | None = None,
) -> AgentTurnResult:
    """Claim a waiting ask_user run and finish the loop with the tool result."""
    import time

    from app.services.agent.drafts import get_open_draft
    from app.services.agent.live import claim_waiting, inject_answer

    started = time.monotonic()
    async with SessionLocal() as session:
        row = await claim_waiting(
            session,
            int(paused_id),
            source=str(answer_payload.get("source") or "text"),
            answer_text=None
            if answer_payload.get("timed_out")
            else (
                None
                if answer_payload.get("answer") is None
                else str(answer_payload.get("answer"))
            ),
        )
        if row is None:
            return AgentTurnResult(status="error", error="ask_closed")
        if answer_payload.get("timed_out"):
            row.answer_source = "timeout"
            row.status = "timed_out"

        try:
            state = json.loads(row.state_json or "{}")
        except Exception:
            state = {}
        if not isinstance(state, dict) or not state.get("wire"):
            row.status = "error"
            row.error = "bad_state"
            await session.commit()
            return AgentTurnResult(status="error", error="bad_state")

        from app.db.models import User

        try:
            from app.services.coach_usage import is_quota_exhausted

            exhausted, reason = await is_quota_exhausted(session)
            if exhausted:
                row.status = "error"
                row.error = f"soft_block:{reason}"
                await session.commit()
                return AgentTurnResult(status="error", error=f"soft_block:{reason}")
        except Exception:
            logger.debug("resume quota check failed", exc_info=True)

        user = await session.get(User, int(row.user_id))
        if user is None:
            row.status = "error"
            row.error = "user_not_found"
            await session.commit()
            return AgentTurnResult(status="error", error="user_not_found")

        state = inject_answer(state, answer_payload)
        allowed_raw = state.get("allowed_tools")
        allowed = set(allowed_raw) if isinstance(allowed_raw, list) else None
        allow_mutate = bool(state.get("allow_mutate", True))
        draft = await get_open_draft(session, user.id) if allow_mutate else None
        kind = (row.kind or state.get("prompt_kind") or "chat")
        ctx = AgentContext(
            session=session,
            user=user,
            draft=draft,
            default_crew_id=row.default_crew_id,
            forbid_new_program=kind == "chat_group" and row.default_crew_id is not None,
            allowed_tools=allowed,
            bot=bot,
            kind=kind,
            chat_id=int(row.chat_id) if row.chat_id is not None else None,
            question=row.source_question,
            group_chat_db_id=row.group_chat_db_id,
            program_draft_id=(
                int(state["program_draft_id"])
                if state.get("program_draft_id")
                else None
            ),
        )
        _attach_live_chat(
            ctx,
            bot=bot,
            chat_id=int(row.chat_id) if row.chat_id is not None else None,
            kind=kind,
            reply_to_message_id=row.reply_to_message_id,
            message_thread_id=row.message_thread_id,
            updates_sent=int(state.get("updates_sent") or 0),
        )
        provider_id = str(state.get("provider_id") or "")
        spec = get_provider_spec(provider_id) if provider_id else None
        if spec is None or not provider_configured(spec):
            row.status = "error"
            row.error = "provider_not_configured"
            await session.commit()
            return AgentTurnResult(status="error", error="provider_not_configured")
        wire = str(state.get("wire") or "")
        if wire == "gemini" and spec.kind != "gemini":
            row.status = "error"
            row.error = "provider_changed"
            await session.commit()
            return AgentTurnResult(status="error", error="provider_changed")
        if wire == "openai" and spec.kind == "gemini":
            row.status = "error"
            row.error = "provider_changed"
            await session.commit()
            return AgentTurnResult(status="error", error="provider_changed")

        start_step = int(state.get("start_step") or 0)
        max_steps = int(state.get("max_steps") or 6)
        if start_step >= max_steps:
            max_steps = start_step + 2
        system = str(state.get("system") or "")
        user_label = str(state.get("user_label") or "")
        try:
            if wire == "text":
                result = await _text_loop(
                    ctx=ctx,
                    provider_id=provider_id,
                    system=system,
                    user_text=str(state.get("current_user") or ""),
                    history=list(state.get("hist") or []),
                    max_steps=max_steps,
                    user_id=int(user.id),
                    user_label=user_label,
                    on_progress=on_progress,
                    allowed_tools=allowed,
                    allow_mutate=allow_mutate,
                    start_step=start_step,
                    kind=kind,
                )
            else:
                result = await _native_loop(
                    ctx=ctx,
                    provider_id=provider_id,
                    system=system,
                    user_text="",
                    history=[],
                    max_steps=max_steps,
                    user_id=int(user.id),
                    user_label=user_label,
                    on_progress=on_progress,
                    allowed_tools=allowed,
                    allow_mutate=allow_mutate,
                    initial_openai=list(state.get("messages") or [])
                    if wire == "openai"
                    else None,
                    initial_gemini=list(state.get("contents") or [])
                    if wire == "gemini"
                    else None,
                    start_step=start_step,
                    kind=kind,
                )
        except Exception:
            logger.exception("resume agent loop failed run=%s", paused_id)
            row.status = "error"
            row.error = "resume_failed"
            await session.commit()
            return AgentTurnResult(status="error", error="resume_failed")

        if result.status == "waiting_user" and result.pause_state:
            _stamp_named_draft(result, ctx)
            return await _persist_paused_turn(
                session,
                ctx=ctx,
                result=result,
                user_id=int(user.id),
                user_label=user_label,
                question=row.source_question,
                kind=kind,
                chat_id=int(row.chat_id) if row.chat_id is not None else None,
                message_thread_id=row.message_thread_id,
                reply_to_message_id=row.reply_to_message_id,
                group_chat_db_id=row.group_chat_db_id,
                default_crew_id=row.default_crew_id,
                bot=bot,
                ctx_chars=None,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )

        from app.services.agent.self_feedback import (
            collect_run_feedback,
            maybe_reflect,
            scrub_user_reply,
        )

        if result.text:
            cleaned = scrub_user_reply(result.text)
            if cleaned != result.text:
                result.text = cleaned or None
        reflected: list[dict[str, Any]] = []
        if result.status == "ok":
            reflected = await maybe_reflect(ctx, provider_id=provider_id)
        _stamp_named_draft(result, ctx)
        await _persist_agent_run(
            session,
            user_id=int(user.id),
            user_label=user_label,
            kind=kind,
            question=row.source_question,
            result=result,
            tool_trace=list(ctx.tool_trace),
            elapsed_ms=int((time.monotonic() - started) * 1000),
            ctx=ctx,
            feedback_items=collect_run_feedback(ctx, extra=reflected),
            bot=bot,
        )
        if result.status != "ok":
            row.status = "error"
            row.error = (result.error or "resume_failed")[:500]
        await session.commit()
        return result


async def _run_loop(
    *,
    ctx: AgentContext,
    provider_id: str,
    system: str,
    user_text: str,
    history: list[dict[str, str]],
    use_native: bool,
    max_steps: int,
    user_id: int,
    user_label: str,
    on_progress: ProgressCallback | None = None,
    prompt_kind: str = "chat",
    allowed_tools: set[str] | frozenset[str] | None = None,
    allow_mutate: bool = True,
) -> AgentTurnResult:
    if use_native:
        try:
            out = await _native_loop(
                ctx=ctx,
                provider_id=provider_id,
                system=system,
                user_text=user_text,
                history=history,
                max_steps=max_steps,
                user_id=user_id,
                user_label=user_label,
                on_progress=on_progress,
                allowed_tools=allowed_tools,
                allow_mutate=allow_mutate,
                kind=prompt_kind,
            )
            if out.status == "ok" or out.error != "tools_fallback":
                return out
        except Exception:
            logger.exception("native agent loop failed; falling back to GF_ACTION")
            mark_tools_unsupported(provider_id)
        system = await _build_system(
            prompt_kind,
            onboarding_done=bool(ctx.user.onboarding_done),
            use_native=False,
            allow_mutate=allow_mutate,
            allowed_tools=allowed_tools,
            user_id=user_id,
            group_chat_id=getattr(ctx, "group_chat_db_id", None),
        )

    return await _text_loop(
        ctx=ctx,
        provider_id=provider_id,
        system=system,
        user_text=user_text,
        history=history,
        max_steps=max_steps,
        user_id=user_id,
        user_label=user_label,
        on_progress=on_progress,
        allowed_tools=allowed_tools,
        allow_mutate=allow_mutate,
        kind=prompt_kind,
    )


async def _log_usage(
    *,
    session,
    status: str,
    provider: str,
    user_id: int,
    user_label: str,
    result: Any,
    request_text: str | None = None,
    response_text: str | None = None,
    kind: str = "chat_agent",
    group_chat_db_id: int | None = None,
    ctx: AgentContext | None = None,
) -> None:
    if ctx is not None:
        ctx.prompt_tokens = int(getattr(ctx, "prompt_tokens", 0) or 0) + int(
            getattr(result, "prompt_tokens", 0) or 0
        )
        ctx.output_tokens = int(getattr(ctx, "output_tokens", 0) or 0) + int(
            getattr(result, "output_tokens", 0) or 0
        )
        finish = getattr(result, "finish_reason", None)
        if finish:
            ctx.finish_reason = str(finish)[:32]
    try:
        quota_cost = 0
        if provider == "tokenn" and status == "ok":
            try:
                from app.services.coach_usage import measure_tokenn_quota_cost

                quota_cost, _ = await measure_tokenn_quota_cost(session)
            except Exception:
                logger.debug("Tokenn quota cost measure failed", exc_info=True)
        from app.services.ai_quota import GROUP_QUOTA_KINDS, resolve_crew_id_for_group

        log_kind = kind if kind in {"chat", "chat_group", "chat_admin"} else "chat_agent"
        if log_kind == "chat":
            log_kind = "chat_agent"
        crew_log = None
        if log_kind in GROUP_QUOTA_KINDS or log_kind == "chat_group":
            crew_log = await resolve_crew_id_for_group(session, group_chat_db_id)
            log_kind = "chat_group"
        await record_usage(
            session,
            status=status,
            kind=log_kind,
            provider=provider,
            user_id=user_id,
            crew_id=crew_log,
            user_label=user_label,
            duration_sec=getattr(result, "duration_sec", None),
            prompt_tokens=getattr(result, "prompt_tokens", 0) or 0,
            output_tokens=getattr(result, "output_tokens", 0) or 0,
            quota_cost=quota_cost,
            request_text=request_text,
            response_text=response_text,
            error=getattr(result, "error", None),
            quota_id=getattr(result, "quota_id", None),
            quota_value=getattr(result, "quota_value", None),
            finish_reason=getattr(result, "finish_reason", None),
        )
    except Exception:
        logger.debug("agent usage log failed", exc_info=True)


def _attach_live_chat(
    ctx: AgentContext,
    *,
    bot: Any | None,
    chat_id: int | None,
    kind: str,
    reply_to_message_id: int | None,
    message_thread_id: int | None,
    updates_sent: int = 0,
) -> None:
    from app.services.agent.live import LiveUpdateGate, make_live_poster

    gate = LiveUpdateGate.from_settings(sent=updates_sent)
    ctx.live_gate = gate
    ctx.live_post = make_live_poster(
        bot,
        gate,
        chat_id=chat_id,
        kind=kind,
        reply_to_message_id=reply_to_message_id,
        message_thread_id=message_thread_id,
    )


async def _surface_step_ack(ctx: AgentContext, text: str | None, names: list[str]) -> None:
    from app.services.agent.live import ack_text_from_step

    ack = ack_text_from_step(text, names)
    poster = ctx.live_post
    if not ack or poster is None:
        return
    try:
        await poster(ack)
    except Exception:
        logger.debug("step ack failed", exc_info=True)


def _named_draft_allowed(allowed: set[str], policy_enabled: set[str]) -> set[str]:
    """In a named-draft session the only write tool is edit_program_draft.

    Live-program tools (open_draft, edit_draft, submit_draft, save_program_draft)
    stay out so a chat edit cannot replace the crew program by accident.
    ask_user / send_update stay, they are in ALWAYS_ON_TOOLS.
    """
    from app.services.agent.tools import ALWAYS_ON_TOOLS, READ_ONLY_TOOLS

    keep = set(READ_ONLY_TOOLS) | set(ALWAYS_ON_TOOLS) | {"edit_program_draft"}
    out = set(allowed) & keep
    if "edit_program_draft" in policy_enabled or "edit_program_draft" in allowed:
        out.add("edit_program_draft")
    out |= set(allowed) & set(ALWAYS_ON_TOOLS)
    return out


def _stamp_named_draft(result: AgentTurnResult, ctx: AgentContext) -> None:
    draft_id = getattr(ctx, "program_draft_id", None)
    if draft_id:
        result.program_draft_id = int(draft_id)
    note = getattr(ctx, "draft_edit_note", None)
    if note:
        result.draft_edit_note = str(note)
        text = (result.text or "").strip()
        if str(note).strip() and str(note).strip() not in text:
            result.text = f"{text}\n\n{str(note).strip()}".strip() if text else str(note).strip()


def _pause_base(
    ctx: AgentContext,
    *,
    wire: str,
    step: int,
    system: str,
    provider_id: str,
    max_steps: int,
    user_label: str,
    allowed_tools: set[str] | frozenset[str] | None,
    allow_mutate: bool,
    ask_out: dict[str, Any],
    pending_id: str,
) -> dict[str, Any]:
    gate = getattr(ctx, "live_gate", None)
    sent = int(getattr(gate, "sent", 0) or 0)
    allowed = sorted(allowed_tools) if allowed_tools is not None else None
    return {
        "wire": wire,
        "system": system,
        "provider_id": provider_id,
        "max_steps": max_steps,
        "start_step": step + 1,
        "user_label": user_label,
        "prompt_kind": getattr(ctx, "kind", None) or "chat",
        "allow_mutate": bool(allow_mutate),
        "allowed_tools": allowed,
        "program_draft_id": getattr(ctx, "program_draft_id", None),
        "updates_sent": sent,
        "pending_tool_call_id": pending_id,
        "pending_tool_name": "ask_user",
        "ask": {
            "question": ask_out.get("question") or "",
            "options": list(ask_out.get("options") or []),
            "allow_text": bool(ask_out.get("allow_text", True)),
        },
    }


def _waiting_result(ctx: AgentContext, state: dict[str, Any]) -> AgentTurnResult:
    ask = state.get("ask") or {}
    from app.services.agent.live import format_ask_text

    return AgentTurnResult(
        text=None,
        submitted_draft_id=ctx.submitted_draft_id,
        actions=list(ctx.actions_log),
        tool_trace=list(ctx.tool_trace),
        followups=list(ctx.followups),
        panel=ctx.panel,
        op_draft_id=ctx.op_draft_id,
        status="waiting_user",
        pause_state=state,
        ask_text=format_ask_text(
            str(ask.get("question") or ""),
            options=list(ask.get("options") or []),
            allow_text=bool(ask.get("allow_text", True)),
        ),
        onboarding_just_finished=bool(ctx.user.onboarding_done)
        and "onboarding_done" in " ".join(ctx.actions_log),
    )


_SKIPPED_AFTER_ASK = {
    "ok": False,
    "error": "Пропущено: жду ответ на ask_user, другие tools в этом шаге не выполняю.",
}


def _gemini_contents_to_history(contents: list[dict[str, Any]]) -> list[dict[str, str]]:
    hist: list[dict[str, str]] = []
    for turn in contents or []:
        role = turn.get("role") or "user"
        out_role = "assistant" if role in {"model", "assistant"} else "user"
        bits: list[str] = []
        for part in turn.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if part.get("text"):
                bits.append(str(part["text"]))
            fc = part.get("functionCall") or part.get("function_call")
            if isinstance(fc, dict) and fc.get("name"):
                bits.append(f"[tool] {fc.get('name')}")
            fr = part.get("functionResponse") or part.get("function_response")
            if isinstance(fr, dict):
                payload = fr.get("response")
                rendered = json.dumps(payload, ensure_ascii=False, default=str)[:2000]
                bits.append(f"[tool_result] {fr.get('name') or 'tool'}: {rendered}")
        content = "\n".join(bit for bit in bits if bit).strip()
        if content:
            hist.append({"role": out_role, "content": content})
    return hist


def _openai_messages_to_history(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    hist: list[dict[str, str]] = []
    for msg in messages or []:
        role = msg.get("role") or "user"
        if role == "system":
            continue
        if role == "tool":
            content = str(msg.get("content") or "")[:2000].strip()
            if content:
                hist.append({"role": "user", "content": f"[tool_result] {content}"})
            continue
        content = msg.get("content")
        text = content if isinstance(content, str) else ""
        if not text.strip() and role == "assistant":
            names: list[str] = []
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict):
                    fn = tc.get("function") or {}
                    name = fn.get("name") if isinstance(fn, dict) else None
                    if name:
                        names.append(str(name))
            if names:
                text = "tools: " + ", ".join(names)
        if text.strip():
            out_role = "assistant" if role == "assistant" else "user"
            hist.append({"role": out_role, "content": text})
    return hist


async def _fetch_continuation(
    *,
    ctx: AgentContext,
    provider_id: str,
    system: str,
    history: list[dict[str, str]],
    text_so_far: str,
    max_tokens: int,
    thinking: str | None,
    user_id: int,
    user_label: str,
    on_progress: ProgressCallback | None,
    kind: str,
) -> Any:
    from app import ui_copy as ui

    await _emit_progress(
        on_progress,
        f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · дописываю ответ…",
    )
    hist = list(history)
    if (text_so_far or "").strip():
        hist.append({"role": "assistant", "content": text_so_far})
    used_pid, result = await generate_with_provider(
        provider_id=provider_id,
        system=system,
        user_text=CONTINUE_USER_PROMPT,
        history=hist,
        max_tokens=max_tokens,
        thinking=thinking,
    )
    await _log_usage(
        session=ctx.session,
        status=result.status,
        provider=used_pid,
        user_id=user_id,
        user_label=user_label,
        result=result,
        request_text=CONTINUE_USER_PROMPT,
        response_text=(result.text or "")[:2000]
        if result.status == "ok"
        else (result.error or "")[:500],
        kind=getattr(ctx, "kind", None) or kind,
        group_chat_db_id=getattr(ctx, "group_chat_db_id", None),
        ctx=ctx,
    )
    return result


async def _native_loop(
    *,
    ctx: AgentContext,
    provider_id: str,
    system: str,
    user_text: str,
    history: list[dict[str, str]],
    max_steps: int,
    user_id: int,
    user_label: str,
    on_progress: ProgressCallback | None = None,
    allowed_tools: set[str] | frozenset[str] | None = None,
    allow_mutate: bool = True,
    initial_openai: list[dict[str, Any]] | None = None,
    initial_gemini: list[dict[str, Any]] | None = None,
    start_step: int = 0,
    kind: str = "chat",
) -> AgentTurnResult:
    spec = get_provider_spec(provider_id)
    if spec is None:
        return AgentTurnResult(status="error", error="no_provider")

    tokens = agent_max_tokens(getattr(ctx, "kind", None))
    thinking = chat_coach_thinking(getattr(ctx, "kind", None))
    from app import ui_copy as ui

    if initial_openai is not None or initial_gemini is not None:
        openai_msgs = list(initial_openai or [])
        contents = list(initial_gemini or [])
        if spec.kind == "gemini":
            decls = gemini_function_declarations(allowed_tools)
            tools_schema = []
        else:
            tools_schema = openai_tools_schema(allowed_tools)
            decls = []
    elif spec.kind == "gemini":
        contents = _history_to_gemini(history)
        contents.append({"role": "user", "parts": [{"text": user_text}]})
        decls = gemini_function_declarations(allowed_tools)
        openai_msgs = []
        tools_schema = []
    else:
        openai_msgs = [{"role": "system", "content": system}]
        openai_msgs.extend(_history_to_openai(history))
        openai_msgs.append({"role": "user", "content": user_text})
        tools_schema = openai_tools_schema(allowed_tools)
        contents = []
        decls = []

    final_text: str | None = None
    for step in range(max(0, start_step), max_steps):
        await _emit_progress(
            on_progress,
            f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · шаг {step + 1}\n· думаю…",
        )
        used_pid, result = await generate_with_provider_tools(
            provider_id=provider_id,
            system=system,
            messages=openai_msgs,
            tools=tools_schema,
            gemini_contents=contents if spec.kind == "gemini" else None,
            gemini_declarations=decls if spec.kind == "gemini" else None,
            max_tokens=tokens,
            thinking=thinking,
        )
        if should_retry_empty_or_length(
            status=result.status,
            error=result.error,
            finish_reason=result.finish_reason,
            text=result.text,
            tool_calls=result.tool_calls,
            output_tokens=result.output_tokens,
            max_tokens=tokens,
        ):
            logger.warning(
                "retrying LLM after empty/length-cut finish_reason=%s "
                "kind=%s output_tokens=%s max_tokens=%s error=%s",
                result.finish_reason,
                getattr(ctx, "kind", None),
                result.output_tokens,
                tokens,
                result.error,
            )
            used_pid, result = await generate_with_provider_tools(
                provider_id=provider_id,
                system=system,
                messages=openai_msgs,
                tools=tools_schema,
                gemini_contents=contents if spec.kind == "gemini" else None,
                gemini_declarations=decls if spec.kind == "gemini" else None,
                max_tokens=tokens,
                thinking=thinking,
            )
        await _log_usage(
            session=ctx.session,
            status=result.status,
            provider=used_pid,
            user_id=user_id,
            user_label=user_label,
            result=result,
            request_text=user_text if step == 0 else f"[agent step {step}]",
            response_text=(result.text or "")[:2000]
            if result.status == "ok"
            else (result.error or "")[:500],
            kind=getattr(ctx, "kind", None) or "chat_agent",
            group_chat_db_id=getattr(ctx, "group_chat_db_id", None),
            ctx=ctx,
        )
        if result.status != "ok":
            err = (result.error or "").lower()
            if "tools_unsupported" in err or "tool" in err or "function" in err:
                mark_tools_unsupported(provider_id)
                return AgentTurnResult(status="error", error="tools_fallback")
            return AgentTurnResult(status="error", error=result.error)

        calls = result.tool_calls or []
        if is_length_finish(result.finish_reason):
            log_length_cut(
                logger,
                finish_reason=result.finish_reason,
                output_tokens=result.output_tokens,
                max_tokens=tokens,
                text=result.text,
            )
        if not calls:
            partial = result.text or ""
            if should_continue_length_cut(
                finish_reason=result.finish_reason,
                text=partial,
                tool_calls=calls,
            ):
                base_hist = (
                    _gemini_contents_to_history(contents)
                    if spec.kind == "gemini"
                    else _openai_messages_to_history(openai_msgs)
                )

                async def fetch_next(text_so_far: str) -> Any:
                    return await _fetch_continuation(
                        ctx=ctx,
                        provider_id=provider_id,
                        system=system,
                        history=base_hist,
                        text_so_far=text_so_far,
                        max_tokens=tokens,
                        thinking=thinking,
                        user_id=user_id,
                        user_label=user_label,
                        on_progress=on_progress,
                        kind=kind,
                    )

                final_text = (
                    await continue_length_cut(
                        partial,
                        fetch_next,
                        max_tokens=tokens,
                        log=logger,
                    )
                ).strip() or None
                break
            final_text = partial.strip() or None
            break

        label_line = _visible_tool_progress([tc.name for tc in calls])
        if label_line:
            await _emit_progress(
                on_progress,
                f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · шаг {step + 1}\n· {label_line}",
            )

        if step == 0:
            await _surface_step_ack(ctx, result.text, [tc.name for tc in calls])

        # Execute tools. ask_user pauses before its result is appended.
        outs: list[dict[str, Any]] = []
        paused_idx: int | None = None
        for i, tc in enumerate(calls):
            if paused_idx is not None:
                outs.append(dict(_SKIPPED_AFTER_ASK))
                continue
            out = await execute_tool(ctx, tc.name, tc.args)
            if isinstance(out, dict) and out.get("pause") and paused_idx is None:
                paused_idx = i
                outs.append(out)
                continue
            outs.append(out if isinstance(out, dict) else {"ok": False, "error": "bad tool result"})

        if spec.kind == "gemini":
            model_parts: list[dict[str, Any]] = []
            if result.text:
                model_parts.append({"text": result.text})
            for tc in calls:
                model_parts.append(
                    {"functionCall": {"name": tc.name, "args": tc.args or {}}}
                )
            contents.append({"role": "model", "parts": model_parts})
            resp_parts: list[dict[str, Any]] = []
            for i, tc in enumerate(calls):
                if i == paused_idx:
                    continue
                resp_parts.append(
                    {
                        "functionResponse": {
                            "name": tc.name,
                            "response": outs[i],
                        }
                    }
                )
            if paused_idx is None:
                contents.append({"role": "user", "parts": resp_parts})
            else:
                ask_out = outs[paused_idx]
                state = _pause_base(
                    ctx,
                    wire="gemini",
                    step=step,
                    system=system,
                    provider_id=provider_id,
                    max_steps=max_steps,
                    user_label=user_label,
                    allowed_tools=allowed_tools,
                    allow_mutate=allow_mutate,
                    ask_out=ask_out,
                    pending_id=calls[paused_idx].id or "ask_user",
                )
                state["contents"] = contents
                state["pending_responses"] = resp_parts
                state["messages"] = []
                return _waiting_result(ctx, state)
        else:
            openai_msgs.append(
                {
                    "role": "assistant",
                    "content": result.text or None,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.args or {}, ensure_ascii=False),
                            },
                        }
                        for tc in calls
                    ],
                }
            )
            for i, tc in enumerate(calls):
                if i == paused_idx:
                    continue
                openai_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(outs[i], ensure_ascii=False, default=str),
                    }
                )
            if paused_idx is not None:
                ask_out = outs[paused_idx]
                state = _pause_base(
                    ctx,
                    wire="openai",
                    step=step,
                    system=system,
                    provider_id=provider_id,
                    max_steps=max_steps,
                    user_label=user_label,
                    allowed_tools=allowed_tools,
                    allow_mutate=allow_mutate,
                    ask_out=ask_out,
                    pending_id=calls[paused_idx].id or "ask_user",
                )
                state["messages"] = openai_msgs
                state["contents"] = []
                state["pending_responses"] = []
                return _waiting_result(ctx, state)
    else:
        if await _autosubmit_open_draft(ctx):
            final_text = (
                (final_text or "").strip()
                or "Готово — ниже черновик, можно применить."
            )
        else:
            final_text = _finalize_after_max_steps(ctx, final_text)

    return AgentTurnResult(
        text=final_text,
        submitted_draft_id=ctx.submitted_draft_id,
        actions=list(ctx.actions_log),
        tool_trace=list(ctx.tool_trace),
        followups=list(ctx.followups),
        panel=ctx.panel,
        op_draft_id=ctx.op_draft_id,
        status="ok",
        onboarding_just_finished=bool(ctx.user.onboarding_done)
        and "onboarding_done" in " ".join(ctx.actions_log),
    )


async def _autosubmit_open_draft(ctx: AgentContext) -> bool:
    """If we ran out of steps with an open dirty draft — submit so the card appears."""
    if ctx.submitted_draft_id or ctx.draft is None:
        return False
    if getattr(ctx.draft, "status", None) not in {"open", "submitted"}:
        return False
    from app.services.agent.drafts import base_dict, draft_dict
    from app.services.program_proposal import compute_diff, diff_is_empty

    data = draft_dict(ctx.draft)
    base = base_dict(ctx.draft)
    if ctx.draft.crew_id is not None and diff_is_empty(compute_diff(base, data)):
        return False
    if not (data.get("templates") or []):
        return False
    from datetime import datetime, timezone

    ctx.draft.status = "submitted"
    ctx.draft.updated_at = datetime.now(timezone.utc)
    ctx.submitted_draft_id = ctx.draft.id
    ctx.log("submit_draft(auto)")
    return True


def _finalize_after_max_steps(ctx: AgentContext, final_text: str | None) -> str:
    """Don't scare the user if tools already did useful work."""
    if ctx.submitted_draft_id:
        return (final_text or "").strip() or "Готово — ниже черновик, можно применить."
    if ctx.actions_log:
        return (
            (final_text or "").strip()
            or "Сделал часть правок. Если нужно ещё — напиши коротко."
        )
    return "Слишком много шагов — опиши запрос короче, одним предложением."


async def _text_loop(
    *,
    ctx: AgentContext,
    provider_id: str,
    system: str,
    user_text: str,
    history: list[dict[str, str]],
    max_steps: int,
    user_id: int,
    user_label: str,
    on_progress: ProgressCallback | None = None,
    allowed_tools: set[str] | frozenset[str] | None = None,
    allow_mutate: bool = True,
    start_step: int = 0,
    kind: str = "chat",
) -> AgentTurnResult:
    hist = list(history or [])
    current_user = user_text
    final_text: str | None = None
    from app import ui_copy as ui

    for step in range(max(0, start_step), max_steps):
        await _emit_progress(
            on_progress,
            f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · шаг {step + 1}\n· думаю…",
        )
        tokens = agent_max_tokens(getattr(ctx, "kind", None))
        thinking = chat_coach_thinking(getattr(ctx, "kind", None))
        used_pid, result = await generate_with_provider(
            provider_id=provider_id,
            system=system,
            user_text=current_user,
            history=hist,
            max_tokens=tokens,
            thinking=thinking,
        )
        if should_retry_empty_or_length(
            status=result.status,
            error=result.error,
            finish_reason=result.finish_reason,
            text=result.text,
            tool_calls=getattr(result, "tool_calls", None),
            output_tokens=result.output_tokens,
            max_tokens=tokens,
        ):
            logger.warning(
                "retrying text LLM after empty/length-cut finish_reason=%s "
                "kind=%s output_tokens=%s max_tokens=%s error=%s",
                result.finish_reason,
                getattr(ctx, "kind", None),
                result.output_tokens,
                tokens,
                result.error,
            )
            used_pid, result = await generate_with_provider(
                provider_id=provider_id,
                system=system,
                user_text=current_user,
                history=hist,
                max_tokens=tokens,
                thinking=thinking,
            )
        await _log_usage(
            session=ctx.session,
            status=result.status,
            provider=used_pid,
            user_id=user_id,
            user_label=user_label,
            result=result,
            request_text=current_user if step == 0 else f"[gf_action step {step}]",
            response_text=(result.text or "")[:2000]
            if result.status == "ok"
            else (result.error or "")[:500],
            kind=getattr(ctx, "kind", None) or "chat_agent",
            group_chat_db_id=getattr(ctx, "group_chat_db_id", None),
            ctx=ctx,
        )
        if result.status != "ok":
            return AgentTurnResult(status="error", error=result.error)

        raw = result.text or ""
        if is_length_finish(result.finish_reason):
            log_length_cut(
                logger,
                finish_reason=result.finish_reason,
                output_tokens=result.output_tokens,
                max_tokens=tokens,
                text=raw,
            )
        if should_continue_length_cut(
            finish_reason=result.finish_reason,
            text=raw,
            tool_calls=(),
        ):
            base_hist = list(hist)
            if (current_user or "").strip():
                base_hist.append({"role": "user", "content": current_user})

            async def fetch_next(text_so_far: str) -> Any:
                return await _fetch_continuation(
                    ctx=ctx,
                    provider_id=provider_id,
                    system=system,
                    history=base_hist,
                    text_so_far=text_so_far,
                    max_tokens=tokens,
                    thinking=thinking,
                    user_id=user_id,
                    user_label=user_label,
                    on_progress=on_progress,
                    kind=kind,
                )

            raw = await continue_length_cut(
                raw,
                fetch_next,
                max_tokens=tokens,
                log=logger,
            )

        clean, actions = parse_gf_actions(raw.strip())
        if not actions:
            final_text = clean or None
            break

        label_line = _visible_tool_progress(
            [str(a.get("name") or "") for a in actions]
        )
        if label_line:
            await _emit_progress(
                on_progress,
                f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · шаг {step + 1}\n· {label_line}",
            )

        if step == 0:
            await _surface_step_ack(
                ctx, clean, [str(a.get("name") or "") for a in actions]
            )

        results: list[dict[str, Any]] = []
        paused_ask: dict[str, Any] | None = None
        for act in actions:
            name = str(act.get("name") or "")
            if paused_ask is not None:
                results.append({"name": name, "result": dict(_SKIPPED_AFTER_ASK)})
                continue
            out = await execute_tool(ctx, name, act.get("args") or {})
            if isinstance(out, dict) and out.get("pause"):
                paused_ask = out
                continue
            results.append({"name": name, "result": out})

        # Feed results back; keep prior clean text as assistant if any
        if clean:
            hist = list(hist) + [
                {"role": "user", "content": current_user if step == 0 else current_user},
                {"role": "assistant", "content": clean},
            ]
            # Avoid duplicating first user in history — simplify:
            if step == 0:
                hist = list(history or []) + [
                    {"role": "user", "content": user_text},
                    {"role": "assistant", "content": clean},
                ]
        else:
            if step == 0:
                hist = list(history or []) + [{"role": "user", "content": user_text}]

        if paused_ask is not None:
            state = _pause_base(
                ctx,
                wire="text",
                step=step,
                system=system,
                provider_id=provider_id,
                max_steps=max_steps,
                user_label=user_label,
                allowed_tools=allowed_tools,
                allow_mutate=allow_mutate,
                ask_out=paused_ask,
                pending_id="gf_ask",
            )
            state["hist"] = hist
            state["pending_results"] = results
            state["messages"] = []
            state["contents"] = []
            return _waiting_result(ctx, state)

        current_user = (
            "[tool_result]\n"
            + json.dumps(results, ensure_ascii=False, default=str)[:8000]
            + "\nПродолжи: ответь пользователю или вызови ещё GF_ACTION."
        )
        # Don't re-append full athlete JSON
        if clean:
            final_text = clean
    else:
        if await _autosubmit_open_draft(ctx):
            final_text = (
                (final_text or "").strip()
                or "Готово — ниже черновик, можно применить."
            )
        else:
            final_text = _finalize_after_max_steps(ctx, final_text)

    return AgentTurnResult(
        text=final_text,
        submitted_draft_id=ctx.submitted_draft_id,
        actions=list(ctx.actions_log),
        tool_trace=list(ctx.tool_trace),
        followups=list(ctx.followups),
        panel=ctx.panel,
        op_draft_id=ctx.op_draft_id,
        status="ok",
        onboarding_just_finished="onboarding_done" in " ".join(ctx.actions_log),
    )
