"""Admin helpers for agent_runs traces."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AgentRun

_TG_LIMIT = 3500


async def list_agent_runs(
    session: AsyncSession, *, offset: int = 0, limit: int = 15
) -> tuple[list[AgentRun], int]:
    total = int(
        (
            await session.execute(select(func.count()).select_from(AgentRun))
        ).scalar_one()
        or 0
    )
    rows = list(
        (
            await session.execute(
                select(AgentRun)
                .order_by(AgentRun.id.desc())
                .offset(max(0, offset))
                .limit(max(1, min(limit, 50)))
            )
        )
        .scalars()
        .all()
    )
    return rows, total


async def get_agent_run(session: AsyncSession, run_id: int) -> AgentRun | None:
    return await session.get(AgentRun, run_id)


def format_agent_run_card(row: AgentRun, feedback: list[Any] | None = None) -> str:
    from app import ui_copy as ui

    steps: list[dict[str, Any]] = []
    try:
        steps = json.loads(row.steps_json or "[]")
    except json.JSONDecodeError:
        steps = []
    actions: list[str] = []
    try:
        actions = json.loads(row.actions_json or "[]")
    except json.JSONDecodeError:
        actions = []

    lines = [
        f"<b>Agent run #{row.id}</b>",
        f"user: {ui.esc(row.user_label or row.user_id or '?')} · {ui.esc(row.kind or '?')}",
        f"status: {ui.esc(row.status)}"
        + (f" · draft={row.submitted_draft_id}" if row.submitted_draft_id else ""),
        f"ctx: {row.ctx_chars if row.ctx_chars is not None else '?'} chars · "
        f"{(row.elapsed_ms or 0) / 1000:.1f} s",
        f"tokens: {int(getattr(row, 'prompt_tokens', 0) or 0)} in + "
        f"{int(getattr(row, 'output_tokens', 0) or 0)} out"
        + (
            f" · finish {ui.esc(row.finish_reason)}"
            if getattr(row, "finish_reason", None)
            else ""
        ),
        "",
        f"<b>Q:</b> {ui.esc((row.question or '')[:240])}",
    ]
    if row.error:
        lines.append(f"<b>err:</b> {ui.esc(row.error[:200])}")
    if actions:
        lines.append("")
        lines.append("<b>actions</b>")
        for a in actions[:12]:
            lines.append(f"· {ui.esc(str(a)[:100])}")
        if len(actions) > 12:
            lines.append(f"<i>…ещё {len(actions) - 12}</i>")
    if steps:
        lines.append("")
        lines.append(f"<b>tools</b> ({len(steps)})")
        for s in steps[:15]:
            name = s.get("name") or "?"
            ok = "✓" if s.get("ok") else "✗"
            err = s.get("error")
            args = s.get("args") or {}
            arg_s = ", ".join(f"{k}={v}" for k, v in list(args.items())[:3])
            line = f"{ok} {ui.esc(str(name))}"
            if arg_s:
                line += f"({ui.esc(arg_s[:80])})"
            if err:
                line += f" — {ui.esc(str(err)[:60])}"
            lines.append(line)
        if len(steps) > 15:
            lines.append(f"<i>…ещё {len(steps) - 15} tools</i>")
    if feedback:
        lines.append("")
        lines.append(f"<b>feedback</b> ({len(feedback)})")
        from app.services.agent.self_feedback import format_feedback_item_line

        for item in feedback[:8]:
            lines.append(format_feedback_item_line(item))
        if len(feedback) > 8:
            lines.append(f"<i>…ещё {len(feedback) - 8} — в «Заметки агента»</i>")
    if row.final_text:
        lines.extend(["", f"<b>reply:</b> {ui.esc(row.final_text[:400])}"])
    text = "\n".join(lines)
    if len(text) > _TG_LIMIT:
        text = text[: _TG_LIMIT - 20].rstrip() + "\n…\n<i>обрезано</i>"
    return text
