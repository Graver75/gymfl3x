"""chat_group athlete JSON helpers.

Group chats keep the full crew in context — trimming caused the model to invent
«остальных нет в данных» when only a 3-person sample was visible.
"""

from __future__ import annotations

import re
from typing import Any


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("ё", "е").lower()).strip()


def _mentioned(question: str, name: str) -> bool:
    """Used by slim_context to expand detail for named athletes."""
    first = _norm(name).split(" ")[0]
    if len(first) < 2:
        return False
    stem = first[:-1] if len(first) > 3 else first
    return bool(re.search(rf"\b{re.escape(stem)}\w*", _norm(question)))


def trim_chat_group_payload(
    payload: dict[str, Any],
    *,
    question: str = "",
    max_athletes: int = 0,
) -> dict[str, Any]:
    """No-op: always return all athletes (speaker flag still set upstream)."""
    if not isinstance(payload, dict):
        return payload
    athletes = list(payload.get("athletes") or [])
    out = dict(payload)
    out["athletes"] = athletes
    out["_athletes_trimmed"] = False
    out["_athletes_total"] = len(athletes)
    return out
