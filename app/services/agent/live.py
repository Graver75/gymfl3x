"""Live coach chat: progress updates and a pausable ask_user.

The agent posts short messages while it works (`send_update`, or the first
step's plan sentence). `ask_user` stores the loop transcript and the pending
tool call so a button or the next message from the same user can resume the
run after a restart.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AgentPausedRun

logger = logging.getLogger("gymflex.agent.live")

ASK_TOOL = "ask_user"
UPDATE_TOOL = "send_update"

MAX_OPTIONS = 6
MAX_OPTION_LEN = 40
MAX_QUESTION_LEN = 500
MAX_UPDATE_LEN = 800
MAX_STATE_CHARS = 480_000

_PLAN_RE = re.compile(
    r"(?i)(сейчас|сначала|гляну|посмотрю|проверю|открою|сверю|"
    r"потом|затем|щас|минуту|секунду|посмотрю)"
)
_CANCEL_EXACT_RE = re.compile(
    r"(?i)^\s*(отмена|забей|забудь|неважно|стоп|не\s+то|другой\s+вопрос)\s*[.!]?\s*$"
)
_NEW_QUESTION_RE = re.compile(
    r"(?i)(забудь|другой\s+вопрос|не\s+то\b|смени\s+тему|"
    r"лучше\s+(скажи|расскажи|посмотри)|а\s+что\s+по\b|подожди)"
)

# Idempotent DDL. create_all also builds the table from the model; this
# covers databases that already existed before the model was added.
AGENT_PAUSED_RUNS_DDL = """
CREATE TABLE IF NOT EXISTS agent_paused_runs (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    chat_id BIGINT NOT NULL,
    message_thread_id BIGINT,
    reply_to_message_id INTEGER,
    ask_message_id INTEGER,
    kind VARCHAR(32),
    group_chat_db_id INTEGER,
    default_crew_id INTEGER,
    status VARCHAR(16) NOT NULL DEFAULT 'waiting',
    question TEXT,
    options_json TEXT,
    allow_text BOOLEAN NOT NULL DEFAULT 1,
    source_question TEXT,
    state_json TEXT,
    updates_sent INTEGER NOT NULL DEFAULT 0,
    answer_text TEXT,
    answer_source VARCHAR(16),
    error TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    expires_at DATETIME,
    answered_at DATETIME
)
"""

_PAUSED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("user_id", "INTEGER"),
    ("chat_id", "BIGINT"),
    ("message_thread_id", "BIGINT"),
    ("reply_to_message_id", "INTEGER"),
    ("ask_message_id", "INTEGER"),
    ("kind", "VARCHAR(32)"),
    ("group_chat_db_id", "INTEGER"),
    ("default_crew_id", "INTEGER"),
    ("status", "VARCHAR(16) DEFAULT 'waiting'"),
    ("question", "TEXT"),
    ("options_json", "TEXT"),
    ("allow_text", "BOOLEAN DEFAULT 1"),
    ("source_question", "TEXT"),
    ("state_json", "TEXT"),
    ("updates_sent", "INTEGER DEFAULT 0"),
    ("answer_text", "TEXT"),
    ("answer_source", "VARCHAR(16)"),
    ("error", "TEXT"),
    ("created_at", "DATETIME"),
    ("expires_at", "DATETIME"),
    ("answered_at", "DATETIME"),
)


async def ensure_agent_paused_runs(conn) -> None:
    """Create the paused-run table and any missing columns. Safe to re-run."""
    from sqlalchemy import text

    await conn.execute(text(AGENT_PAUSED_RUNS_DDL))
    await conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_agent_paused_chat_user_status "
            "ON agent_paused_runs(chat_id, user_id, status)"
        )
    )
    await conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_agent_paused_expires "
            "ON agent_paused_runs(status, expires_at)"
        )
    )
    rows = await conn.execute(text("PRAGMA table_info(agent_paused_runs)"))
    have = {row[1] for row in rows}
    for name, ddl in _PAUSED_COLUMNS:
        if name not in have:
            await conn.execute(
                text(f"ALTER TABLE agent_paused_runs ADD COLUMN {name} {ddl}")
            )


def ask_timeout_sec() -> int:
    try:
        from app.config import get_settings

        return max(30, int(get_settings().agent_ask_timeout_sec))
    except Exception:
        return 600


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def norm_update(text: str) -> str:
    return " ".join((text or "").strip().lower().split())[:200]


@dataclass
class LiveUpdateGate:
    """Cap and throttle chat updates for one agent run."""

    cap: int = 4
    min_interval: float = 2.5
    sent: int = 0
    last_mono: float = 0.0
    last_norm: str = ""

    @classmethod
    def from_settings(cls, *, sent: int = 0) -> LiveUpdateGate:
        cap = 4
        interval = 2.5
        try:
            from app.config import get_settings

            settings = get_settings()
            cap = int(settings.agent_live_update_cap)
            interval = float(settings.agent_live_update_interval_sec)
        except Exception:
            pass
        return cls(cap=max(1, cap), min_interval=max(0.0, interval), sent=max(0, sent))

    def admit(self, text: str, *, now: float | None = None) -> tuple[bool, str]:
        norm = norm_update(text)
        if not norm:
            return False, "empty"
        if norm == self.last_norm:
            return False, "duplicate"
        if self.sent >= self.cap:
            return False, "cap"
        clock = time.monotonic() if now is None else now
        # The first two messages (ack + one finding) go out immediately.
        if (
            self.sent >= 2
            and self.last_mono
            and (clock - self.last_mono) < self.min_interval
        ):
            return False, "rate"
        return True, "ok"

    def commit(self, text: str, *, now: float | None = None) -> None:
        self.sent += 1
        self.last_norm = norm_update(text)
        self.last_mono = time.monotonic() if now is None else now


def thread_kwargs(
    *,
    kind: str | None,
    reply_to_message_id: int | None,
    message_thread_id: int | None,
) -> dict[str, int]:
    """Reply threading in groups; forum topics keep message_thread_id."""
    kw: dict[str, int] = {}
    if message_thread_id:
        try:
            kw["message_thread_id"] = int(message_thread_id)
        except (TypeError, ValueError):
            pass
    if (kind or "") == "chat_group" and reply_to_message_id:
        try:
            kw["reply_to_message_id"] = int(reply_to_message_id)
        except (TypeError, ValueError):
            pass
    return kw


def same_thread(row_thread: int | None, incoming: int | None) -> bool:
    if row_thread in (None, 0):
        return incoming in (None, 0)
    try:
        return int(row_thread) == int(incoming or 0)
    except (TypeError, ValueError):
        return False


def actor_may_answer(*, asker_user_id: int, actor_user_id: int) -> bool:
    return int(asker_user_id) == int(actor_user_id)


def ack_text_from_step(text: str | None, tool_names: list[str]) -> str | None:
    """Short plan sentence on the first step, posted without a second LLM call."""
    names = [n for n in tool_names if n]
    if not names or set(names) <= {ASK_TOOL}:
        return None
    raw = (text or "").strip()
    if not raw or len(raw) > 320 or raw.count("\n") > 2:
        return None
    if "gf_action" in raw.lower():
        return None
    if not _PLAN_RE.search(raw):
        return None
    return raw


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    raw = str(value).strip().lower()
    if raw in {"1", "true", "yes", "да", "on"}:
        return True
    if raw in {"0", "false", "no", "нет", "off"}:
        return False
    return default


def _norm_ru(text: str) -> str:
    return " ".join((text or "").strip().lower().replace("ё", "е").split())


def parse_ask_args(args: dict[str, Any] | None) -> dict[str, Any]:
    raw = args or {}
    question = str(raw.get("question") or "").strip()
    if not question:
        return {"error": "Нужен question — что именно спросить."}
    question = question[:MAX_QUESTION_LEN]
    options_raw = raw.get("options")
    if isinstance(options_raw, str):
        options_raw = [p.strip() for p in re.split(r"[,|]", options_raw)]
    options: list[str] = []
    if isinstance(options_raw, list):
        for item in options_raw:
            label = str(item or "").strip().replace("\n", " ")
            if not label:
                continue
            options.append(label[:MAX_OPTION_LEN])
            if len(options) >= MAX_OPTIONS:
                break
    allow_text = _as_bool(raw.get("allow_text"), True)
    if not options:
        allow_text = True
    return {"question": question, "options": options, "allow_text": allow_text}


def format_ask_text(question: str, *, options: list[str], allow_text: bool) -> str:
    lines = [(question or "").strip()]
    if allow_text and options:
        lines.append("")
        lines.append("Можно нажать кнопку или написать свой ответ.")
    elif allow_text:
        lines.append("")
        lines.append("Напиши ответ одним сообщением.")
    return "\n".join(lines).strip()


def match_option(text: str, options: list[str]) -> tuple[int, str] | None:
    norm = _norm_ru(text)
    if not norm:
        return None
    for i, opt in enumerate(options):
        if _norm_ru(opt) == norm:
            return i, opt
    if norm.isdigit():
        idx = int(norm) - 1
        if 0 <= idx < len(options):
            return idx, options[idx]
    return None


def classify_pending_text(
    text: str,
    *,
    options: list[str],
    allow_text: bool,
    reply_to_ask: bool,
) -> str:
    """answer | new_question | cancel.

    The next message from the asking user is the candidate. A new request
    does not become the tool result. Someone else never reaches this helper.
    """
    raw = (text or "").strip()
    if not raw:
        return "cancel"
    if _CANCEL_EXACT_RE.match(raw):
        return "cancel"
    if match_option(raw, options) is not None:
        return "answer"
    if not allow_text:
        return "new_question"
    looks_new = bool(_NEW_QUESTION_RE.search(raw)) or (
        raw.endswith("?") and len(raw) > 50
    )
    if reply_to_ask:
        if looks_new and len(raw) > 80:
            return "new_question"
        return "answer"
    if looks_new or len(raw) > 240:
        return "new_question"
    return "answer"


def answer_tool_payload(
    *,
    source: str,
    text: str | None,
    option_index: int | None,
) -> dict[str, Any]:
    if source == "timeout":
        return {
            "ok": False,
            "timed_out": True,
            "answer": None,
            "source": "timeout",
            "reason": (
                "Пользователь не ответил вовремя. Продолжай без уточнения: "
                "выбери разумный вариант сам и одной фразой скажи, что предположил."
            ),
        }
    return {
        "ok": True,
        "answer": text,
        "source": source,
        "option_index": option_index,
    }


def inject_answer(state: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Append the ask_user tool result and return a new checkpoint."""
    wire = state.get("wire") or "openai"
    out = dict(state)
    if wire == "openai":
        messages = list(out.get("messages") or [])
        messages.append(
            {
                "role": "tool",
                "tool_call_id": str(out.get("pending_tool_call_id") or "ask_user"),
                "content": json.dumps(payload, ensure_ascii=False, default=str),
            }
        )
        out["messages"] = messages
    elif wire == "gemini":
        contents = list(out.get("contents") or [])
        parts = list(out.get("pending_responses") or [])
        parts.append(
            {
                "functionResponse": {
                    "name": ASK_TOOL,
                    "response": payload,
                }
            }
        )
        contents.append({"role": "user", "parts": parts})
        out["contents"] = contents
        out["pending_responses"] = []
    else:
        results = list(out.get("pending_results") or [])
        results.append({"name": ASK_TOOL, "result": payload})
        out["current_user"] = (
            "[tool_result]\n"
            + json.dumps(results, ensure_ascii=False, default=str)[:8000]
            + "\nПродолжи: ответь пользователю или вызови ещё GF_ACTION."
        )
        out["pending_results"] = results
    return out


def shrink_state(state: dict[str, Any]) -> dict[str, Any]:
    out = dict(state)
    messages = out.get("messages")
    if isinstance(messages, list) and len(messages) > 8:
        head = messages[:1] if messages and messages[0].get("role") == "system" else []
        out["messages"] = head + messages[-6:]
    contents = out.get("contents")
    if isinstance(contents, list) and len(contents) > 8:
        out["contents"] = contents[-6:]
    hist = out.get("hist")
    if isinstance(hist, list) and len(hist) > 8:
        out["hist"] = hist[-6:]
    return out


def ask_keyboard(run_id: int, options: list[str]):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    rows = [
        [
            InlineKeyboardButton(
                text=label[:MAX_OPTION_LEN] or "·",
                callback_data=f"agu:{int(run_id)}:{i}",
            )
        ]
        for i, label in enumerate(options)
    ]
    if not rows:
        return None
    return InlineKeyboardMarkup(inline_keyboard=rows)


def live_message_parts(text: str, *, kind: str | None):
    """Markdown for a progress note or a question, same renderer as the final reply."""
    from app.services.coach_markdown import (
        TextSegment,
        expand_outbound,
        render_coach_message,
    )

    pretty = (kind or "chat") != "chat_admin"
    segments = render_coach_message(text or "", pretty=pretty, images=True)
    if not segments and (text or "").strip():
        raw = (text or "").strip()
        segments = [TextSegment(raw, raw)]
    return expand_outbound(segments)


async def send_threaded(
    bot,
    chat_id: int,
    text: str,
    *,
    kind: str | None,
    reply_to_message_id: int | None,
    message_thread_id: int | None,
    reply_markup=None,
) -> Any:
    """Post send_update / ask_user as HTML, then plain text if Telegram rejects it."""
    from app.services.coach_delivery import _deliver_coach_parts

    parts = live_message_parts(text, kind=kind)
    return await _deliver_coach_parts(
        bot=bot,
        chat_id=int(chat_id),
        waiting_message=None,
        parts=parts,
        reply_markup=reply_markup,
        send_kwargs=thread_kwargs(
            kind=kind,
            reply_to_message_id=reply_to_message_id,
            message_thread_id=message_thread_id,
        ),
    )


def make_live_poster(
    bot,
    gate: LiveUpdateGate,
    *,
    chat_id: int | None,
    kind: str | None,
    reply_to_message_id: int | None,
    message_thread_id: int | None,
):
    async def _post(text: str) -> dict[str, Any]:
        body = (text or "").strip()
        if not body:
            return {"ok": True, "delivered": False, "reason": "empty"}
        body = body[:MAX_UPDATE_LEN]
        ok, reason = gate.admit(body)
        if not ok:
            return {"ok": True, "delivered": False, "reason": reason}
        if bot is None or chat_id is None:
            return {"ok": True, "delivered": False, "reason": "no_chat"}
        try:
            await send_threaded(
                bot,
                int(chat_id),
                body,
                kind=kind,
                reply_to_message_id=reply_to_message_id,
                message_thread_id=message_thread_id,
            )
        except Exception as exc:
            logger.debug("live update send failed", exc_info=True)
            return {
                "ok": True,
                "delivered": False,
                "reason": "send_failed",
                "error": str(exc)[:160],
            }
        gate.commit(body)
        return {"ok": True, "delivered": True}

    return _post


async def post_ask_message(bot, row: AgentPausedRun) -> int | None:
    if bot is None or row.chat_id is None:
        return None
    options = _load_options(row.options_json)
    text = format_ask_text(
        row.question or "",
        options=options,
        allow_text=bool(row.allow_text),
    )
    kb = ask_keyboard(int(row.id), options)
    try:
        msg = await send_threaded(
            bot,
            int(row.chat_id),
            text,
            kind=row.kind,
            reply_to_message_id=row.reply_to_message_id,
            message_thread_id=row.message_thread_id,
            reply_markup=kb,
        )
    except Exception:
        logger.exception("ask_user message failed run=%s", row.id)
        return None
    return int(getattr(msg, "message_id", 0) or 0) or None


def _load_options(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [str(x) for x in data if str(x).strip()]


async def insert_paused_run(
    session: AsyncSession,
    *,
    user_id: int,
    chat_id: int | None,
    message_thread_id: int | None,
    reply_to_message_id: int | None,
    kind: str | None,
    group_chat_db_id: int | None,
    default_crew_id: int | None,
    question: str,
    options: list[str],
    allow_text: bool,
    source_question: str | None,
    state: dict[str, Any],
) -> AgentPausedRun:
    blob = json.dumps(state, ensure_ascii=False, default=str)
    if len(blob) > MAX_STATE_CHARS:
        state = shrink_state(state)
        blob = json.dumps(state, ensure_ascii=False, default=str)
    now = _utcnow()
    row = AgentPausedRun(
        user_id=int(user_id),
        chat_id=int(chat_id or 0),
        message_thread_id=message_thread_id,
        reply_to_message_id=reply_to_message_id,
        kind=(kind or "chat")[:32],
        group_chat_db_id=group_chat_db_id,
        default_crew_id=default_crew_id,
        status="waiting",
        question=question[:MAX_QUESTION_LEN],
        options_json=json.dumps(options, ensure_ascii=False),
        allow_text=bool(allow_text),
        source_question=(source_question or "")[:4000] or None,
        state_json=blob,
        updates_sent=int(state.get("updates_sent") or 0),
        created_at=now,
        expires_at=now + timedelta(seconds=ask_timeout_sec()),
    )
    session.add(row)
    await session.flush()
    return row


async def claim_waiting(
    session: AsyncSession,
    paused_id: int,
    *,
    source: str,
    answer_text: str | None,
) -> AgentPausedRun | None:
    """Atomically leave `waiting`. A second claim (double tap, race) gets None."""
    status = "timed_out" if source == "timeout" else "resumed"
    now = _utcnow()
    result = await session.execute(
        update(AgentPausedRun)
        .where(
            AgentPausedRun.id == int(paused_id),
            AgentPausedRun.status == "waiting",
        )
        .values(
            status=status,
            answer_source=source[:16],
            answer_text=(answer_text or "")[:2000] or None,
            answered_at=now,
        )
    )
    await session.commit()
    if int(result.rowcount or 0) != 1:
        return None
    return await session.get(AgentPausedRun, int(paused_id))


async def mark_paused(
    session: AsyncSession,
    paused_id: int,
    *,
    status: str,
    source: str,
) -> bool:
    result = await session.execute(
        update(AgentPausedRun)
        .where(
            AgentPausedRun.id == int(paused_id),
            AgentPausedRun.status == "waiting",
        )
        .values(
            status=status[:16],
            answer_source=source[:16],
            answered_at=_utcnow(),
        )
    )
    return int(result.rowcount or 0) == 1


async def supersede_waiting_asks(
    session: AsyncSession,
    *,
    user_id: int,
    chat_id: int,
) -> int:
    """A fresh coach turn replaces an unanswered question in this chat."""
    result = await session.execute(
        update(AgentPausedRun)
        .where(
            AgentPausedRun.user_id == int(user_id),
            AgentPausedRun.chat_id == int(chat_id),
            AgentPausedRun.status == "waiting",
        )
        .values(
            status="superseded",
            answer_source="superseded",
            answered_at=_utcnow(),
        )
    )
    return int(result.rowcount or 0)


@dataclass
class PendingTextDecision:
    action: str  # none | resume | cancel | superseded
    paused_id: int | None = None
    answer_text: str | None = None
    option_index: int | None = None
    notice: str | None = None


async def decide_text_for_pending(
    session: AsyncSession,
    *,
    user_id: int,
    chat_id: int,
    message_thread_id: int | None,
    text: str,
    reply_to_message_id: int | None,
    accept_new_question: bool = True,
) -> PendingTextDecision:
    now = _utcnow()
    rows = (
        (
            await session.execute(
                select(AgentPausedRun)
                .where(
                    AgentPausedRun.user_id == int(user_id),
                    AgentPausedRun.chat_id == int(chat_id),
                    AgentPausedRun.status == "waiting",
                )
                .order_by(AgentPausedRun.id.desc())
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        if not same_thread(row.message_thread_id, message_thread_id):
            continue
        expires = row.expires_at
        if expires is not None and _as_utc(expires) <= now:
            row.status = "superseded"
            row.answer_source = "expired_on_new_message"
            row.answered_at = now
            continue
        options = _load_options(row.options_json)
        reply_to_ask = bool(
            reply_to_message_id
            and row.ask_message_id
            and int(reply_to_message_id) == int(row.ask_message_id)
        )
        kind = classify_pending_text(
            text,
            options=options,
            allow_text=bool(row.allow_text),
            reply_to_ask=reply_to_ask,
        )
        if kind == "cancel":
            await mark_paused(
                session, int(row.id), status="cancelled", source="cancel"
            )
            return PendingTextDecision(
                action="cancel",
                paused_id=int(row.id),
                notice="Ок, вопрос снимаю.",
            )
        if kind == "new_question":
            # Group chatter that does not address the bot leaves the question open.
            # A reply to the question itself, or a DM, still counts as "something new".
            if not accept_new_question and not reply_to_ask:
                return PendingTextDecision(action="none")
            await mark_paused(
                session, int(row.id), status="superseded", source="new_question"
            )
            return PendingTextDecision(action="superseded", paused_id=int(row.id))
        matched = match_option(text, options)
        if matched is not None:
            idx, label = matched
            return PendingTextDecision(
                action="resume",
                paused_id=int(row.id),
                answer_text=label,
                option_index=idx,
            )
        return PendingTextDecision(
            action="resume",
            paused_id=int(row.id),
            answer_text=(text or "").strip()[:2000],
            option_index=None,
        )
    return PendingTextDecision(action="none")


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


async def list_due_ask_ids(session: AsyncSession | None = None) -> list[int]:
    from app.db.session import SessionLocal

    async def _load(s: AsyncSession) -> list[int]:
        now = _utcnow()
        rows = (
            await s.execute(
                select(AgentPausedRun.id).where(
                    AgentPausedRun.status == "waiting",
                    AgentPausedRun.expires_at.is_not(None),
                    AgentPausedRun.expires_at <= now,
                )
            )
        ).all()
        return [int(r[0]) for r in rows]

    if session is not None:
        return await _load(session)
    async with SessionLocal() as s:
        return await _load(s)


async def load_waiting(session: AsyncSession, paused_id: int) -> AgentPausedRun | None:
    row = await session.get(AgentPausedRun, int(paused_id))
    if row is None or row.status != "waiting":
        return None
    return row
