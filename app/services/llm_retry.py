"""Retry policy for empty or length-cut LLM replies."""

from __future__ import annotations

from typing import Any

_LENGTH_REASONS = {
    "length",
    "max_tokens",
    "max_output_tokens",
    "maxoutputtokens",
}


def agent_max_tokens(kind: str | None) -> int:
    """Output cap for the coach agent loop."""
    if kind == "chat_group":
        return 3072
    return 2048


def is_length_cut(
    finish_reason: str | None,
    output_tokens: int | None = None,
    max_tokens: int | None = None,
) -> bool:
    fr = (finish_reason or "").strip().lower()
    if fr in _LENGTH_REASONS:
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
    """True when the model returned nothing usable because of an empty or truncated reply."""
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
