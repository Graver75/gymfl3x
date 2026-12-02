"""Agent turn context shared by tool handlers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AgentDraft, User


@dataclass
class AgentContext:
    session: AsyncSession
    user: User
    draft: AgentDraft | None = None
    actions_log: list[str] = field(default_factory=list)
    submitted_draft_id: int | None = None
    # When set (group chat), open_draft/get_program default to this crew.
    default_crew_id: int | None = None
    # Group chat: never create a new solo program — edit the chat's crew.
    forbid_new_program: bool = False
    # If set, only these tool names may run (advice = read-only subset).
    allowed_tools: set[str] | None = None
    # Trace for agent_runs: [{name, args, ok, error?}]
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    # Developer-only self-feedback (never copied into the user reply).
    feedback_items: list[dict[str, Any]] = field(default_factory=list)
    feedback_bounced: bool = False
    prompt_tokens: int = 0
    output_tokens: int = 0
    finish_reason: str | None = None
    # Admin chat: [{t, q}] suggested next buttons from tool payloads.
    followups: list[dict[str, str]] = field(default_factory=list)
    # Sticky panel hint from last admin tool (sessions|votes|crews|…).
    panel: str | None = None
    # Staged admin mutation draft id (apply via inline confirm).
    op_draft_id: int | None = None
    # Optional Telegram bot for admin tools (vote refresh, pings).
    bot: Any | None = None
    # Pre-rendered HTML card (e.g. bot errors) appended in coach_delivery.
    admin_card_html: str | None = None
    # Turn metadata for report_bug / context snapshots.
    kind: str = "chat"
    chat_id: int | None = None
    recent_screen: list[dict[str, Any]] | None = None
    question: str | None = None
    history: list[dict[str, str]] | None = None
    group_chat_db_id: int | None = None
    # async (text) -> {ok, delivered, reason?}; None outside a Telegram turn.
    live_post: Any | None = None
    live_gate: Any | None = None
    # ask_user may pause the run only once per step.
    ask_user_used: bool = False
    # Named program draft bound for this turn (group/DM edit session).
    program_draft_id: int | None = None
    # Plain-text version line appended to the user-facing reply.
    draft_edit_note: str | None = None

    def log(self, summary: str) -> None:
        text = (summary or "").strip()
        if text:
            self.actions_log.append(text[:200])

    def add_followups(self, items: list[dict[str, Any]] | None) -> None:
        """Append unique {t,q} buttons from a tool result (admin tree)."""
        if not items:
            return
        seen = {b.get("q") for b in self.followups if isinstance(b, dict)}
        for item in items:
            if not isinstance(item, dict):
                continue
            label = str(item.get("t") or item.get("label") or "").strip()
            question = str(item.get("q") or item.get("question") or "").strip()
            if len(label) < 1 or len(question) < 1:
                continue
            if question in seen:
                continue
            seen.add(question)
            self.followups.append({"t": label[:48], "q": question[:200]})
            if len(self.followups) >= 12:
                break

    def resolve_crew_id(self, args_crew_id: Any = None) -> int | None:  # noqa: ANN401
        if args_crew_id is not None:
            try:
                return int(args_crew_id)
            except (TypeError, ValueError):
                return None
        if self.default_crew_id is not None:
            return int(self.default_crew_id)
        active = self.user.active_crew_id
        return int(active) if active is not None else None

    async def can_access_crew(self, crew_id: int) -> bool:
        """Membership check; full admin may edit any crew program."""
        if getattr(self.user, "is_admin", False):
            return True
        from app.services.crew import is_member

        return await is_member(self.session, crew_id, self.user.id)
