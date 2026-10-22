"""Tennis 1v1 matches: create, final score, history, stats."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app import ui_copy as ui
from app.db.models import TennisMatchStatus
from app.db.session import SessionLocal
from app.filters import PrivateChat
from app.keyboards import (
    tennis_delete_confirm_kb,
    tennis_history_kb,
    tennis_home_kb,
    tennis_match_kb,
    tennis_pick_user_kb,
    tennis_score_kb,
    tennis_stats_kb,
)
from app.services.tennis import (
    HISTORY_PAGE,
    MAX_ACTIVE,
    TennisError,
    admin_cancel_match,
    admin_delete_match,
    admin_set_score,
    cancel_as_player,
    count_active,
    create_match,
    format_history,
    format_home,
    format_match_card,
    format_stats,
    get_match,
    list_active_matches,
    list_history,
    list_onboarded_users,
    set_final_score_and_finish,
    stats_snapshot,
)
from app.services.telegram_safe import safe_edit_text
from app.services.users import can_open_admin, get_or_create_user
from app.states import TennisSG

router = Router(name="tennis")
router.message.filter(PrivateChat())
router.callback_query.filter(PrivateChat())


async def _require_user(message_or_cb_user) -> object | None:
    if message_or_cb_user is None:
        return None
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        user = await get_or_create_user(
            session,
            message_or_cb_user.id,
            message_or_cb_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            return None
        await fix_active_crew(session, user)
        await session.commit()
        session.expunge(user)
        return user


def _crew_id(user) -> int | None:
    return getattr(user, "active_crew_id", None)


async def _render_home(
    target: Message, *, edit: bool = False, crew_id: int | None = None
) -> None:
    async with SessionLocal() as session:
        active = await list_active_matches(session, crew_id=crew_id)
        n = await count_active(session, crew_id=crew_id)
    text = format_home(active)
    kb = tennis_home_kb(active, can_create=n < MAX_ACTIVE)
    if edit:
        await safe_edit_text(target, text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


@router.message(F.text == ui.BTN_TENNIS)
async def tennis_menu(message: Message, state: FSMContext) -> None:
    user = await _require_user(message.from_user)
    if not user:
        await message.answer(
            "Сначала познакомься с тренером — просто напиши мне."
        )
        return
    await state.clear()
    await _render_home(message, edit=False, crew_id=_crew_id(user))


@router.callback_query(F.data == "tn:home")
async def tn_home(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _require_user(callback.from_user)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await _render_home(callback.message, edit=True, crew_id=_crew_id(user))
    await callback.answer()


@router.callback_query(F.data == "tn:new")
async def tn_new(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _require_user(callback.from_user)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    cid = _crew_id(user)
    async with SessionLocal() as session:
        if await count_active(session, crew_id=cid) >= MAX_ACTIVE:
            await callback.answer(f"Уже {MAX_ACTIVE} активных", show_alert=True)
            await _render_home(callback.message, edit=True, crew_id=cid)
            return
        users = await list_onboarded_users(session, crew_id=cid)
    if len(users) < 2:
        await callback.answer("Нужно минимум 2 онборджённых в тусовке", show_alert=True)
        return
    await state.set_state(TennisSG.pick_a)
    await state.update_data(player_a_id=None, player_b_id=None, crew_id=cid)
    await safe_edit_text(
        callback.message,
        f"{ui.b(ui.BTN_TN_NEW)}\n\nВыбери <b>первого</b> игрока:",
        reply_markup=tennis_pick_user_kb(users, step="a"),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("tn:pick:a:"))
async def tn_pick_a(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _require_user(callback.from_user)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        a_id = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("Битые данные", show_alert=True)
        return
    data = await state.get_data()
    cid = data.get("crew_id") or _crew_id(user)
    async with SessionLocal() as session:
        users = await list_onboarded_users(session, crew_id=cid)
    await state.set_state(TennisSG.pick_b)
    await state.update_data(player_a_id=a_id, crew_id=cid)
    await safe_edit_text(
        callback.message,
        f"{ui.b(ui.BTN_TN_NEW)}\n\nВыбери <b>второго</b> игрока:",
        reply_markup=tennis_pick_user_kb(users, step="b", exclude_id=a_id),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("tn:pick:b:"))
async def tn_pick_b(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _require_user(callback.from_user)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        b_id = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("Битые данные", show_alert=True)
        return
    data = await state.get_data()
    a_id = data.get("player_a_id")
    if not a_id:
        await callback.answer("Сначала выбери первого", show_alert=True)
        return
    cid = data.get("crew_id") or _crew_id(user)
    try:
        async with SessionLocal() as session:
            match = await create_match(
                session,
                player_a_id=int(a_id),
                player_b_id=b_id,
                created_by_id=user.id,
                crew_id=cid,
            )
    except TennisError as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        await state.clear()
        await _render_home(callback.message, edit=True, crew_id=cid)
        return
    await state.clear()
    await safe_edit_text(
        callback.message,
        format_match_card(match, viewer_id=user.id),
        reply_markup=tennis_match_kb(
            match, viewer_id=user.id, is_admin=can_open_admin(user)
        ),
    )
    await callback.answer("Матч создан 0:0")


@router.callback_query(F.data.startswith("tn:m:"))
async def tn_match_card(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _require_user(callback.from_user)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    try:
        mid = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("?", show_alert=True)
        return
    async with SessionLocal() as session:
        match = await get_match(session, mid)
    if match is None:
        await callback.answer("Матч не найден", show_alert=True)
        await _render_home(callback.message, edit=True, crew_id=_crew_id(user))
        return
    readonly = match.status != TennisMatchStatus.active
    await safe_edit_text(
        callback.message,
        format_match_card(match, viewer_id=user.id),
        reply_markup=tennis_match_kb(
            match,
            viewer_id=user.id,
            readonly=readonly,
            is_admin=can_open_admin(user),
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("tn:score:"))
@router.callback_query(F.data.startswith("tn:edit:"))
async def tn_score_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _require_user(callback.from_user)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    is_edit = callback.data.startswith("tn:edit:")
    if is_edit and not can_open_admin(user):
        await callback.answer("Только админ", show_alert=True)
        return
    try:
        mid = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("?", show_alert=True)
        return
    async with SessionLocal() as session:
        match = await get_match(session, mid)
    if match is None:
        await callback.answer("Матч недоступен", show_alert=True)
        return
    if is_edit:
        if match.status != TennisMatchStatus.finished:
            await callback.answer("Править можно завершённый", show_alert=True)
            return
        mode = "edit"
        title = "Изменить счёт"
    else:
        if match.status != TennisMatchStatus.active:
            await callback.answer("Матч недоступен", show_alert=True)
            return
        mode = "finish"
        title = "Финальный счёт"
    await state.set_state(TennisSG.enter_score_a)
    await state.update_data(match_id=mid, score_a=None, score_b=None, score_mode=mode)
    code = match.player_a.short_code if match.player_a else "A"
    await safe_edit_text(
        callback.message,
        f"{ui.b(title)}\n\n"
        f"Сколько у <b>{ui.esc(code)}</b>?",
        reply_markup=tennis_score_kb(mid, side="a", label=code),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("tn:scustom:"))
async def tn_score_custom(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _require_user(callback.from_user)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    # tn:scustom:{id}:{side}
    parts = callback.data.split(":")
    if len(parts) < 4:
        await callback.answer("?", show_alert=True)
        return
    mid = int(parts[2])
    side = parts[3]
    if side == "a":
        await state.set_state(TennisSG.enter_score_a)
    else:
        await state.set_state(TennisSG.enter_score_b)
    await state.update_data(match_id=mid, awaiting_custom=True)
    await callback.message.answer(
        f"Пришли число очков для стороны <b>{ui.esc(side.upper())}</b> "
        "(целое ≥ 0), или /cancel."
    )
    await callback.answer()


@router.callback_query(F.data.startswith("tn:sc:"))
async def tn_score_digit(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _require_user(callback.from_user)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    # tn:sc:{id}:{side}:{n}
    parts = callback.data.split(":")
    if len(parts) < 5:
        await callback.answer("?", show_alert=True)
        return
    mid = int(parts[2])
    side = parts[3]
    n = int(parts[4])
    await _apply_score_side(
        callback, state, user=user, match_id=mid, side=side, value=n
    )


@router.message(TennisSG.enter_score_a)
@router.message(TennisSG.enter_score_b)
async def tn_score_typed(message: Message, state: FSMContext) -> None:
    user = await _require_user(message.from_user)
    if not user:
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        await _render_home(message, edit=False, crew_id=_crew_id(user))
        return
    if not raw.isdigit():
        await message.answer("Нужно целое число ≥ 0")
        return
    value = int(raw)
    data = await state.get_data()
    mid = data.get("match_id")
    if not mid:
        await state.clear()
        await message.answer("Сессия сброшена — открой матч снова.")
        return
    cur = await state.get_state()
    side = "a" if cur and "enter_score_a" in cur else "b"
    try:
        async with SessionLocal() as session:
            match = await get_match(session, int(mid))
        mode = data.get("score_mode") or "finish"
        if match is None:
            await state.clear()
            await message.answer("Матч недоступен")
            return
        if mode == "edit":
            if match.status != TennisMatchStatus.finished or not can_open_admin(user):
                await state.clear()
                await message.answer("Матч недоступен")
                return
        elif match.status != TennisMatchStatus.active:
            await state.clear()
            await message.answer("Матч недоступен")
            return
        if side == "a":
            await state.update_data(score_a=value, awaiting_custom=False)
            await state.set_state(TennisSG.enter_score_b)
            code = match.player_b.short_code if match.player_b else "B"
            await message.answer(
                f"Ок, у A = <b>{value}</b>.\nСколько у <b>{ui.esc(code)}</b>?",
                reply_markup=tennis_score_kb(int(mid), side="b", label=code),
            )
            return
        score_a = (await state.get_data()).get("score_a")
        if score_a is None:
            await message.answer("Сначала счёт первого игрока")
            return
        async with SessionLocal() as session:
            if mode == "edit":
                match = await admin_set_score(
                    session,
                    match_id=int(mid),
                    score_a=int(score_a),
                    score_b=value,
                    admin_user_id=user.id,
                )
            else:
                match = await set_final_score_and_finish(
                    session,
                    match_id=int(mid),
                    score_a=int(score_a),
                    score_b=value,
                    finished_by_id=user.id,
                )
        await state.clear()
        await message.answer(
            format_match_card(match, viewer_id=user.id),
            reply_markup=tennis_match_kb(
                match,
                viewer_id=user.id,
                readonly=True,
                is_admin=can_open_admin(user),
            ),
        )
    except TennisError as exc:
        await message.answer(str(exc))


async def _apply_score_side(
    callback: CallbackQuery,
    state: FSMContext,
    *,
    user,
    match_id: int,
    side: str,
    value: int,
) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    mode = data.get("score_mode") or "finish"
    async with SessionLocal() as session:
        match = await get_match(session, match_id)
    if match is None:
        await callback.answer("Матч недоступен", show_alert=True)
        return
    if mode == "edit":
        if match.status != TennisMatchStatus.finished or not can_open_admin(user):
            await callback.answer("Матч недоступен", show_alert=True)
            return
    elif match.status != TennisMatchStatus.active:
        await callback.answer("Матч недоступен", show_alert=True)
        return
    if side == "a":
        await state.update_data(match_id=match_id, score_a=value)
        await state.set_state(TennisSG.enter_score_b)
        code = match.player_b.short_code if match.player_b else "B"
        title = "Изменить счёт" if mode == "edit" else "Финальный счёт"
        await safe_edit_text(
            callback.message,
            f"{ui.b(title)}\n\n"
            f"У {ui.esc(match.player_a.short_code if match.player_a else 'A')}: "
            f"<b>{value}</b>\n"
            f"Сколько у <b>{ui.esc(code)}</b>?",
            reply_markup=tennis_score_kb(match_id, side="b", label=code),
        )
        await callback.answer()
        return

    score_a = data.get("score_a")
    if score_a is None:
        await callback.answer("Сначала счёт первого", show_alert=True)
        return
    try:
        async with SessionLocal() as session:
            if mode == "edit":
                match = await admin_set_score(
                    session,
                    match_id=match_id,
                    score_a=int(score_a),
                    score_b=int(value),
                    admin_user_id=user.id,
                )
            else:
                match = await set_final_score_and_finish(
                    session,
                    match_id=match_id,
                    score_a=int(score_a),
                    score_b=int(value),
                    finished_by_id=user.id,
                )
    except TennisError as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    await state.clear()
    await safe_edit_text(
        callback.message,
        format_match_card(match, viewer_id=user.id),
        reply_markup=tennis_match_kb(
            match,
            viewer_id=user.id,
            readonly=True,
            is_admin=can_open_admin(user),
        ),
    )
    await callback.answer("Счёт сохранён" if mode == "edit" else "Матч завершён")


@router.callback_query(F.data.startswith("tn:leave:"))
async def tn_leave(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _require_user(callback.from_user)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        mid = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("?", show_alert=True)
        return
    try:
        async with SessionLocal() as session:
            await cancel_as_player(session, match_id=mid, user_id=user.id)
    except TennisError as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    await state.clear()
    await _render_home(callback.message, edit=True, crew_id=_crew_id(user))
    await callback.answer("Матч отменён")


@router.callback_query(F.data.startswith("tn:acancel:"))
async def tn_admin_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _require_user(callback.from_user)
    if not user or not can_open_admin(user):
        await callback.answer("Только админ", show_alert=True)
        return
    try:
        mid = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("?", show_alert=True)
        return
    try:
        async with SessionLocal() as session:
            await admin_cancel_match(session, match_id=mid, admin_user_id=user.id)
    except TennisError as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    await state.clear()
    await _render_home(callback.message, edit=True, crew_id=_crew_id(user))
    await callback.answer("Матч отменён")


@router.callback_query(F.data.startswith("tn:del:"))
async def tn_delete_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _require_user(callback.from_user)
    if not user or not can_open_admin(user):
        await callback.answer("Только админ", show_alert=True)
        return
    # tn:del:{id}  (not tn:delok)
    if callback.data.startswith("tn:delok:"):
        return
    try:
        mid = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("?", show_alert=True)
        return
    async with SessionLocal() as session:
        match = await get_match(session, mid)
    if match is None:
        await callback.answer("Не найден", show_alert=True)
        return
    await state.clear()
    await safe_edit_text(
        callback.message,
        f"{format_match_card(match, viewer_id=user.id)}\n\n"
        + ui.confirm_screen(
            title=f"Удалить матч #{mid} навсегда?",
            lines=["История и статистика пересчитаются без него."],
        ),
        reply_markup=tennis_delete_confirm_kb(mid),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("tn:delok:"))
async def tn_delete_ok(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _require_user(callback.from_user)
    if not user or not can_open_admin(user):
        await callback.answer("Только админ", show_alert=True)
        return
    try:
        mid = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("?", show_alert=True)
        return
    try:
        async with SessionLocal() as session:
            await admin_delete_match(session, match_id=mid)
    except TennisError as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    await state.clear()
    await _render_home(callback.message, edit=True, crew_id=_crew_id(user))
    await callback.answer("Удалено")


@router.callback_query(F.data.startswith("tn:hist:"))
async def tn_history(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _require_user(callback.from_user)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    try:
        page = int(callback.data.split(":")[-1])
    except ValueError:
        page = 0
    page = max(0, page)
    async with SessionLocal() as session:
        matches, total = await list_history(
            session,
            limit=HISTORY_PAGE,
            offset=page * HISTORY_PAGE,
            crew_id=_crew_id(user),
        )
    await safe_edit_text(
        callback.message,
        format_history(matches, page=page, total=total),
        reply_markup=tennis_history_kb(matches, page=page, total=total),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("tn:hview:"))
async def tn_history_view(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _require_user(callback.from_user)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    # tn:hview:{id}:{page}
    parts = callback.data.split(":")
    try:
        mid = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
    except ValueError:
        await callback.answer("?", show_alert=True)
        return
    async with SessionLocal() as session:
        match = await get_match(session, mid)
    if match is None:
        await callback.answer("Не найден", show_alert=True)
        return
    await safe_edit_text(
        callback.message,
        format_match_card(match, viewer_id=user.id),
        reply_markup=tennis_match_kb(
            match,
            viewer_id=user.id,
            readonly=True,
            is_admin=can_open_admin(user),
            hist_page=page,
        ),
    )
    await callback.answer()


@router.callback_query(F.data == "tn:stats")
async def tn_stats(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _require_user(callback.from_user)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    async with SessionLocal() as session:
        snap = await stats_snapshot(session, crew_id=_crew_id(user))
    await safe_edit_text(
        callback.message,
        format_stats(snap),
        reply_markup=tennis_stats_kb(),
    )
    await callback.answer()
