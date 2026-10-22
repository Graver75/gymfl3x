"""Textual GF_ACTION protocol (fallback when native tools unavailable)."""

from __future__ import annotations

import json
import re
from typing import Any

_GF_ACTION_RE = re.compile(
    r"(?im)^[ \t]*GF_ACTION:\s*(.+?)\s*$",
)


def parse_gf_actions(text: str | None) -> tuple[str, list[dict[str, Any]]]:
    """Strip GF_ACTION lines from reply. Returns (clean_text, actions).

    Each action: {"name": str, "args": dict}.
    """
    if not text:
        return "", []
    lines_out: list[str] = []
    actions: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        m = _GF_ACTION_RE.match(line)
        if not m and not re.match(r"(?i)^GF_ACTION:\s*", stripped):
            lines_out.append(line)
            continue
        raw = m.group(1).strip() if m else stripped.split(":", 1)[-1].strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            # try to find JSON object in the line
            brace = raw.find("{")
            if brace >= 0:
                try:
                    data = json.loads(raw[brace:])
                except json.JSONDecodeError:
                    continue
            else:
                continue
        if not isinstance(data, dict):
            continue
        name = str(data.get("name") or data.get("tool") or "").strip()
        if not name:
            continue
        args = data.get("args") if isinstance(data.get("args"), dict) else {}
        if not args:
            # allow flat payload without nested args
            args = {
                k: v
                for k, v in data.items()
                if k not in {"name", "tool", "args"}
            }
        actions.append({"name": name, "args": args})
    clean = "\n".join(lines_out).strip()
    return clean, actions
