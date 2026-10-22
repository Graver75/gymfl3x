"""AI-suggested inline buttons for agent chat replies (GF_BTNS protocol)."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AgentQuickReply
from app.ui_buttons import btn

logger = logging.getLogger("gymflex.agent.btns")

_GF_BTNS_RE = re.compile(
    r"(?im)^[ \t]*GF_BTNS:\s*(\[.*\])\s*$"
)
_GF_BTNS_ANYWHERE = re.compile(
    r"(?is)\bGF_BTNS:\s*(\[[\s\S]*?\])"
)

MAX_BTNS = 3
MAX_BTNS_ADMIN = 9
LABEL_MAX = 48
QUESTION_MAX = 200

GF_BTNS_PROMPT = """
## Кнопки быстрого ответа (GF_BTNS)
Когда логично предложить 1–3 следующих шага — добавь в КОНЕЦ ответа одну строку:
GF_BTNS: [{"t":"Короткий текст на кнопке","q":"что уйдёт в чат как сообщение юзера"}]
Правила:
- t ≤ 40 символов, q ≤ 180, на русском.
- Только безопасные продолжения диалога (подтвердить правку, спросить статус,
  прогресс, уточнить день/упражнение). Не выдумывай callback/tools в q.
- Если нечего предложить — НЕ пиши GF_BTNS.
- Строку GF_BTNS пользователь не увидит.
Примеры:
GF_BTNS: [{"t":"Давай так","q":"давай так"},{"t":"Без махов","q":"а без махов можно?"}]
GF_BTNS: [{"t":"Суперсет бабочка+обабочка","q":"сделай бабочку и обабочку суперсетом"}]
GF_BTNS: [{"t":"Прогресс в жиме","q":"какой у меня прогресс в жиме?"}]
""".strip()


def parse_gf_btns(
    text: str | None, *, max_btns: int | None = None
) -> tuple[str, list[dict[str, str]]]:
    """Strip GF_BTNS line; return (clean_text, [{t,q}, ...])."""
    cap = max_btns if max_btns is not None else MAX_BTNS
    raw = text or ""
    buttons: list[dict[str, str]] = []
    m = _GF_BTNS_RE.search(raw)
    if not m:
        m = _GF_BTNS_ANYWHERE.search(raw)
    if m:
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            data = None
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                label = str(item.get("t") or item.get("label") or "").strip()
                question = str(item.get("q") or item.get("question") or "").strip()
                if len(label) < 1 or len(question) < 1:
                    continue
                buttons.append(
                    {
                        "t": label[:LABEL_MAX],
                        "q": question[:QUESTION_MAX],
                    }
                )
                if len(buttons) >= cap:
                    break
        raw = raw[: m.start()] + raw[m.end() :]
    raw = re.sub(r"(?im)^[ \t]*GF_BTNS:.*$", "", raw)
    raw = re.sub(r"\n{3,}", "\n\n", raw).strip()
    return raw, buttons


def heuristic_buttons(
    *,
    reply_text: str,
    question: str | None,
    has_submitted_draft: bool,
    vote_enabled: bool = False,
) -> list[dict[str, str]]:
    """Fallback when model forgot GF_BTNS."""
    if has_submitted_draft:
        return []
    low = (reply_text or "").lower()
    q = (question or "").lower()
    out: list[dict[str, str]] = []
    suggest = any(
        w in low
        for w in (
            "предлагаю",
            "можно замен",
            "вместо",
            "имеет смысл",
            "я бы ",
            "стоит ",
        )
    )
    if suggest or _editish(q):
        out.append({"t": "Давай так", "q": "давай так"})
    if vote_enabled and ("голосован" in low or "голосован" in q):
        out.append({"t": "Кто не голоснул?", "q": "кто ещё не проголосовал?"})
    if "прогресс" in low or "прогресс" in q or "жим" in q:
        out.append({"t": "Мой прогресс", "q": "какой у меня прогресс за месяц?"})
    # dedupe by q
    seen: set[str] = set()
    uniq: list[dict[str, str]] = []
    for b in out:
        if b["q"] in seen:
            continue
        seen.add(b["q"])
        uniq.append(b)
    return uniq[:MAX_BTNS]


def drop_vote_buttons(buttons: list[dict[str, str]]) -> list[dict[str, str]]:
    return [
        b
        for b in buttons
        if "голос" not in (b.get("t") or "").lower()
        and "голос" not in (b.get("q") or "").lower()
    ]


def _editish(q: str) -> bool:
    return any(
        w in q
        for w in ("замен", "добав", "убер", "помен", "состав", "сделай программ")
    )


async def store_quick_replies(
    session: AsyncSession,
    *,
    user_id: int,
    chat_id: int,
    buttons: list[dict[str, str]],
    kind: str = "chat",
    group_chat_db_id: int | None = None,
    crew_id: int | None = None,
    max_btns: int | None = None,
) -> list[AgentQuickReply]:
    # Drop old unused buttons for this user (keep table small)
    await session.execute(
        delete(AgentQuickReply).where(AgentQuickReply.user_id == user_id)
    )
    cap = max_btns if max_btns is not None else (
        MAX_BTNS_ADMIN if (kind or "") == "chat_admin" else MAX_BTNS
    )
    rows: list[AgentQuickReply] = []
    now = datetime.now(timezone.utc)
    for b in buttons[:cap]:
        row = AgentQuickReply(
            user_id=user_id,
            chat_id=chat_id,
            label=b["t"][:LABEL_MAX],
            question=b["q"][:QUESTION_MAX],
            kind=(kind or "chat")[:16],
            group_chat_db_id=group_chat_db_id,
            crew_id=crew_id,
            created_at=now,
        )
        session.add(row)
        rows.append(row)
    await session.flush()
    return rows


def quick_replies_kb(
    rows: list[AgentQuickReply], *, per_row: int = 1
) -> InlineKeyboardMarkup | None:
    if not rows:
        return None
    per_row = max(1, min(int(per_row), 3))
    keyboard: list[list] = []
    row_btns: list = []
    for row in rows:
        row_btns.append(btn(row.label[:LABEL_MAX], f"ag:qb:{row.id}"))
        if len(row_btns) >= per_row:
            keyboard.append(row_btns)
            row_btns = []
    if row_btns:
        keyboard.append(row_btns)
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def quick_reply_rows(
    rows: list[AgentQuickReply], *, per_row: int = 2
) -> list[list]:
    """Button rows only (for merging into a larger admin keyboard)."""
    kb = quick_replies_kb(rows, per_row=per_row)
    if kb is None:
        return []
    return list(kb.inline_keyboard)


async def get_quick_reply(
    session: AsyncSession, btn_id: int
) -> AgentQuickReply | None:
    return await session.get(AgentQuickReply, btn_id)
