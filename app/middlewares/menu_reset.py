"""Clear FSM when user presses a main reply-menu button."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, TelegramObject

from app import ui_copy as ui

MAIN_MENU_TEXTS = frozenset(
    {
        ui.BTN_WORKOUT,
        ui.BTN_TODAY,
        ui.BTN_HISTORY,
        ui.BTN_PROGRAM,
        ui.BTN_PROFILE,
        ui.BTN_COACH,
        ui.BTN_TENNIS,
        ui.BTN_ADMIN,
        ui.BTN_ADM_CHAT_MENU,
        ui.BTN_SETTINGS,
    }
)


class ClearStateOnMenuMiddleware(BaseMiddleware):
    """Menu buttons always win over a stuck mid-flow FSM state.

    Must be registered as *outer* message middleware so FSM is cleared
    before handler filters run. As inner middleware, state-bound chat
    handlers still matched and swallowed «Админка» (first press no-op).

    Exception: onboarding — clearing would drop answers mid-flow and leave
    the user with onboarding_done=False and empty FSM (common «ошибка»).
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and (event.text or "") in MAIN_MENU_TEXTS:
            state: FSMContext | None = data.get("state")
            if state is not None:
                cur = await state.get_state()
                if cur and str(cur).startswith("OnboardingSG:"):
                    return await handler(event, data)
                await state.clear()
                if event.chat is not None and event.from_user is not None:
                    from app.services.live_timers import cancel as cancel_live

                    await cancel_live(event.chat.id, event.from_user.id)
        return await handler(event, data)
