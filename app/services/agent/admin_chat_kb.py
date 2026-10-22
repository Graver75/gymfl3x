"""Inline keyboards and preset asks for admin AI chat."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app import ui_copy as ui
from app.ui_buttons import bad, btn, cta, ok

# slug → (button label, question sent to agent)
ADMIN_CHAT_PRESETS: dict[str, tuple[str, str]] = {
    "overview": (
        "📊 Сводка",
        "Дай актуальную сводку: юзеры, открытые голосования, кто не залогировал, "
        "ошибки бота / NN / агента. Вызови admin_overview.",
    ),
    "votes": (
        "🗳 Голосования",
        "Покажи открытые предложения программ (voting/draft): кто не проголосовал, "
        "diff кратко. Вызови admin_list_proposals и при необходимости admin_get_proposal.",
    ),
    "missing": (
        "👀 Не залогировали",
        "Кто сегодня ещё не залогировал тренировку? Вызови admin_missing_today.",
    ),
    "crews": (
        "🏠 Тусовки",
        "Список тусовок с числом участников. Вызови admin_list_crews.",
    ),
    "nn": (
        "📈 Нагрузка NN",
        "Статус NN и нагрузка за 7 дней + последние ошибки. "
        "Вызови admin_nn_status и admin_usage_summary.",
    ),
    "agents": (
        "🛠 Ошибки агента",
        "Последние неудачные ходы агента. Вызови admin_list_agent_runs(failures_only=true).",
    ),
    "errors": (
        "💥 Ошибки бота",
        "Покажи последние вылеты хендлеров бота (не NN): список + коротко где/почему. "
        "Вызови admin_list_errors; при необходимости admin_get_error по id; "
        "удалить — admin_delete_error / admin_clear_errors.",
    ),
    "bugs": (
        "🐛 Баг-репорты",
        "Открытые баг-репорты юзеров (report_bug): список + кто/где. "
        "Вызови admin_list_bug_reports; детали — admin_get_bug_report.",
    ),
    "sessions": (
        "🏋️ Активные",
        "Есть ли активные тренировки прямо сейчас? Вызови admin_active_sessions.",
    ),
    "actions": (
        "🧾 Лог действий",
        "Последние действия пользователей в боте. Вызови admin_action_logs.",
    ),
    "usage": (
        "📋 Запросы ИИ",
        "Последние запросы к ИИ (кто, kind, статус). Вызови admin_list_usage.",
    ),
    "bcast": (
        "📣 Рассылки",
        "Список статей-рассылок, divert и задачи сегодня. Вызови admin_list_broadcasts.",
    ),
    "chats": (
        "✉️ Написать",
        "Покажи группы и юзеров для сообщения. Вызови admin_list_chats; "
        "чтобы отправить — admin_send_message (черновик).",
    ),
}

ADMIN_FOLLOWUP_PRESETS: list[dict[str, str]] = [
    {"t": "Пинг голосующих", "q": "пингни тех, кто ещё не проголосовал по открытым voting"},
    {"t": "Сводка ещё раз", "q": "обнови сводку admin_overview"},
    {"t": "Кто не залогировал", "q": "кто сегодня не залогировал?"},
    {"t": "Открытые голосования", "q": "покажи открытые голосования"},
]

# Max dynamic follow-up rows above sticky panel (×3 buttons ≈ 9)
FOLLOWUP_ROWS = 3
FOLLOWUP_PER_ROW = 3
FOLLOWUP_MAX = FOLLOWUP_ROWS * FOLLOWUP_PER_ROW


ADMIN_GF_BTNS_PROMPT = """
## Кнопки быстрого ответа (GF_BTNS) — админ-чат
Бот уже строит дерево кнопок из followups tools (с реальными id).
Добавляй GF_BTNS только для шагов, которых нет в followups (до 3 рядов).
GF_BTNS: [{"t":"Текст","q":"сообщение с id аргументов"}]
Правила:
- t ≤ 40, q ≤ 180; в q всегда указывай id (user_id / session_id / proposal_id / crew_id).
- Для tools с несколькими аргументами — пошаговый сбор: сначала один id,
  потом следующий выбор (куда перенести, accept=true/false).
- Не дублируй кнопки, которые tools уже отдали в followups.
- Если нечего добавить — НЕ пиши GF_BTNS.
""".strip()


def admin_chat_home_kb(*, photo_max_side: int | None = None) -> InlineKeyboardMarkup:
    """Sticky panel when entering admin chat."""
    rows: list[list[InlineKeyboardButton]] = []
    order = [
        "overview",
        "votes",
        "missing",
        "crews",
        "nn",
        "agents",
        "errors",
        "bugs",
        "bcast",
        "chats",
        "sessions",
        "actions",
        "usage",
    ]
    pair: list[InlineKeyboardButton] = []
    for slug in order:
        label, _q = ADMIN_CHAT_PRESETS[slug]
        pair.append(btn(label, f"adm:achat:q:{slug}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    photo_label = "📷 Фото"
    try:
        from app.services.machine_card import (
            DEFAULT_AI_PHOTO_MAX_SIDE,
            ai_photo_label,
        )

        side = (
            int(photo_max_side)
            if photo_max_side is not None
            else DEFAULT_AI_PHOTO_MAX_SIDE
        )
        photo_label = f"📷 {ai_photo_label(side)}"
    except Exception:
        if photo_max_side is not None:
            photo_label = f"📷 Фото · {int(photo_max_side)}"
    rows.append(
        [
            cta("🔎 Найти юзера", "adm:achat:find"),
            btn(photo_label, "adm:achat:photo"),
        ]
    )
    rows.append(
        [
            bad("🗑 Очистить историю", "adm:achat:clear"),
            btn(ui.BTN_BACK, "adm:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_chat_photo_kb(*, current: int) -> InlineKeyboardMarkup:
    """Picker for Telegram photo size sent to vision AI."""
    try:
        from app.services.machine_card import AI_PHOTO_LABELS, AI_PHOTO_PRESETS

        presets = AI_PHOTO_PRESETS
        labels = AI_PHOTO_LABELS
    except Exception:
        presets = (512, 800, 1280)
        labels = {512: "Эконом", 800: "Баланс", 1280: "Макс"}

    row: list[InlineKeyboardButton] = []
    for n in presets:
        mark = "✓ " if n == current else ""
        label = labels.get(n, str(n))
        row.append(btn(f"{mark}{label} · {n}", f"adm:achat:photo:{n}"))
    return InlineKeyboardMarkup(
        inline_keyboard=[
            row,
            [btn("« К чату", "adm:achat:panel")],
        ]
    )


def _sticky_rows(panel: str | None) -> list[list[InlineKeyboardButton]]:
    """Context-aware sticky strip under follow-ups."""
    p = (panel or "").strip().lower()
    if p in {"sessions", "session"}:
        return [
            [
                btn("🏋️ Активные", "adm:achat:q:sessions"),
                btn("👀 Прогулы", "adm:achat:q:missing"),
                cta("🔎 Юзер", "adm:achat:find"),
            ],
            [
                btn("📊 Сводка", "adm:achat:q:overview"),
                btn("🏠 Тусовки", "adm:achat:q:crews"),
                bad("🗑 История", "adm:achat:clear"),
            ],
        ]
    if p in {"votes", "vote", "proposal"}:
        return [
            [
                btn("🗳 Голоса", "adm:achat:q:votes"),
                btn("📊 Сводка", "adm:achat:q:overview"),
                btn("🏠 Тусовки", "adm:achat:q:crews"),
            ],
            [
                btn("👀 Прогулы", "adm:achat:q:missing"),
                cta("🔎 Юзер", "adm:achat:find"),
                bad("🗑 История", "adm:achat:clear"),
            ],
        ]
    if p in {"crews", "crew"}:
        return [
            [
                btn("🏠 Тусовки", "adm:achat:q:crews"),
                btn("🗳 Голоса", "adm:achat:q:votes"),
                cta("🔎 Юзер", "adm:achat:find"),
            ],
            [
                btn("📊 Сводка", "adm:achat:q:overview"),
                btn("🏋️ Активные", "adm:achat:q:sessions"),
                bad("🗑 История", "adm:achat:clear"),
            ],
        ]
    if p in {"user", "users", "missing"}:
        return [
            [
                cta("🔎 Юзер", "adm:achat:find"),
                btn("👀 Прогулы", "adm:achat:q:missing"),
                btn("🏋️ Активные", "adm:achat:q:sessions"),
            ],
            [
                btn("🏠 Тусовки", "adm:achat:q:crews"),
                btn("📊 Сводка", "adm:achat:q:overview"),
                bad("🗑 История", "adm:achat:clear"),
            ],
        ]
    if p in {"nn", "agents", "usage", "errors", "bugs"}:
        return [
            [
                btn("📈 NN", "adm:achat:q:nn"),
                btn("🛠 Агент", "adm:achat:q:agents"),
                btn("💥 Ошибки", "adm:achat:q:errors"),
            ],
            [
                btn("🐛 Баги", "adm:achat:q:bugs"),
                btn("📋 Запросы", "adm:achat:q:usage"),
                btn("📊 Сводка", "adm:achat:q:overview"),
            ],
            [
                cta("🔎 Юзер", "adm:achat:find"),
                bad("🗑 История", "adm:achat:clear"),
            ],
        ]
    if p in {"bcast", "broadcast", "article"}:
        return [
            [
                btn("📣 Рассылки", "adm:achat:q:bcast"),
                btn("✉️ Написать", "adm:achat:q:chats"),
                btn("📊 Сводка", "adm:achat:q:overview"),
            ],
            [
                cta("🔎 Юзер", "adm:achat:find"),
                bad("🗑 История", "adm:achat:clear"),
            ],
        ]
    if p in {"chats", "chat", "outbound"}:
        return [
            [
                btn("✉️ Написать", "adm:achat:q:chats"),
                btn("📣 Рассылки", "adm:achat:q:bcast"),
                cta("🔎 Юзер", "adm:achat:find"),
            ],
            [
                btn("📊 Сводка", "adm:achat:q:overview"),
                bad("🗑 История", "adm:achat:clear"),
            ],
        ]
    # default
    return [
        [
            btn("📊 Сводка", "adm:achat:q:overview"),
            btn("🗳 Голоса", "adm:achat:q:votes"),
            btn("👀 Прогулы", "adm:achat:q:missing"),
        ],
        [
            btn("📈 NN", "adm:achat:q:nn"),
            btn("🛠 Агент", "adm:achat:q:agents"),
            cta("🔎 Юзер", "adm:achat:find"),
        ],
        [
            btn("🏠 Тусовки", "adm:achat:q:crews"),
            btn("📋 Запросы", "adm:achat:q:usage"),
            bad("🗑 История", "adm:achat:clear"),
        ],
    ]


def admin_chat_reply_kb(
    quick_rows: list[list[InlineKeyboardButton]] | None = None,
    *,
    panel: str | None = None,
    op_draft_id: int | None = None,
    op_summary: str | None = None,
) -> InlineKeyboardMarkup:
    """Up to 3 follow-up rows + draft confirm + contextual sticky strip."""
    rows: list[list[InlineKeyboardButton]] = []
    if quick_rows:
        rows.extend(quick_rows[:FOLLOWUP_ROWS])
    if op_draft_id is not None:
        rows.append(
            [
                ok("✅ Применить", f"adm:op:ok:{int(op_draft_id)}"),
                bad("Отклонить", f"adm:op:no:{int(op_draft_id)}"),
            ]
        )
    rows.extend(_sticky_rows(panel))
    rows.append([btn(ui.BTN_BACK, "adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_chat_find_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[btn("Отмена", "adm:achat:panel")]]
    )


def preset_question(slug: str) -> str | None:
    item = ADMIN_CHAT_PRESETS.get(slug)
    return item[1] if item else None


def merge_admin_followups(
    *,
    tool_followups: list[dict[str, str]] | None,
    model_btns: list[dict[str, str]] | None,
    heuristic: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    """Tool followups first, then model GF_BTNS, then heuristic — unique by q."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for src in (tool_followups or [], model_btns or [], heuristic or []):
        for b in src:
            if not isinstance(b, dict):
                continue
            q = str(b.get("q") or "").strip()
            t = str(b.get("t") or "").strip()
            if not q or not t or q in seen:
                continue
            seen.add(q)
            out.append({"t": t[:48], "q": q[:200]})
            if len(out) >= FOLLOWUP_MAX:
                return out
    return out


def panel_from_tools(tool_trace: list[dict] | None, explicit: str | None = None) -> str | None:
    if explicit:
        return explicit
    names = [
        str(s.get("name") or "")
        for s in (tool_trace or [])
        if isinstance(s, dict) and s.get("ok") is not False
    ]
    joined = " ".join(names)
    if "admin_get_session" in joined or "admin_active_sessions" in joined:
        return "sessions"
    if "proposal" in joined or "force_vote" in joined or "ping_voters" in joined:
        return "votes"
    if "admin_get_crew" in joined or "admin_list_crews" in joined:
        return "crews"
    if "admin_find_user" in joined or "admin_get_user" in joined or "admin_missing" in joined:
        return "user"
    if (
        "admin_list_errors" in joined
        or "admin_get_error" in joined
        or "admin_delete_error" in joined
        or "admin_clear_errors" in joined
    ):
        return "errors"
    if (
        "admin_list_bug_reports" in joined
        or "admin_get_bug_report" in joined
        or "admin_close_bug_report" in joined
    ):
        return "bugs"
    if (
        "admin_list_broadcast" in joined
        or "admin_get_broadcast" in joined
        or "admin_force_broadcast" in joined
        or "admin_force_digest" in joined
        or "admin_create_broadcast" in joined
        or "bcast_divert" in joined
        or "admin_list_digest" in joined
    ):
        return "bcast"
    if (
        "admin_list_chats" in joined
        or "admin_send_message" in joined
        or "admin_list_outbound" in joined
        or "admin_get_outbound" in joined
    ):
        return "chats"
    if "admin_usage" in joined or "admin_nn" in joined or "admin_list_agent" in joined:
        return "nn"
    if "admin_overview" in joined:
        return "overview"
    return None


def heuristic_admin_buttons(
    *,
    reply_text: str,
    question: str | None,
) -> list[dict[str, str]]:
    """Fallback quick replies when model forgot GF_BTNS and tools gave none."""
    low = (reply_text or "").lower()
    q = (question or "").lower()
    out: list[dict[str, str]] = []
    if "голосован" in low or "предложен" in low or "голосован" in q:
        out.append(
            {
                "t": "Кто не голоснул?",
                "q": "кто ещё не проголосовал по открытым?",
            }
        )
        out.append(
            {
                "t": "Пингнуть их",
                "q": "пингни неголосовавших по открытым voting",
            }
        )
    if "не залогир" in low or "прогул" in low or "missing" in q:
        out.append({"t": "Тусовки", "q": "список тусовок"})
    if "юзер" in low or "нашёл" in low or "user_id" in low:
        out.append(
            {"t": "Его история", "q": "покажи последние тренировки этого юзера"}
        )
        out.append({"t": "Посещаемость", "q": "посещаемость этого юзера"})
    if (
        "вылет" in low
        or "сбой" in low
        or "ошибк" in low
        or "traceback" in low
        or "error_id" in q
        or "ошибк" in q
    ):
        out.append(
            {
                "t": "Ошибки бота",
                "q": "последние вылеты хендлеров — admin_list_errors",
            }
        )
    if "ошиб" in low or "fail" in low or "agent" in q:
        out.append(
            {
                "t": "Детали хода",
                "q": "покажи детали последнего failed agent run",
            }
        )
    if not out:
        out.extend(ADMIN_FOLLOWUP_PRESETS[:3])
    seen: set[str] = set()
    uniq: list[dict[str, str]] = []
    for b in out:
        if b["q"] in seen:
            continue
        seen.add(b["q"])
        uniq.append(b)
    return uniq[:FOLLOWUP_MAX]
