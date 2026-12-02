"""Temporary debug footer: which tools the agent called."""

from __future__ import annotations

from typing import Any

from app import ui_copy as ui


def format_agent_tools_footer(tool_trace: list[dict[str, Any]] | None) -> str:
    """Compact HTML blockquote with tool names (+counts). Empty if no tools."""
    if not tool_trace:
        return ""
    order: list[str] = []
    counts: dict[str, int] = {}
    failed: set[str] = set()
    for step in tool_trace:
        if not isinstance(step, dict):
            continue
        name = str(step.get("name") or "").strip()
        if not name or name == "report_friction":
            # Developer-only meta tool. Never list it under the user reply.
            continue
        if name not in counts:
            order.append(name)
            counts[name] = 0
        counts[name] += 1
        if step.get("ok") is False:
            failed.add(name)
    if not order:
        return ""
    bits: list[str] = []
    for name in order:
        bit = f"<code>{ui.esc(name)}</code>"
        n = counts[name]
        if n > 1:
            bit += f"×{n}"
        if name in failed:
            bit += " ✗"
        bits.append(bit)
    return (
        "<blockquote>"
        f"<i>tools</i> · {' · '.join(bits)}"
        "</blockquote>"
    )


def format_agent_tools_footer_plain(tool_trace: list[dict[str, Any]] | None) -> str:
    """Plain-text fallback when HTML parse_mode is off."""
    html = format_agent_tools_footer(tool_trace)
    if not html:
        return ""
    # strip tags for parse_mode=None
    import re

    text = re.sub(r"<[^>]+>", "", html)
    return text.strip()
