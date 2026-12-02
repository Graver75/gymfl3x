"""Согласие на обработку персональных данных (152-ФЗ).

Согласие хранится по telegram_id в отдельной таблице pd_consents, чтобы
до согласия не нужно было создавать строку users (никаких ПДн до «Согласен»).
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

from app.db.models import PdConsent
from app.db.session import SessionLocal

# Bump when the text of the documents changes materially → everyone is asked again.
CONSENT_VERSION = "1.0"

LEGAL_DIR = Path(__file__).resolve().parent.parent / "legal"
DOC_POLICY = LEGAL_DIR / "privacy_policy.md"
DOC_CONSENT = LEGAL_DIR / "pd_consent.md"

CB_YES = "pd:yes"
CB_NO = "pd:no"
CB_DOC_POLICY = "pd:doc:policy"
CB_DOC_CONSENT = "pd:doc:consent"
CB_REVOKE = "pd:revoke"
CB_REVOKE_OK = "pd:revoke:ok"
CB_REVOKE_CANCEL = "pd:revoke:cancel"

CONSENT_TEXT = (
    "🔒 <b>Согласие на обработку персональных данных</b>\n\n"
    "Чтобы бот работал, ему нужно хранить твои данные:\n"
    "• имя/ник и Telegram ID;\n"
    "• возраст, пол, вес, рост, стаж;\n"
    "• тренировки, программы, сообщения тренеру, фото, если ты их пришлёшь.\n\n"
    "<b>Важно:</b> вес, рост и заметки о травмах/самочувствии могут относиться "
    "к данным о здоровье — это специальная категория ПДн (ст. 10 152-ФЗ). "
    "Нажимая «Согласен», ты даёшь на их обработку отдельное явное согласие.\n\n"
    "<b>Зачем:</b> вести логи тренировок, подбирать веса и программу, "
    "ИИ-разборы, общие сводки в чате тусовки (если ты в ней).\n"
    "<b>Где:</b> на сервере в России.\n"
    "<b>Сколько:</b> пока пользуешься ботом и до 30 дней после отзыва согласия.\n"
    "<b>Отозвать:</b> в любой момент — /privacy.\n\n"
    "Полный текст — кнопки ниже. Без согласия бот не сможет сохранять данные."
)

DECLINED_TEXT = (
    "Понял, без согласия я ничего о тебе не сохраняю и работать не смогу — "
    "логи и программа требуют хранить данные.\n\n"
    "Передумаешь — нажми «Согласен» выше или отправь /privacy."
)

ACCEPTED_TEXT = "✅ Спасибо, согласие сохранено. Отозвать можно в /privacy."

_cache: dict[int, bool] = {}


def consent_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📄 Политика", callback_data=CB_DOC_POLICY),
                InlineKeyboardButton(text="📄 Текст согласия", callback_data=CB_DOC_CONSENT),
            ],
            [
                InlineKeyboardButton(text="✅ Согласен", callback_data=CB_YES),
                InlineKeyboardButton(text="❌ Не согласен", callback_data=CB_NO),
            ],
        ]
    )


def privacy_kb(active: bool) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="📄 Политика", callback_data=CB_DOC_POLICY),
            InlineKeyboardButton(text="📄 Текст согласия", callback_data=CB_DOC_CONSENT),
        ]
    ]
    if active:
        rows.append([InlineKeyboardButton(text="🚫 Отозвать согласие", callback_data=CB_REVOKE)])
    else:
        rows.append([InlineKeyboardButton(text="✅ Согласен", callback_data=CB_YES)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def revoke_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Да, отозвать", callback_data=CB_REVOKE_OK),
                InlineKeyboardButton(text="Отмена", callback_data=CB_REVOKE_CANCEL),
            ]
        ]
    )


async def _active_row(session, telegram_id: int) -> PdConsent | None:
    res = await session.execute(
        select(PdConsent)
        .where(
            PdConsent.telegram_id == telegram_id,
            PdConsent.version == CONSENT_VERSION,
            PdConsent.revoked_at.is_(None),
        )
        .order_by(PdConsent.id.desc())
        .limit(1)
    )
    return res.scalar_one_or_none()


async def has_consent(telegram_id: int) -> bool:
    if _cache.get(telegram_id):
        return True
    async with SessionLocal() as session:
        ok = await _active_row(session, telegram_id) is not None
    if ok:
        _cache[telegram_id] = True
    return ok


async def record_consent(telegram_id: int, source: str = "bot") -> None:
    async with SessionLocal() as session:
        if await _active_row(session, telegram_id) is None:
            session.add(
                PdConsent(
                    telegram_id=telegram_id,
                    version=CONSENT_VERSION,
                    accepted_at=datetime.now(timezone.utc),
                    source=source[:32],
                )
            )
            await session.commit()
    _cache[telegram_id] = True


async def revoke_consent(telegram_id: int) -> int:
    """Mark all active consents of this user revoked. Returns rows touched."""
    _cache.pop(telegram_id, None)
    async with SessionLocal() as session:
        res = await session.execute(
            select(PdConsent).where(
                PdConsent.telegram_id == telegram_id, PdConsent.revoked_at.is_(None)
            )
        )
        rows = list(res.scalars())
        now = datetime.now(timezone.utc)
        for r in rows:
            r.revoked_at = now
        await session.commit()
    return len(rows)


def read_doc(path: Path) -> bytes:
    return path.read_bytes()
