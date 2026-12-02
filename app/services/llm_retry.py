"""Retry policy, output caps, and length-cut continuation for coach replies.

Thinking tokens on Tokenn gemini-3.7-flash count toward completion_tokens.
Chat and group chat use a larger cap, and a length cut that already has
text is continued instead of delivered as-is. An empty cut is retried
once via should_retry_empty_or_length.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger("gymflex.llm_retry")

# At least the nn_client chat cap (3072). Room for visible text after thinking.
AGENT_CHAT_MAX_TOKENS = 8192
AGENT_DEFAULT_MAX_TOKENS = 2048

# Above 2000 tokens the provider timeout is already at least 120s.
# 8192 needs more headroom (thinking + a long completion).
TIMEOUT_ABOVE_2000_SEC = 120.0
TIMEOUT_AT_8192_SEC = 180.0

_CHAT_KINDS = frozenset({"chat", "chat_group", "chat_admin", "chat_agent"})

_LENGTH_REASONS = frozenset(
    {
        "length",
        "max_tokens",
        "max_tokens_reached",
        "max_output_tokens",
        "maxoutputtokens",
    }
)

CONTINUE_USER_PROMPT = (
    "продолжи ровно с места обрыва, не повторяя уже написанное"
)
MAX_LENGTH_CONTINUATIONS = 2
TRIMMED_NOTE = "… Ответ обрезан по лимиту длины."

# Longest repeated tail we will strip when a continuation echoes the cut.
_OVERLAP_MAX = 400
_OVERLAP_MIN = 16


def agent_max_tokens(kind: str | None) -> int:
    """Completion cap for one agent-loop call.

    ``chat`` and ``chat_group`` (and the other chat kinds that share this
    loop) use 8192 so the visible reply can outgrow thinking tokens.
    """
    k = (kind or "").strip().lower()
    if k in _CHAT_KINDS:
        return AGENT_CHAT_MAX_TOKENS
    return AGENT_DEFAULT_MAX_TOKENS


def completion_timeout_sec(
    max_tokens: int | None,
    base: float,
    *,
    has_image: bool = False,
) -> float:
    """Scale the HTTP timeout with the completion cap.

    Tokens above 2000 keep the existing 120s floor. 8192 raises it to 180s.
    A caller-supplied base that is already higher is left alone.
    """
    tokens = int(max_tokens or 0)
    floor = float(base or 0)
    if tokens >= AGENT_CHAT_MAX_TOKENS:
        return max(floor, TIMEOUT_AT_8192_SEC)
    if tokens > 2000 or has_image:
        return max(floor, TIMEOUT_ABOVE_2000_SEC)
    return floor


def is_length_finish(finish_reason: str | None) -> bool:
    return (finish_reason or "").strip().lower() in _LENGTH_REASONS


def is_length_cut(
    finish_reason: str | None,
    output_tokens: int | None = None,
    max_tokens: int | None = None,
) -> bool:
    """True for a length finish, or when usage sits on the completion cap."""
    if is_length_finish(finish_reason):
        return True
    if max_tokens and output_tokens and int(output_tokens) >= max(1, int(max_tokens) - 32):
        return True
    return False


def should_retry_empty_or_length(
    *,
    status: str | None = None,
    error: str | None = None,
    finish_reason: str | None = None,
    text: str | None = None,
    tool_calls: list[Any] | None = None,
    output_tokens: int | None = None,
    max_tokens: int | None = None,
) -> bool:
    """True when the model returned nothing usable because of an empty or truncated reply.

    A length cut that already has text is not retried from scratch.
    :func:`should_continue_length_cut` continues that reply.
    """
    err = (error or "").lower()
    if "empty choices" in err:
        return True
    has_text = bool((text or "").strip())
    has_tools = bool(tool_calls)
    if is_length_cut(finish_reason, output_tokens, max_tokens) and not has_text and not has_tools:
        return True
    if status == "error" and not has_text and not has_tools and is_length_cut(
        finish_reason, output_tokens, max_tokens
    ):
        return True
    return False


def should_continue_length_cut(
    *,
    finish_reason: str | None,
    text: str | None,
    tool_calls: Any,
) -> bool:
    """True when a length cut already has visible text and no tool calls.

    Tool calls are executed. An empty length cut is an empty retry, not a
    continuation.
    """
    if tool_calls:
        return False
    if not (text or "").strip():
        return False
    return is_length_finish(finish_reason)


def log_length_cut(
    log: logging.Logger,
    *,
    finish_reason: str | None,
    output_tokens: int | None,
    max_tokens: int | None,
    text: str | None,
) -> None:
    log.warning(
        "coach reply cut by length finish_reason=%s output_tokens=%s "
        "max_tokens=%s text_len=%s",
        (finish_reason or "").strip() or "?",
        int(output_tokens or 0),
        int(max_tokens or 0),
        len(text or ""),
    )


def _is_word_char(ch: str) -> bool:
    return bool(ch) and ch.isalnum()


def _drop_repeated_prefix(prev: str, nxt: str) -> str:
    """Drop a continuation prefix that repeats the tail already written."""
    if not prev or not nxt:
        return nxt
    if nxt.startswith(prev):
        return nxt[len(prev) :]
    limit = min(len(prev), len(nxt), _OVERLAP_MAX)
    for n in range(limit, _OVERLAP_MIN - 1, -1):
        if prev.endswith(nxt[:n]):
            return nxt[n:]
    return nxt


def join_length_parts(left: str, right: str) -> str:
    """Join a cut reply and its continuation, including a mid-word cut.

    No extra space when both edges are letters or digits (``гипер`` +
    ``трофия``). Whitespace at the cut collapses to one space, and a line
    break stays a line break. Sentence punctuation gains a space before the
    next word.
    """
    right = _drop_repeated_prefix(left or "", right or "")
    if not right:
        return left or ""
    if not left:
        return right
    if left[-1].isspace() or right[0].isspace():
        if left.endswith("\n") or right.startswith("\n"):
            return left.rstrip() + "\n" + right.lstrip()
        return left.rstrip() + " " + right.lstrip()
    if _is_word_char(left[-1]) and _is_word_char(right[0]):
        return left + right
    if left[-1] in ".!?,:;…" and (_is_word_char(right[0]) or right[0] in "\"'«("):
        return left + " " + right
    return left + right


def append_trimmed_note(text: str) -> str:
    body = (text or "").rstrip()
    if TRIMMED_NOTE in body:
        return body
    if not body:
        return TRIMMED_NOTE
    return f"{body}\n\n{TRIMMED_NOTE}"


async def continue_length_cut(
    initial_text: str,
    fetch_next: Callable[[str], Awaitable[Any]],
    *,
    max_tokens: int | None = None,
    log: logging.Logger | None = None,
) -> str:
    """Append up to two continuations. If the reply is still cut, note it.

    ``fetch_next`` receives the text assembled so far and returns a provider
    result (``status``, ``text``, ``finish_reason``, ``output_tokens``,
    ``tool_calls``).
    """
    joined = initial_text or ""
    still_cut = True
    sink = log or logger
    for _ in range(MAX_LENGTH_CONTINUATIONS):
        try:
            result = await fetch_next(joined)
        except Exception:
            sink.warning("length continuation failed", exc_info=True)
            break
        if result is None or getattr(result, "status", None) != "ok":
            break
        raw_piece = getattr(result, "text", None) or ""
        calls = getattr(result, "tool_calls", None) or []
        finish = getattr(result, "finish_reason", None)
        if raw_piece.strip():
            joined = join_length_parts(joined, raw_piece)
        length = is_length_finish(finish)
        if length:
            log_length_cut(
                sink,
                finish_reason=finish,
                output_tokens=getattr(result, "output_tokens", 0),
                max_tokens=max_tokens,
                text=raw_piece,
            )
        if calls or not (length and raw_piece.strip()):
            still_cut = bool(length) and not calls
            break
        still_cut = True
    if still_cut:
        joined = append_trimmed_note(joined)
    return joined
