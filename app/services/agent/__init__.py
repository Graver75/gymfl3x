"""AI agent tools for program editing via coach chat."""

from __future__ import annotations

from typing import TYPE_CHECKING

__all__ = ["AgentTurnResult", "run_agent_turn"]


def __getattr__(name: str):
    if name in {"AgentTurnResult", "run_agent_turn"}:
        from app.services.agent.loop import AgentTurnResult, run_agent_turn

        return {"AgentTurnResult": AgentTurnResult, "run_agent_turn": run_agent_turn}[name]
    raise AttributeError(name)


if TYPE_CHECKING:
    from app.services.agent.loop import AgentTurnResult, run_agent_turn
