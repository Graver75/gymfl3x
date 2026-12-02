"""Shared UI labels — light emoji language for menus and screens."""

from __future__ import annotations

import re
from datetime import date, datetime
from html import escape as _html_escape


def esc(text: object) -> str:
    """Escape user/DB text for Telegram HTML parse mode."""
    return _html_escape(str(text), quote=False)


def b(text: object) -> str:
    """Bold HTML; escapes content first."""
    return f"<b>{esc(text)}</b>"


def card(inner_html: str) -> str:
    """Telegram blockquote card (colored strip in modern clients)."""
    return f"<blockquote>{inner_html}</blockquote>"


def confirm_screen(
    *,
    title: str,
    lines: list[str] | None = None,
    footer: str | None = None,
) -> str:
    """Title + optional blockquote body + footer for confirm dialogs."""
    parts = [f"{b(title)}"]
    body = "\n".join(x for x in (lines or []) if x)
    if body:
        parts.append("")
        parts.append(card(body))
    if footer:
        parts.append("")
        parts.append(footer)
    return "\n".join(parts)


def sanitize_coach_user_text(text: str) -> str:
    """Strip English/JSON field leaks from coach reply before showing to the user."""
    if not text:
        return text
    out = text
    replacements = [
        (r"\bbody[_\s-]?weight\s*=\s*true\b", "свой вес"),
        (r"\bbody[_\s-]?weight\s*=\s*false\b", ""),
        (r"\bbody[_\s-]?weight\b", "свой вес"),
        (r"\bbody_kg\b", "вес тела"),
        (r"\bbw\s*=\s*true\b", "свой вес"),
        (r"\bbw\s*=\s*false\b", ""),
        (r"\bpkg\s*=\s*[\d.,]+", "по плану"),
        (r"\bpreps\s*=\s*\d+", "повторы по плану"),
        (r"\bpkg\b", "план"),
        (r"\bpreps\b", "повторы по плану"),
        (r"\bfkg\b", ""),
        (r"\bfreps\b", ""),
        (r"\bpsrc\b", ""),
        (r"\bprpe\b", "RPE по плану"),
        (r"\bhard_streak\s*[=:]\s*(\d+)", r"тяжёлых тренировок подряд: \1"),
        (r"\bhard_streak\b", "тяжёлые тренировки подряд"),
        (r",?\s*что и (?:ex_id|exercise_id)\s*[=:]?\s*\d+", ""),
        (r"\b(?:ex_id|exercise_id)\s*[=:]?\s*\d+", "другое упражнение"),
        (r"(?im)^[ \t]*GF_NEXT:.*$", ""),
        (r"\bGF_NEXT\b", ""),
        (r"(?im)^[ \t]*GF_BTNS:.*$", ""),
        (r"\bGF_BTNS\b", ""),
        (r"(?im)^[ \t]*GF_ACTION:.*$", ""),
        (r"\bGF_ACTION\b", ""),
        # Leaked agent action summaries (model or history echo)
        (r"(?is)\[действия:\s*.*?\]", ""),
        (r"(?im)^[ \t]*\[действия:.*$", ""),
    ]
    for pattern, repl in replacements:
        out = re.sub(pattern, repl, out, flags=re.IGNORECASE)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def coach_html(text: object) -> str:
    """Escape LLM text for Telegram HTML; turn common Markdown into tags.

    Bot default parse_mode is HTML. Models may emit **bold** / lists / #headers
    / `code` / ``` fences; convert those so Telegram renders them. Markdown
    tables become a monospace block or a list, never a raw ``|---|---|``.
    Also strip leaked JSON field names (bodyweight, pkg, …). On unbalanced
    markup the text is escaped and sent as plain characters.
    """
    raw = str(text or "")
    if not raw.strip():
        return _coach_html_body(raw)
    from app.services.coach_markdown import render_plain_html

    return render_plain_html(raw, pretty=False)


def _coach_html_body(text: object) -> str:
    t = sanitize_coach_user_text(str(text or ""))
    t = esc(t)
    # **bold** / __bold__
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t, flags=re.DOTALL)
    t = re.sub(r"__(.+?)__", r"<b>\1</b>", t, flags=re.DOTALL)
    # *italic* / _italic_ — only spans without tags/newlines so we never cross
    # already-converted <b>…</b> (else Telegram: expected </i>, found </b>).
    t = re.sub(
        r"(?<!\*)\*(?!\*)([^*\n<]{1,120})\*(?!\*)",
        r"<i>\1</i>",
        t,
    )
    t = re.sub(
        r"(?<!_)_(?!_)([^_\n<]{1,120})_(?!_)",
        r"<i>\1</i>",
        t,
    )
    # Leading markdown headers → bold line
    t = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", t)
    # Bullet / numbered lists → • / 1.
    t = re.sub(r"(?m)^\s*[-*•]\s+", "• ", t)
    t = re.sub(r"(?m)^\s*(\d+)[.)]\s+", r"\1. ", t)
    return t


def coach_plain(text: object) -> str:
    """Escape-free plain text for Telegram parse_mode=None fallbacks."""
    t = sanitize_coach_user_text(str(text or ""))
    t = re.sub(r"<[^>]+>", "", t)
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return t


# Weight×reps(+sets) runs for monospace highlighting in coach cards
_SET_RUN_RE = re.compile(
    r"("
    r"(?:свой вес|\d+(?:[.,]\d+)?)\s*[×xXхХ]\s*\d+"
    r"(?:\s*[×xXхХ]\s*\d+)?"
    r"(?:\s*[·•+]\s*(?:свой вес|\d+(?:[.,]\d+)?)\s*[×xXхХ]\s*\d+(?:\s*[×xXхХ]\s*\d+)?)*"
    r")"
)


def _code_set_runs(html_line: str) -> str:
    """Wrap kg×reps clusters in <code>, skipping content already inside tags."""
    if "<code>" in html_line:
        return html_line
    return _SET_RUN_RE.sub(r"<code>\1</code>", html_line)


def _plain(html_line: str) -> str:
    return re.sub(r"<[^>]+>", "", html_line)


def _is_solo_bold(ln: str) -> bool:
    return bool(re.fullmatch(r"<b>[^<]{1,90}</b>", ln.strip()))


def _format_card_body_line(ln: str) -> str | None:
    """Turn a bullet/plain card line into a compact pretty row (or None to skip)."""
    s = ln.strip()
    if not s:
        return None
    if s.startswith("• "):
        s = s[2:].strip()
    plain = _plain(s).strip()
    low = plain.lower()

    # совет: …
    if low.startswith("совет") or low.startswith("💡"):
        tip = re.sub(r"(?i)^(совет|💡)\s*:?\s*", "", plain).strip()
        tip = tip[:220]
        return f"💡 {esc(tip)}" if tip else None

    # план / цель
    if low.startswith("план") or low.startswith("цель"):
        rest = re.sub(r"(?i)^(план|цель)\s*:?\s*", "", s).strip()
        rest_plain = _plain(rest)
        # Prefer coding only the set-run portion
        return f"→ план {_code_set_runs(rest) if rest else esc(rest_plain)}"

    # прогресс
    if low.startswith("прогресс"):
        rest = re.sub(r"(?i)^прогресс\s*:?\s*", "", s).strip()
        return f"↗ {_code_set_runs(rest)}"

    # прошлый раз / факт
    if low.startswith("прошлый") or low.startswith("факт"):
        date_m = re.search(r"\((\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?)\)", plain)
        date_s = date_m.group(1) if date_m else None
        note = ""
        core = plain
        for sep in (" — ", " – ", " - "):
            if sep in plain:
                core, note = plain.split(sep, 1)
                break
        core = re.sub(
            r"(?i)^(прошлый раз|факт)\s*(\([^)]*\))?\s*:?\s*",
            "",
            core,
        ).strip()
        head = f"<i>{esc(date_s)}</i> · " if date_s else ""
        if _SET_RUN_RE.search(core):
            line = f"{head}{_code_set_runs(esc(core))}".rstrip(" ·")
        else:
            line = f"{head}{esc(core)}".rstrip(" ·")
        if note.strip():
            line = f"{line}\n<i>{esc(note.strip()[:160])}</i>"
        return line or None

    # generic bullet / text with possible sets
    return _code_set_runs(s)


def coach_pretty_html(text: object) -> str:
    """Card layout for coach digests: blockquote per topic, code for kg×reps.

    Makes chat/week/session replies scannable in Telegram regardless of how
    dense the model wrote the source Markdown. Markdown tables are pulled out
    first so a card layout does not shred them into pipe characters.
    """
    raw_in = str(text or "")
    if not raw_in.strip():
        return _coach_pretty_body(raw_in)
    from app.services.coach_markdown import render_plain_html

    return render_plain_html(raw_in, pretty=True)


def _coach_pretty_body(text: object) -> str:
    # Model may emit raw blockquotes — strip to avoid nested/broken tags
    cleaned = re.sub(
        r"</?blockquote[^>]*>",
        "",
        str(text or ""),
        flags=re.IGNORECASE,
    )
    raw = _coach_html_body(cleaned).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return ""
    lines = [ln.strip() for ln in raw.split("\n")]

    header: list[str] = []
    cards: list[tuple[str | None, list[str]]] = []
    footer: list[str] = []
    title: str | None = None
    body: list[str] = []
    phase = "header"  # header | card | footer

    def flush_card() -> None:
        nonlocal title, body
        if title is None and not body:
            return
        cards.append((title, body))
        title = None
        body = []

    for ln in lines:
        if not ln:
            continue
        plain = _plain(ln).strip()
        low = plain.lower()

        if _is_solo_bold(ln):
            # Section title only when we have no header yet (e.g. model skipped ##)
            if (
                phase == "header"
                and not header
                and title is None
                and not body
                and not cards
            ):
                header.append(ln)
                continue
            flush_card()
            phase = "card"
            title = ln
            continue

        # Footer mid-card: plain "Итог: …" or "<b>Итог:</b> …"
        if low.startswith("итог"):
            flush_card()
            phase = "footer"
            rest = re.sub(r"(?i)^итог\s*:?\s*", "", plain).strip()
            footer.append(f"<b>Итог</b> · {esc(rest)}" if rest else "<b>Итог</b>")
            continue

        if phase == "footer":
            footer.append(_code_set_runs(ln))
            continue

        if phase == "header" and title is None and not cards:
            # preamble before first card title
            header.append(_code_set_runs(ln))
            continue

        phase = "card"
        body.append(ln)

    flush_card()

    parts: list[str] = []
    if header:
        parts.append("\n".join(header))

    for c_title, c_body in cards:
        rows: list[str] = []
        if c_title:
            rows.append(c_title)
        for raw_ln in c_body:
            formatted = _format_card_body_line(raw_ln)
            if formatted:
                rows.append(formatted)
        if not rows:
            continue
        parts.append(card("\n".join(rows)))

    if footer:
        if parts:
            parts.append("")
        parts.append("\n".join(footer))

    # Fallback: nothing parsed as cards — spaced article layout
    if not cards:
        return article_html(text)

    text_out = "\n\n".join(parts)
    text_out = re.sub(r"\n{3,}", "\n\n", text_out).strip()
    return text_out


def article_html(text: object) -> str:
    """Like coach_html, but force readable spacing for long chat posts."""
    t = _coach_html_body(text).replace("\r\n", "\n").replace("\r", "\n").strip()
    lines = [ln.strip() for ln in t.split("\n")]
    out: list[str] = []

    def _is_bullet(s: str) -> bool:
        return s.startswith("• ") or bool(re.match(r"^\d+\.\s", s))

    def _is_heading(s: str) -> bool:
        return s.startswith("<b>") and s.endswith("</b>") and len(s) < 120

    for line in lines:
        if not line:
            if out and out[-1] != "":
                out.append("")
            continue
        # blank line before bullets / new headings (except at start)
        if out and out[-1] != "" and (_is_bullet(line) or _is_heading(line)):
            out.append("")
        out.append(line)
        # blank line after each bullet / heading
        if _is_bullet(line) or _is_heading(line):
            out.append("")

    while out and out[-1] == "":
        out.pop()
    # collapse accidental 3+ blank lines
    compact: list[str] = []
    blank_run = 0
    for ln in out:
        if ln == "":
            blank_run += 1
            if blank_run <= 1:
                compact.append("")
        else:
            blank_run = 0
            compact.append(ln)
    return "\n".join(compact)

def pre(text: object, *, limit: int | None = None) -> str:
    """Monospace block for raw JSON / payloads (Telegram HTML ≈ markdown ```)."""
    body = str(text)
    if limit is not None and len(body) > limit:
        body = body[: max(0, limit - 1)] + "…"
    return f"<pre>{esc(body)}</pre>"


def pre_chunk(header: str, body: str, *, max_total: int = 4090) -> str:
    """Header + <pre>body</pre>, trimming body so the message fits Telegram limits."""
    open_t, close_t = "<pre>", "</pre>"
    room = max_total - len(header) - len(open_t) - len(close_t)
    if room < 64:
        room = 64
    piece = body if len(body) <= room else body[: room - 1] + "…"
    return f"{header}{open_t}{esc(piece)}{close_t}"

# Reply menu (exact texts for F.text filters)
BTN_WORKOUT = "🏋️ Тренировка"
BTN_TODAY = "📅 Сегодня"
BTN_HISTORY = "📜 История"
BTN_PROGRAM = "📋 Программа"
BTN_PROFILE = "👤 Профиль"
BTN_COACH = "🧠 ИИ-разбор"
BTN_TENNIS = "🎾 Теннис"
BTN_ADMIN = "⚙️ Админка"
BTN_SETTINGS = "⚙️ Настройки"
BTN_ADM_CHAT_MENU = "🤖 Админ-чат"

# Common actions
BTN_BACK = "⬅️ Назад"
BTN_CANCEL = "✖️ Отмена"
BTN_SKIP = "⏭️ Пропустить"
BTN_ENTER_WEIGHT = "⌨️ Ввести вес"
BTN_ENTER_REPS = "⌨️ Ввести число"
BTN_FINISH_WORKOUT = "🏁 Закончить тренировку"
BTN_MORE_SET = "➕ Ещё подход"
BTN_SS_SAME = "➕ Ещё подход этого"
BTN_SS_LEAVE = "↩️ Выйти из суперсета"
BTN_AS_LAST = "📌 Как в прошлый раз"
ICO_PIN = "🎯"
BTN_PIN_SET = "🎯 Установить рабочий вес"
BTN_PIN_CLEAR = "🗑 Сбросить рабочий вес"


def btn_pin_current(kg: float) -> str:
    return f"🎯 Рабочий вес: {kg:g} кг"


def btn_pin_save(kg: float) -> str:
    return f"✅ {kg:g} кг — сохранить"
BTN_AS_LAST_OK = "✅ Да, как в прошлый раз"
BTN_DROP_SET = "↘️ Дроп-сет"
BTN_EX_DONE = "✅ Готово по упражнению"
BTN_UNDO_SET = "↩️ Отменить последний подход"
BTN_REPLACE_EX = "🔄 Заменить"
BTN_REPLACE_CONFIRM = "✅ Выбрать замену"
BTN_REPLACE_PHOTO = "📷 Фото тренажёра"
BTN_REPLACE_POOL = "📚 Мои и архив"
BTN_REPLACE_NEW = "➕ Создать своё"
BTN_REPLACE_SAVE = "✅ В мои · заменить сегодня"
BTN_ADD_TODAY = "➕ Добавить на сегодня"
BTN_ADD_TODAY_SAVE = "✅ В мои · добавить сегодня"
BTN_ADD_PROGRAM = "📌 Добавить в программу"
BTN_ADD_PROGRAM_SAVE = "📌 Сохранить в программу"
BTN_ARCH_OPEN = "📚 Архив ▸"
BTN_ARCH_CLOSE = "📚 Скрыть архив ▾"
BTN_ARCH_PHOTO = "📷 Фото тренажёра"
BTN_ARCH_SAVE = "✅ В мои · начать"
BTN_EX_SEARCH = "🔎 Поиск упражнения"
BTN_POOL_MINE = "🧰 Мои упражнения"
BTN_POOL_ARCHIVE = "📚 Архив"
BTN_EX_SEARCH_AGAIN = "🔎 Другой запрос"
BTN_EX_SEARCH_TAKE = "✅ Взять"
BTN_EX_SEARCH_EMPTY_MINE = "В «Мои» пока пусто — найди через Поиск или сфоткай тренажёр"
BTN_EX_SEARCH_EMPTY_ARCH = "Архив пуст"


def superset_after_set_hint() -> str:
    return (
        "\nСуперсет: к партнёру, ещё подход этого "
        "или выйти и дальше без суперсета."
    )


def same_exercise_set_label(target_sets: int, done_sets: int) -> str:
    """Another set of the exercise on screen, not the superset partner."""
    if target_sets and done_sets < target_sets:
        return f"{BTN_SS_SAME} ({done_sets}/{target_sets})"
    return BTN_SS_SAME


def grip_switch_label(partner_name: str, *, next_round: bool = False) -> str:
    short = partner_name.strip()
    # Reserve space for « · круг» suffix on the return-to-A button
    limit = 32 if next_round else 40
    if len(short) > limit:
        short = short[: limit - 1] + "…"
    if next_round:
        return f"→ {short} · круг"
    return f"→ {short}"

BTN_RESET_WORKOUT = "🔄 Сбросить тренировку"
BTN_RESET_WORKOUT_OK = "🗑️ Да, сбросить подходы"
BTN_PROFILE_PROGRESS = "🏅 Мой прогресс"
BTN_PROFILE_RANKS = "🏆 Рейтинг"
BTN_RANKS_OVERALL = "🏆 ×BW"
BTN_RANKS_ABS = "🏋️ Абсолют"
BTN_RANKS_BY_EX = "📌 Упражнения"
BTN_RANKS_TITLES = "🎖️ Звания"
BTN_RANKS_ATTEND = "📅 Посещаемость"
BTN_PROFILE_RESET = "🧹 Обнулить мои данные"
BTN_PROFILE_RESET_OK = "🗑️ Да, обнулить всё"
BTN_PROFILE_EDIT_NAME = "✏️ Имя"
BTN_PROFILE_EDIT_CODE = "🏷 Код"
BTN_PROFILE_EDIT_AGE = "🎂 Возраст"
BTN_PROFILE_EDIT_WEIGHT = "⚖️ Вес"
BTN_PROFILE_EDIT_HEIGHT = "📏 Рост"

BTN_OPEN_BOT = "🚀 Открыть бота"
BTN_CHECKIN_SKIP = "⏭️ Пропустить чекин"
BTN_CHECKIN_DONE = "✅ Готово"

# Log levels
LOG_LEVEL_LABELS = {
    "minimal": "Минимум",
    "standard": "Стандарт",
    "detailed": "Подробно",
}
LOG_LEVEL_HINTS = {
    "minimal": "вес, повторы, сложность, заметки",
    "standard": "+ чекин в конце: энергия / сон / боль",
    "detailed": "+ RPE на каждый подход и чекин",
}

# Difficulty
BTN_EASY = "😌 Легко"
BTN_NORMAL = "😐 Норм"
BTN_HARD = "😤 Тяжело"
BTN_FAILURE = "💀 Отказ"
BTN_NOTE = "📝 Заметка"

# Workout start
BTN_MODE_TODAY = "📅 По графику сегодня"
BTN_MODE_NEW_DAY = "➕ Регулярная тренировка"
BTN_MODE_FREE = "✨ Свободная тренировка"
BTN_MODE_OTHER = "📋 Другой день"
BTN_FROM_ARCHIVE = "📦 Из архива упражнений"

# History
BTN_HIST_SESSIONS = "📅 Последние тренировки"
BTN_HIST_EXERCISES = "💪 По упражнениям"
BTN_HIST_EXCEL = "📥 Excel"
BTN_HIST_WEEK = "📊 Сводка за неделю"
BTN_HIST_EDIT_LAST = "✏️ Править последнюю"
BTN_HIST_OTHERS = "👥 Чужая история"
BTN_HIST_ATHLETES = "⬅️ К атлетам"
BTN_HIST_MY = "📜 Моя история"
BTN_HIST_ADMIN = "⚙️ В админку"
BTN_HIST_EDIT_SETS = "✏️ Править подходы"
BTN_HIST_DELETE_SESSION = "🗑️ Удалить тренировку"
BTN_HIST_DELETE_CONFIRM = "🗑️ Да, удалить"

# Admin
BTN_ADM_TEMPLATES = "📋 Шаблоны дней"
BTN_ADM_CURRENT = "💪 Текущие упражнения"
BTN_ADM_ARCHIVE = "📦 Архив упражнений"
BTN_ADM_MY_EX = "🧰 Мои упражнения"
BTN_ADM_SCHEDULE = "📅 График недели"
BTN_ADM_HOURS = "⏰ Часы напоминаний"
BTN_ADM_RETENTION = "📊 Удержание (Retention)"
BTN_ADM_ATHLETES_HIST = "📜 История атлетов"
BTN_ADM_MISSING = "👀 Кто не залогировал"
BTN_ADM_USERS = "👥 Пользователи"
BTN_ADM_CREWS = "🏠 Тусовки"
BTN_ADM_CREWS_SYNC = "🔄 Пересчитать тусовки"
BTN_ADM_CREW_MOVE = "➡️ Переместить"
BTN_ADM_CREW_MOVE_SOLO = "👤 В solo"
BTN_ADM_CREW_MOVE_OK = "✅ Переместить"
BTN_ADM_RANKS_GLOBAL = "🏆 Общий рейтинг"
BTN_ADM_CHATS = "💬 Чаты бота"
BTN_ADM_LEVELS = "🏅 Уровни силы"
BTN_ADM_SNAPSHOT = "🧠 Выгрузка для NN"
BTN_ADM_SNAPSHOT_DL = "📎 Скачать JSON"
BTN_ADM_BACKUPS = "💾 Бэкапы"
BTN_ADM_BACKUP_DOWNLOAD = "⬇️ Скачать"
BTN_ADM_NN_LOAD = "📊 Нагрузка NN"
BTN_ADM_NN_DYN = "📈 Динамика"
BTN_ADM_NN_LOGS = "📋 Запросы ИИ"
BTN_ADM_AGENT_RUNS = "🛠 Ходы агента"
BTN_ADM_AGENT_FEEDBACK = "📝 Заметки агента"
BTN_ADM_NN_PROMPTS = "📜 Промпты ИИ"
BTN_ADM_NN_PROMPT_DATA = "📦 Полные данные"
BTN_ADM_NN_DIALOG_HIST = "🗣 История диалога"
BTN_ADM_NN_TOOLS = "🧰 Тулзы агента"
BTN_ADM_NN_SOFT_ASK = "🎯 Мягкие запросы"
BTN_ADM_ACTION_LOGS = "🧾 Лог действий"
BTN_ADM_BCAST = "📣 Рассылки (тест/форс)"
BTN_ADM_ARTICLES = "📰 Статьи в чаты"
BTN_ADM_TASKS = "🗓 Задачи"
BTN_ADM_HIDDEN_AI = "🤫 Скрытые ИИ"
BTN_ADM_AI_CHAT = "🤖 Админ-чат"

# Coach / NN
BTN_COACH_WEEK = "📊 Разбор недели"
BTN_COACH_MONTH = "📅 Разбор месяца"
BTN_COACH_EXERCISE = "💪 Совет по упражнению"
BTN_COACH_CHAT = "💬 Спросить тренера"
BTN_COACH_SET = "🧠 Совет ИИ"
BTN_PROGRAM_AI = "Совет ИИ"
BTN_PROGRAM_CHANGES = "Изменения"
BTN_PROGRAM_EDIT = "✏️ Изменить"
BTN_PROGRAM_PICK = "🔄 Сменить программу"
BTN_PROGRAM_DRAFTS = "🗂 Черновики"
BTN_ADM_PROG_ACCESS = "📋 Доступ к программам"
ICO_GROUP_PROGRAM = "👥"
ICO_SOLO_PROGRAM = "👤"


def program_kind_label(is_group: bool) -> str:
    return "программа чата" if is_group else "своя программа"


def program_pick_row(name: str, *, is_group: bool, active: bool) -> str:
    ico = ICO_GROUP_PROGRAM if is_group else ICO_SOLO_PROGRAM
    return f"{'✅' if active else ico} {name}"[:60]
BTN_PROPOSAL_SUBMIT = "К согласованию"
BTN_PROPOSAL_CANCEL = "Отмена"
BTN_PROPOSAL_REWRITE = "Переписать"
BTN_PROPOSAL_REASK = "Заново спросить ИИ"
BTN_PROPOSAL_SEND = "Отправить в тусовку"
BTN_PROPOSAL_BACK = "Назад к черновику"
BTN_VOTE_YES = "Да"
BTN_VOTE_NO = "Нет"
BTN_ADM_PROPOSALS = "🗳 Согласования"

# Program review alarm 1–5
PROGRAM_ALARM_EMOJI = {
    1: "✅",
    2: "🟡",
    3: "⚠️",
    4: "🟠",
    5: "☠️",
}
BTN_COACH_PROMPT = "📜 Промпт и данные"
BTN_COACH_CLEAR = "🧹 Очистить диалог"
BTN_COACH_CLEAR_OK = "🗑️ Да, очистить диалог"
BTN_COACH_REFRESH = "🔄 Обновить статус"
ICO_NN = "🧠"
# User-facing progress label for coach/group agent turns (not admin chat)
LABEL_NN_COACH = "Тренер"

BTN_TN_NEW = "➕ Новая игра"
BTN_TN_HISTORY = "📜 История матчей"
BTN_TN_STATS = "📊 Статистика"
BTN_TN_SCORE = "✍️ Внести счёт"
BTN_TN_LEAVE = "🚪 Снять себя с матча"
BTN_TN_CUSTOM_SCORE = "⌨️ Другое число"
BTN_TN_EDIT_SCORE = "✏️ Изменить счёт"
BTN_TN_ADMIN_CANCEL = "🚫 Отменить матч"
BTN_TN_DELETE = "🗑️ Удалить матч"
BTN_TN_DELETE_OK = "✅ Да, удалить"

# Profile AI digests
BTN_PROFILE_AI = "🤖 Рассылки ИИ"
BTN_PROFILE_AI_MEMORY = "🧠 Память тренера"
BTN_PROFILE_AI_MEM_ADD = "➕ Добавить заметку"
BTN_PROFILE_AI_MEM_CLEAR = "🗑️ Очистить память"
BTN_PROFILE_AI_MEM_CLEAR_OK = "✅ Да, очистить память"
AI_DEST_LABELS = {
    "dm": "личка с ботом",
    "group": "общий чат",
    "both": "личка + общий чат",
}

# Screen markers
ICO_EXERCISE = "🏋️"
ICO_TARGET = "🎯"
ICO_PR = "🏆"
ICO_REST = "⏱"
ICO_SET = "📦"
ICO_LAST = "📌"
ICO_NOW = "📍"
ICO_NOTE = "📝"
ICO_DONE = "✅"
ICO_PREV = "⬅️"
ICO_NEXT = "➡️"
ICO_MAP = "🗺️"
ICO_HISTORY = "📜"
ICO_ADMIN = "⚙️"
ICO_WAVE = "👋"
ICO_FIRE = "🔥"
ICO_RECAP = "📝"


def format_user_date(value: date | datetime | str | None) -> str:
    """User-facing dates as dd.mm.YYYY (Moscow calendar day for datetimes)."""
    if value is None:
        return "—"
    try:
        if isinstance(value, datetime):
            from app.services.timeutil import as_local

            local = as_local(value)
            if local is None:
                return "—"
            return local.strftime("%d.%m.%Y")
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return "—"
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            # Already dd.mm.YYYY?
            if len(raw) == 10 and raw[2] == "." and raw[5] == ".":
                return raw
            if "T" in raw or (len(raw) >= 19 and raw[4] == "-" and " " in raw[:19]):
                # Datetime string → local calendar day
                from app.services.timeutil import as_local

                norm = raw.replace(" ", "T", 1) if "T" not in raw else raw
                dt = datetime.fromisoformat(norm)
                local = as_local(dt)
                if local is None:
                    return "—"
                return local.strftime("%d.%m.%Y")
            value = date.fromisoformat(raw)
        return value.strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        return str(value)


def format_user_datetime(value: datetime | str | None) -> str:
    """User-facing date+time as dd.mm.YYYY HH:MM in app timezone (Moscow)."""
    if value is None:
        return "—"
    try:
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return "—"
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            # Already formatted?
            if len(raw) >= 16 and raw[2] == "." and raw[5] == ".":
                return raw[:16]
            raw = raw.replace(" ", "T", 1) if "T" not in raw and len(raw) >= 19 else raw
            value = datetime.fromisoformat(raw)
        from app.services.timeutil import as_local

        local = as_local(value)
        if local is None:
            return "—"
        return local.strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError):
        return str(value)


def label_target(text: str) -> str:
    return f"{ICO_TARGET} Цель: {text}"


def label_now(text: str) -> str:
    return f"{ICO_NOW} Сейчас: {text}"


def label_pr(text: str) -> str:
    return f"{ICO_PR} {text}" if not text.startswith("PR") else f"{ICO_PR} {text}"


def label_rest(line: str) -> str:
    """Turn '\\nОтдых: m:ss' into emoji form; pass-through empty."""
    if not line:
        return ""
    raw = line.strip()
    if raw.startswith("Отдых:"):
        return f"\n{ICO_REST} {raw}"
    if raw.startswith("\nОтдых:"):
        return f"\n{ICO_REST} {raw.lstrip()}"
    return line.replace("Отдых:", f"{ICO_REST} Отдых:", 1)


def label_set(n: int, drop_index: int = 0) -> str:
    if drop_index > 0:
        return f"{ICO_SET} Подход {n} · дроп {drop_index}"
    return f"{ICO_SET} Подход {n}"


def label_exercise(name: str, machine_name: str | None = None) -> str:
    line = f"{ICO_EXERCISE} {esc(name)}"
    machine = (machine_name or "").strip()
    if machine:
        # HTML <code> — моноширинно в Telegram (как `` в markdown)
        line += f"\n<code>{esc(machine)}</code>"
    return line


def more_set_label(target_sets: int, done_sets: int) -> str:
    if target_sets and done_sets < target_sets:
        return f"{BTN_MORE_SET} ({done_sets}/{target_sets})"
    return BTN_MORE_SET
