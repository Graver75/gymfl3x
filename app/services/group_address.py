"""Detect whether a group message is addressed to the bot."""

from __future__ import annotations

import re

from aiogram.types import Message


def _entity_type_str(etype: object) -> str:
    if etype is None:
        return ""
    if hasattr(etype, "value"):
        return str(getattr(etype, "value") or "")
    s = str(etype)
    # "MessageEntityType.MENTION" → "mention"
    if "." in s:
        s = s.rsplit(".", 1)[-1]
    return s.lower()


def _utf16_slice(text: str, offset: int, length: int) -> str:
    """Telegram entity offsets are UTF-16 code units, not Python chars."""
    if offset < 0 or length <= 0:
        return ""
    encoded = text.encode("utf-16-le")
    start = offset * 2
    end = (offset + length) * 2
    if start >= len(encoded):
        return ""
    return encoded[start:end].decode("utf-16-le", errors="replace")


def _mention_token_in_text(text: str, username: str) -> bool:
    """True if @username appears as a whole token (case-insensitive)."""
    uname = (username or "").lstrip("@").lower()
    if not uname or not text:
        return False
    # Telegram usernames: Latin letters, digits, underscore
    pattern = re.compile(rf"(?<![A-Za-z0-9_])@{re.escape(uname)}(?![A-Za-z0-9_])", re.I)
    return pattern.search(text) is not None


def message_mentions_bot(
    message: Message,
    *,
    bot_id: int,
    bot_username: str | None,
) -> bool:
    """True if the text @-mentions the bot. A reply alone does not count."""
    text = message.text or message.caption or ""
    entities = list(message.entities or ()) + list(message.caption_entities or ())
    uname = (bot_username or "").lstrip("@").lower()

    for ent in entities:
        etype_s = _entity_type_str(getattr(ent, "type", None))
        if etype_s in {"text_mention", "textmention"}:
            u = getattr(ent, "user", None)
            if u is not None and int(u.id) == int(bot_id):
                return True
        elif etype_s == "mention" and uname:
            mention = ""
            try:
                mention = ent.extract_from(text)
            except Exception:
                mention = ""
            if not mention:
                start = int(getattr(ent, "offset", 0) or 0)
                length = int(getattr(ent, "length", 0) or 0)
                mention = _utf16_slice(text, start, length)
            if mention.lstrip("@").lower() == uname:
                return True

    # Fallback: plain @username in text (entities sometimes missing / mis-sliced)
    if uname and _mention_token_in_text(text, uname):
        return True
    return False


def message_addresses_bot(
    message: Message,
    *,
    bot_id: int,
    bot_username: str | None,
) -> bool:
    """True if the message is a reply to the bot or @mentions the bot."""
    reply = message.reply_to_message
    if reply is not None and reply.from_user is not None:
        if int(reply.from_user.id) == int(bot_id):
            return True
    return message_mentions_bot(message, bot_id=bot_id, bot_username=bot_username)


def strip_bot_mention(text: str, bot_username: str | None) -> str:
    """Remove @botusername tokens so the question is clean."""
    raw = (text or "").strip()
    if not bot_username:
        return raw
    uname = bot_username.lstrip("@")
    # Leading mention first (common case)
    prefix = f"@{uname}"
    if raw.lower().startswith(prefix.lower()):
        raw = raw[len(prefix) :].lstrip(" \t,:;-")
    # Any remaining @bot tokens (middle of sentence)
    pattern = re.compile(rf"(?<![A-Za-z0-9_])@{re.escape(uname)}(?![A-Za-z0-9_])", re.I)
    cleaned = pattern.sub(" ", raw)
    return re.sub(r"\s+", " ", cleaned).strip(" \t,:;-")
