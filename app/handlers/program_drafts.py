"""Named program drafts in private chats and group choice votes."""

from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app import ui_copy as ui
from app.db.models import Crew, CrewKind, ProgramDraft, User
from app.db.session import SessionLocal
from app.keyboards.drafts import (
    choice_vote_kb,
    confirm_kb,
    crew_pick_kb,
    draft_day_kb,
    draft_edit_kb,
    draft_schedule_day_kb,
    draft_schedule_kb,
    draft_view_kb,
    drafts_list_kb,
    text_cancel_kb,
    vote_picker_kb,
)
from app.services.crew import (
    crew_for_group_chat,
    is_member,
    list_user_crews,
)
from app.services.program_drafts import (
    apply_program_draft_to_crew,
    cancel_choice_vote,
    cast_choice_ballot,
    delete_program_draft,
    duplicate_from_live,
    duplicate_program_draft,
    finalize_choice_vote,
    format_day,
    format_draft_card,
    get_program_draft,
    list_program_drafts,
    load_ballots,
    next_variant_name,
    open_choice_vote,
    parse_draft,
    parse_options,
    rename_program_draft,
    render_choice_html,
    save_draft_data,
    start_choice_vote,
    user_can_edit,
)
from app.services.program_proposal import (
    WEEKDAY_SHORT,
    active_group_for_crew,
    add_exercise,
    add_template,
    delete_exercise,
    delete_template,
    parse_targets,
    rename_template,
    set_day,
    set_targets,
    template_name,
)
from app.services.telegram_safe import safe_edit_text
from app.services.users import get_or_create_user
from app.states import ProgramDraftSG

logger = logging.getLogger("gymflex.handlers.drafts")

router = Router(name="program_drafts")

_GROUP = {ChatType.GROUP, ChatType.SUPERGROUP}


def _clip(text: str, limit: int = 4000) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _kind(crew: Crew | None) -> str:
    if crew is None:
        return ""
    return str(getattr(crew.kind, "value", crew.kind) or "")


async def _db_user(session: AsyncSession, tg_user) -> User:
    return await get_or_create_user(
        session,
        tg_user.id,
        tg_user.full_name or "Athlete",
    )


async def _crew_from_chat(session: AsyncSession, chat) -> Crew | None:
    from app.db.models import GroupChat
    from sqlalchemy import select

    group = (
        await session.execute(select(GroupChat).where(GroupChat.chat_id == chat.id))
    ).scalar_one_or_none()
    if group is None:
        return None
    return await crew_for_group_chat(session, group)


async def _allowed(session: AsyncSession, user: User, crew_id: int) -> bool:
    if getattr(user, "is_admin", False):
        return True
    return await is_member(session, int(crew_id), int(user.id))


async def _present(event: Message | CallbackQuery, text: str, kb) -> None:
    text = _clip(text)
    if isinstance(event, CallbackQuery):
        if event.message is not None:
            await safe_edit_text(event.message, text, reply_markup=kb)
        return
    await event.answer(text, reply_markup=kb)


async def _show_list(
    event: Message | CallbackQuery,
    session: AsyncSession,
    user: User,
    crew: Crew,
    *,
    history: bool = False,
) -> None:
    if history:
        rows = await list_program_drafts(
            session, int(crew.id), statuses=("archived", "applied")
        )
    else:
        rows = await list_program_drafts(session, int(crew.id))
    vote = None if history else await open_choice_vote(session, int(crew.id))
    title = "История вариантов" if history else "Черновики программы"
    lines = [
        ui.b(f"{title} · {crew.name}"),
        "<i>Вариант не трогает живую программу, пока его не выберут или не применят.</i>",
        "",
    ]
    if not rows:
        lines.append("Пока пусто. Можно снять копию текущей программы.")
    else:
        for row in rows:
            who = ""
            if row.author is not None:
                who = f" · {ui.esc(row.author.display_name)}"
            lines.append(f"• {ui.b(row.name)}{who}")
    if vote is not None and not history:
        lines.extend(["", "Сейчас идёт выбор между вариантами."])
    can_cancel = False
    if vote is not None and not history:
        can_cancel = bool(user.is_admin) or int(vote.author_user_id or 0) == int(user.id)
    kb = drafts_list_kb(
        [(int(r.id), r.name) for r in rows],
        crew_id=int(crew.id),
        is_group=_kind(crew) == CrewKind.group.value,
        vote_id=int(vote.id) if vote is not None and can_cancel else None,
        history=history,
    )
    await _present(event, "\n".join(lines), kb)


async def _solo_crews(session: AsyncSession, user: User) -> list[Crew]:
    crews = await list_user_crews(session, int(user.id))
    return [c for c in crews if _kind(c) == CrewKind.solo.value]


async def _other_groups(session: AsyncSession, user: User, crew_id: int) -> list[Crew]:
    crews = await list_user_crews(session, int(user.id))
    return [
        c
        for c in crews
        if _kind(c) == CrewKind.group.value and int(c.id) != int(crew_id)
    ]


async def _show_view(event: Message | CallbackQuery, session: AsyncSession, user: User, draft: ProgramDraft) -> None:
    data = parse_draft(draft.draft_json)
    solos = await _solo_crews(session, user)
    groups = await _other_groups(session, user, int(draft.crew_id or 0))
    crew = draft.crew
    if crew is None and draft.crew_id is not None:
        crew = await session.get(Crew, int(draft.crew_id))
    own_solo = _kind(crew) == CrewKind.solo.value
    can_apply = (own_solo or bool(solos)) and draft.status != "deleted"
    can_propose = bool(groups) and draft.status != "deleted"
    kb = draft_view_kb(
        int(draft.id),
        crew_id=int(draft.crew_id or 0),
        can_edit=user_can_edit(draft, user),
        can_apply_solo=can_apply,
        can_propose=can_propose,
    )
    await _present(event, format_draft_card(draft, data), kb)


async def _show_edit(event: Message | CallbackQuery, draft: ProgramDraft) -> None:
    data = parse_draft(draft.draft_json)
    names = [str(t.get("name") or "день") for t in data.get("templates") or []]
    text = format_draft_card(draft, data)
    await _present(event, text, draft_edit_kb(int(draft.id), names))


async def _load_editable(
    session: AsyncSession, user: User, draft_id: int
) -> tuple[ProgramDraft | None, str | None]:
    draft = await get_program_draft(session, draft_id)
    if draft is None or draft.status == "deleted":
        return None, "Вариант не найден."
    if draft.crew_id is None or not await _allowed(session, user, int(draft.crew_id)):
        return None, "Нет доступа."
    if not user_can_edit(draft, user):
        return None, "Править вариант может автор."
    return draft, None


async def _context_crew(
    session: AsyncSession, event: Message | CallbackQuery, user: User
) -> tuple[Crew | None, str | None]:
    chat = event.chat if isinstance(event, Message) else (event.message.chat if event.message else None)
    if chat is None:
        return None, "Нет чата."
    if chat.type in _GROUP:
        crew = await _crew_from_chat(session, chat)
        if crew is None:
            return None, "Этот чат не привязан к тусовке."
        return crew, None
    if not user.active_crew_id:
        return None, "Сначала выбери программу."
    crew = await session.get(Crew, int(user.active_crew_id))
    if crew is None:
        return None, "Программа не найдена."
    return crew, None


async def _guard_user(event: Message | CallbackQuery) -> bool:
    tg = event.from_user
    if tg is None:
        return False
    async with SessionLocal() as session:
        user = await _db_user(session, tg)
        ok = bool(user.onboarding_done)
    if ok:
        return True
    text = "Сначала познакомься со мной в личке — просто напиши."
    if isinstance(event, CallbackQuery):
        await event.answer(text, show_alert=True)
    else:
        await event.answer(text)
    return False


@router.message(Command("drafts"))
@router.message(Command("draft"))
@router.message(Command("draftvote"))
async def cmd_drafts(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    if not await _guard_user(message):
        return
    await state.clear()
    if message.from_user is None:
        return
    async with SessionLocal() as session:
        user = await _db_user(session, message.from_user)
        crew, err = await _context_crew(session, message, user)
        if crew is None or err:
            await message.answer(err or "Нет программы.")
            return
        if not await _allowed(session, user, int(crew.id)):
            await message.answer("Ты не в этой тусовке.")
            return
        name = (command.args or "").strip()
        if command.command == "draft":
            row = await duplicate_from_live(
                session,
                crew_id=int(crew.id),
                author_user_id=int(user.id),
                name=name or None,
            )
            await session.commit()
            fresh = await get_program_draft(session, int(row.id))
            if fresh is not None:
                await _show_view(message, session, user, fresh)
            return
        if command.command == "draftvote":
            if _kind(crew) != CrewKind.group.value:
                await message.answer("Выбор между вариантами — в чате тусовки. Свою программу можно применить из карточки.")
                return
            await state.set_state(ProgramDraftSG.picking)
            await state.update_data(crew_id=int(crew.id), ids=[], keep=False)
            drafts = [
                r
                for r in await list_program_drafts(session, int(crew.id))
                if parse_draft(r.draft_json).get("templates")
            ]
            await message.answer(
                _clip(_picker_text(crew.name, [], False)),
                reply_markup=vote_picker_kb(
                    [(int(r.id), r.name) for r in drafts],
                    set(),
                    keep=False,
                    crew_id=int(crew.id),
                ),
            )
            return
        await _show_list(message, session, user, crew)


@router.callback_query(F.data == "pd:list")
@router.callback_query(F.data.startswith("pd:l:"))
async def cb_list(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _guard_user(callback) or callback.from_user is None:
        return
    await state.clear()
    explicit = None
    if callback.data and callback.data.startswith("pd:l:"):
        try:
            explicit = int(callback.data.rsplit(":", 1)[-1])
        except ValueError:
            explicit = None
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        if explicit is None:
            crew, err = await _context_crew(session, callback, user)
        else:
            crew = await session.get(Crew, explicit)
            err = None if crew else "Программа не найдена."
        if crew is None:
            await callback.answer(err or "Нет программы.", show_alert=True)
            return
        if not await _allowed(session, user, int(crew.id)):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        await _show_list(callback, session, user, crew)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^pd:h:\d+$"))
async def cb_history(callback: CallbackQuery) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    try:
        crew_id = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Ошибка", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        crew = await session.get(Crew, crew_id)
        if crew is None or not await _allowed(session, user, crew_id):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        await _show_list(callback, session, user, crew, history=True)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^pd:v:\d+$"))
@router.callback_query(F.data.regexp(r"^pd:hv:\d+$"))
async def cb_view(callback: CallbackQuery) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    try:
        draft_id = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Ошибка", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft = await get_program_draft(session, draft_id)
        if draft is None or draft.crew_id is None or not await _allowed(session, user, int(draft.crew_id)):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        await _show_view(callback, session, user, draft)
    await callback.answer()


@router.callback_query(F.data.startswith("pd:nl:"))
async def cb_new_live(callback: CallbackQuery) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    try:
        crew_id = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Ошибка", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        if not await _allowed(session, user, crew_id):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        row = await duplicate_from_live(
            session, crew_id=crew_id, author_user_id=int(user.id)
        )
        await session.commit()
        fresh = await get_program_draft(session, int(row.id))
        if fresh is not None:
            await _show_view(callback, session, user, fresh)
    await callback.answer("Вариант создан")


@router.callback_query(F.data.startswith("pd:ne:"))
async def cb_new_empty(callback: CallbackQuery) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    from app.services.program_drafts import create_program_draft
    from app.services.program_proposal import empty_schedule

    try:
        crew_id = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Ошибка", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        if not await _allowed(session, user, crew_id):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        label = await next_variant_name(session, crew_id)
        row = await create_program_draft(
            session,
            crew_id=crew_id,
            author_user_id=int(user.id),
            name=label,
            source="manual",
            data={"templates": [], "schedule": empty_schedule()},
        )
        await session.commit()
        fresh = await get_program_draft(session, int(row.id))
        if fresh is not None:
            await _show_view(callback, session, user, fresh)
    await callback.answer("Пустой вариант")


@router.callback_query(F.data.startswith("pd:c:"))
async def cb_copy(callback: CallbackQuery) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    try:
        draft_id = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Ошибка", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        src = await get_program_draft(session, draft_id)
        if src is None or src.crew_id is None or not await _allowed(session, user, int(src.crew_id)):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        try:
            row = await duplicate_program_draft(
                session, src, author_user_id=int(user.id)
            )
        except ValueError:
            await callback.answer("Этот вариант нельзя копировать.", show_alert=True)
            return
        await session.commit()
        fresh = await get_program_draft(session, int(row.id))
        if fresh is not None:
            await _show_view(callback, session, user, fresh)
    await callback.answer("Копия готова")


@router.callback_query(F.data.regexp(r"^pd:d:\d+$"))
async def cb_delete_ask(callback: CallbackQuery) -> None:
    if callback.data is None:
        return
    draft_id = callback.data.rsplit(":", 1)[-1]
    await safe_edit_text(
        callback.message,
        "Удалить этот вариант? Живая программа не изменится.",
        reply_markup=confirm_kb(f"pd:dy:{draft_id}", f"pd:v:{draft_id}", yes="Удалить"),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("pd:dy:"))
async def cb_delete_yes(callback: CallbackQuery) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    try:
        draft_id = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Ошибка", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft, err = await _load_editable(session, user, draft_id)
        if draft is None:
            await callback.answer(err or "Нельзя.", show_alert=True)
            return
        derr = await delete_program_draft(session, draft)
        if derr:
            await callback.answer(derr, show_alert=True)
            return
        crew = await session.get(Crew, int(draft.crew_id or 0))
        await session.commit()
        if crew is not None:
            await _show_list(callback, session, user, crew)
    await callback.answer("Удалено")


@router.callback_query(F.data.startswith("pd:r:"))
@router.callback_query(F.data.startswith("pd:tr:"))
@router.callback_query(F.data.startswith("pd:ta:"))
@router.callback_query(F.data.startswith("pd:xa:"))
@router.callback_query(F.data.startswith("pd:xt:"))
async def cb_ask_text(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    parts = callback.data.split(":")
    kind = parts[1]
    try:
        draft_id = int(parts[2])
    except (IndexError, ValueError):
        await callback.answer("Ошибка", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft, err = await _load_editable(session, user, draft_id)
        if draft is None:
            await callback.answer(err or "Нельзя.", show_alert=True)
            return
    mode = {
        "r": "rename_draft",
        "tr": "rename_day",
        "ta": "add_day",
        "xa": "add_ex_name",
        "xt": "set_targets",
    }[kind]
    data = {"mode": mode, "draft_id": draft_id, "back": f"pd:v:{draft_id}"}
    prompt = "Напиши новое название варианта."
    if mode == "rename_day":
        data["ti"] = int(parts[3])
        data["back"] = f"pd:t:{draft_id}:{data['ti']}"
        prompt = "Напиши название дня."
    elif mode == "add_day":
        data["back"] = f"pd:e:{draft_id}"
        prompt = "Напиши название нового дня."
    elif mode == "add_ex_name":
        data["ti"] = int(parts[3])
        data["back"] = f"pd:t:{draft_id}:{data['ti']}"
        prompt = "Напиши название упражнения."
    elif mode == "set_targets":
        data["ti"] = int(parts[3])
        data["ei"] = int(parts[4])
        data["back"] = f"pd:t:{draft_id}:{data['ti']}"
        prompt = "Напиши цели: подходы, повтор от, повтор до, шаг кг.\nНапример: 3 8 12 2.5"
    await state.set_state(ProgramDraftSG.text)
    await state.update_data(**data)
    hint = prompt
    if callback.message and callback.message.chat.type in _GROUP:
        hint += "\n<i>Ответь на это сообщение.</i>"
    await safe_edit_text(
        callback.message,
        hint,
        reply_markup=text_cancel_kb(str(data["back"])),
    )
    await callback.answer()


@router.message(ProgramDraftSG.text, F.text)
async def on_draft_text(message: Message, state: FSMContext) -> None:
    if message.text and message.text.startswith("/"):
        await state.clear()
        await message.answer("Ввод отменён. Отправь команду ещё раз.")
        return
    if not await _guard_user(message) or message.from_user is None:
        return
    payload = await state.get_data()
    mode = str(payload.get("mode") or "")
    text = (message.text or "").strip()
    draft_id = int(payload.get("draft_id") or 0)
    async with SessionLocal() as session:
        user = await _db_user(session, message.from_user)
        draft, err = await _load_editable(session, user, draft_id)
        if draft is None:
            await state.clear()
            await message.answer(err or "Вариант недоступен.")
            return
        data = parse_draft(draft.draft_json)
        fail: str | None = None
        if mode == "rename_draft":
            fail = await rename_program_draft(session, draft, text)
        elif mode == "add_day":
            fail = add_template(data, text)
            if not fail:
                await save_draft_data(session, draft, data)
        elif mode == "rename_day":
            fail = rename_template(data, int(payload.get("ti") or 0), text)
            if not fail:
                await save_draft_data(session, draft, data)
        elif mode == "add_ex_name":
            if len(text) < 2:
                fail = "Слишком короткое название."
            else:
                await state.update_data(mode="add_ex_targets", ex_name=text[:128])
                await message.answer(
                    "Теперь цели: подходы, повтор от, повтор до, шаг кг.\nНапример: 3 8 12 2.5",
                    reply_markup=text_cancel_kb(str(payload.get("back") or f"pd:v:{draft_id}")),
                )
                return
        elif mode in {"add_ex_targets", "set_targets"}:
            parsed = parse_targets(text)
            if parsed is None:
                await message.answer("Не разобрал. Пример: 3 8 12 2.5")
                return
            sets, rmin, rmax, step = parsed
            ti = int(payload.get("ti") or 0)
            if mode == "add_ex_targets":
                fail = add_exercise(
                    data, ti, str(payload.get("ex_name") or "Упражнение"), sets, rmin, rmax, step
                )
            else:
                fail = set_targets(data, ti, int(payload.get("ei") or 0), sets, rmin, rmax, step)
            if not fail:
                await save_draft_data(session, draft, data)
        else:
            fail = "Не понял, что править."
        if fail:
            await message.answer(fail)
            return
        await session.commit()
        fresh = await get_program_draft(session, draft_id)
        await state.clear()
        if fresh is not None:
            if mode in {"add_day", "rename_draft"}:
                await _show_edit(message, fresh) if mode == "add_day" else await _show_view(message, session, user, fresh)
            elif mode in {"rename_day", "add_ex_targets", "set_targets"}:
                body = parse_draft(fresh.draft_json)
                ti = int(payload.get("ti") or 0)
                templates = body.get("templates") or []
                count = 0
                if 0 <= ti < len(templates):
                    count = len(templates[ti].get("exercises") or [])
                await message.answer(
                    _clip(format_day(body, ti)),
                    reply_markup=draft_day_kb(draft_id, ti, count),
                )
            else:
                await _show_view(message, session, user, fresh)


@router.callback_query(F.data.regexp(r"^pd:e:\d+$"))
async def cb_edit_home(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    await state.clear()
    try:
        draft_id = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Ошибка", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft, err = await _load_editable(session, user, draft_id)
        if draft is None:
            await callback.answer(err or "Нельзя.", show_alert=True)
            return
        await _show_edit(callback, draft)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^pd:t:\d+:\d+$"))
async def cb_day(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None:
        return
    _, _, draft_s, ti_s = callback.data.split(":")
    draft_id, ti = int(draft_s), int(ti_s)
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft = await get_program_draft(session, draft_id)
        if draft is None or draft.crew_id is None or not await _allowed(session, user, int(draft.crew_id)):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        body = parse_draft(draft.draft_json)
        templates = body.get("templates") or []
        if not (0 <= ti < len(templates)):
            await callback.answer("Нет такого дня.", show_alert=True)
            return
        n = len(templates[ti].get("exercises") or [])
        kb = draft_day_kb(draft_id, ti, n) if user_can_edit(draft, user) else None
        await safe_edit_text(callback.message, _clip(format_day(body, ti)), reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^pd:td:\d+:\d+$"))
async def cb_delete_day(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None:
        return
    _, _, draft_s, ti_s = callback.data.split(":")
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft, err = await _load_editable(session, user, int(draft_s))
        if draft is None:
            await callback.answer(err or "Нельзя.", show_alert=True)
            return
        body = parse_draft(draft.draft_json)
        fail = delete_template(body, int(ti_s))
        if fail:
            await callback.answer(fail, show_alert=True)
            return
        await save_draft_data(session, draft, body)
        await session.commit()
        fresh = await get_program_draft(session, int(draft.id))
        if fresh is not None:
            await _show_edit(callback, fresh)
    await callback.answer("День убран")


@router.callback_query(F.data.regexp(r"^pd:xd:\d+:\d+:\d+$"))
async def cb_delete_ex(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None:
        return
    _, _, draft_s, ti_s, ei_s = callback.data.split(":")
    draft_id, ti, ei = int(draft_s), int(ti_s), int(ei_s)
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft, err = await _load_editable(session, user, draft_id)
        if draft is None:
            await callback.answer(err or "Нельзя.", show_alert=True)
            return
        body = parse_draft(draft.draft_json)
        fail = delete_exercise(body, ti, ei)
        if fail:
            await callback.answer(fail, show_alert=True)
            return
        await save_draft_data(session, draft, body)
        await session.commit()
        fresh = await get_program_draft(session, draft_id)
        body = parse_draft(fresh.draft_json) if fresh is not None else body
        n = 0
        templates = body.get("templates") or []
        if 0 <= ti < len(templates):
            n = len(templates[ti].get("exercises") or [])
        await safe_edit_text(
            callback.message,
            _clip(format_day(body, ti)),
            reply_markup=draft_day_kb(draft_id, ti, n),
        )
    await callback.answer("Упражнение убрано")


@router.callback_query(F.data.regexp(r"^pd:s:\d+$"))
async def cb_schedule(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None:
        return
    draft_id = int(callback.data.rsplit(":", 1)[-1])
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft = await get_program_draft(session, draft_id)
        if draft is None or draft.crew_id is None or not await _allowed(session, user, int(draft.crew_id)):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        body = parse_draft(draft.draft_json)
        labels = [
            f"{WEEKDAY_SHORT[wd]} — {template_name(body, (body.get('schedule') or {}).get(str(wd)))}"
            for wd in range(7)
        ]
        kb = draft_schedule_kb(draft_id, labels) if user_can_edit(draft, user) else None
        await safe_edit_text(
            callback.message,
            _clip(ui.b("График") + "\n" + "\n".join(labels)),
            reply_markup=kb,
        )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^pd:sd:\d+:\d+$"))
async def cb_schedule_day(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None:
        return
    _, _, draft_s, wd_s = callback.data.split(":")
    draft_id, wd = int(draft_s), int(wd_s)
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft, err = await _load_editable(session, user, draft_id)
        if draft is None:
            await callback.answer(err or "Нельзя.", show_alert=True)
            return
        body = parse_draft(draft.draft_json)
        names = [str(t.get("name") or "день") for t in body.get("templates") or []]
        await safe_edit_text(
            callback.message,
            f"Что ставим на {WEEKDAY_SHORT[wd]}?",
            reply_markup=draft_schedule_day_kb(draft_id, wd, names),
        )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^pd:ss:\d+:\d+:-?\d+$"))
async def cb_schedule_set(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None:
        return
    _, _, draft_s, wd_s, ti_s = callback.data.split(":")
    draft_id, wd, ti = int(draft_s), int(wd_s), int(ti_s)
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft, err = await _load_editable(session, user, draft_id)
        if draft is None:
            await callback.answer(err or "Нельзя.", show_alert=True)
            return
        body = parse_draft(draft.draft_json)
        fail = set_day(body, wd, None if ti < 0 else ti)
        if fail:
            await callback.answer(fail, show_alert=True)
            return
        await save_draft_data(session, draft, body)
        await session.commit()
        fresh = await get_program_draft(session, draft_id)
        if fresh is not None:
            await _show_edit(callback, fresh)
    await callback.answer("График обновлён")


@router.callback_query(F.data.regexp(r"^pd:a:\d+$"))
async def cb_apply_ask(callback: CallbackQuery) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    draft_id = int(callback.data.rsplit(":", 1)[-1])
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft = await get_program_draft(session, draft_id)
        if draft is None or draft.crew_id is None or not await _allowed(session, user, int(draft.crew_id)):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        crew = await session.get(Crew, int(draft.crew_id))
        solos = await _solo_crews(session, user)
        if crew is not None and _kind(crew) == CrewKind.solo.value:
            target = crew
        elif len(solos) == 1:
            target = solos[0]
        elif not solos:
            await callback.answer("Своей программы нет — её можно завести у тренера или предложить вариант в тусовку.", show_alert=True)
            return
        else:
            await safe_edit_text(
                callback.message,
                "К какой своей программе применить вариант?",
                reply_markup=crew_pick_kb(
                    [(int(c.id), c.name) for c in solos],
                    prefix=f"pd:as:{draft_id}",
                    back=f"pd:v:{draft_id}",
                ),
            )
            await callback.answer()
            return
        await safe_edit_text(
            callback.message,
            f"Заменить «{ui.esc(target.name)}» вариантом «{ui.esc(draft.name)}»?\n"
            "Текущая программа сохранится в истории.",
            reply_markup=confirm_kb(f"pd:ay:{draft_id}:{target.id}", f"pd:v:{draft_id}", yes="Применить"),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("pd:as:"))
async def cb_apply_pick(callback: CallbackQuery) -> None:
    if callback.data is None:
        return
    _, _, draft_s, crew_s = callback.data.split(":")
    await safe_edit_text(
        callback.message,
        "Применить вариант к выбранной своей программе? Текущая сохранится в истории.",
        reply_markup=confirm_kb(f"pd:ay:{draft_s}:{crew_s}", f"pd:v:{draft_s}", yes="Применить"),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("pd:ay:"))
async def cb_apply_yes(callback: CallbackQuery) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    _, _, draft_s, crew_s = callback.data.split(":")
    draft_id, crew_id = int(draft_s), int(crew_s)
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft = await get_program_draft(session, draft_id)
        if draft is None or not await _allowed(session, user, crew_id):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        if not await is_member(session, crew_id, int(user.id)) and not user.is_admin:
            await callback.answer("Эта программа тебе недоступна.", show_alert=True)
            return
        result = await apply_program_draft_to_crew(
            session, draft, crew_id, int(user.id), user=user
        )
        if not result.get("ok"):
            await callback.answer(str(result.get("error") or "Не вышло."), show_alert=True)
            return
        await session.commit()
        await safe_edit_text(callback.message, ui.esc(str(result.get("message") or "Готово.")))
    await callback.answer("Применено")


@router.callback_query(F.data.regexp(r"^pd:g:\d+$"))
async def cb_propose_pick(callback: CallbackQuery) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    draft_id = int(callback.data.rsplit(":", 1)[-1])
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft = await get_program_draft(session, draft_id)
        if draft is None or draft.crew_id is None or not await _allowed(session, user, int(draft.crew_id)):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        groups = await _other_groups(session, user, int(draft.crew_id))
        # Also offer the draft's own group if the draft is NOT already there
        # and offer every group including when draft is solo (other_groups excludes same id).
        if not groups:
            await callback.answer("Нет тусовки, куда предложить.", show_alert=True)
            return
        if len(groups) == 1:
            await _copy_to_group(callback, session, user, draft, groups[0])
            await session.commit()
        else:
            await safe_edit_text(
                callback.message,
                "В какую тусовку положить вариант?",
                reply_markup=crew_pick_kb(
                    [(int(c.id), c.name) for c in groups],
                    prefix=f"pd:gc:{draft_id}",
                    back=f"pd:v:{draft_id}",
                ),
            )
    await callback.answer()


@router.callback_query(F.data.startswith("pd:gc:"))
async def cb_propose_do(callback: CallbackQuery) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    _, _, draft_s, crew_s = callback.data.split(":")
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft = await get_program_draft(session, int(draft_s))
        crew = await session.get(Crew, int(crew_s))
        if draft is None or crew is None or not await _allowed(session, user, int(crew.id)):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        await _copy_to_group(callback, session, user, draft, crew)
        await session.commit()
    await callback.answer("Вариант в тусовке")


async def _copy_to_group(event, session, user: User, draft: ProgramDraft, crew: Crew) -> None:
    row = await duplicate_program_draft(
        session,
        draft,
        author_user_id=int(user.id),
        name=draft.name,
        crew_id=int(crew.id),
    )
    fresh = await get_program_draft(session, int(row.id))
    text = (
        f"Вариант «{ui.esc(draft.name)}» лежит в тусовке «{ui.esc(crew.name)}».\n"
        "Живая программа не изменилась. Выбор между вариантами — /drafts в чате тусовки."
    )
    if fresh is not None:
        await _present(event, text + "\n\n" + format_draft_card(fresh), draft_view_kb(
            int(fresh.id),
            crew_id=int(crew.id),
            can_edit=True,
            can_apply_solo=False,
            can_propose=False,
        ))
    else:
        await _present(event, text, None)


def _picker_text(crew_name: str, selected_names: list[str], keep: bool) -> str:
    lines = [
        ui.b(f"Выбор программы · {crew_name}"),
        "Отметь 2 или больше вариантов. Можно добавить «оставить текущую».",
        "Проголосуют все, кто в тусовке сейчас. 48 часов, иначе программа не меняется.",
        "",
    ]
    if selected_names or keep:
        lines.append("Отмечено:")
        for name in selected_names:
            lines.append(f"• {ui.esc(name)}")
        if keep:
            lines.append("• Оставить текущую")
    else:
        lines.append("Пока ничего не отмечено.")
    return "\n".join(lines)


@router.callback_query(F.data.regexp(r"^pd:k:\d+$"))
async def cb_picker(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    crew_id = int(callback.data.rsplit(":", 1)[-1])
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        crew = await session.get(Crew, crew_id)
        if crew is None or not await _allowed(session, user, crew_id):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        if _kind(crew) != CrewKind.group.value:
            await callback.answer("Выбор — только для тусовки.", show_alert=True)
            return
        drafts = [
            r
            for r in await list_program_drafts(session, crew_id)
            if parse_draft(r.draft_json).get("templates")
        ]
        await state.set_state(ProgramDraftSG.picking)
        await state.update_data(crew_id=crew_id, ids=[], keep=False)
        await safe_edit_text(
            callback.message,
            _clip(_picker_text(crew.name, [], False)),
            reply_markup=vote_picker_kb(
                [(int(r.id), r.name) for r in drafts],
                set(),
                keep=False,
                crew_id=crew_id,
            ),
        )
    await callback.answer()


async def _render_picker(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    crew_id = int(data.get("crew_id") or 0)
    selected = {int(x) for x in (data.get("ids") or [])}
    keep = bool(data.get("keep"))
    async with SessionLocal() as session:
        crew = await session.get(Crew, crew_id)
        drafts = [
            r
            for r in await list_program_drafts(session, crew_id)
            if parse_draft(r.draft_json).get("templates")
        ]
        names = [r.name for r in drafts if int(r.id) in selected]
        await safe_edit_text(
            callback.message,
            _clip(_picker_text(crew.name if crew else "тусовка", names, keep)),
            reply_markup=vote_picker_kb(
                [(int(r.id), r.name) for r in drafts],
                selected,
                keep=keep,
                crew_id=crew_id,
            ),
        )


@router.callback_query(F.data.startswith("pd:kt:"))
async def cb_toggle_draft(callback: CallbackQuery, state: FSMContext) -> None:
    if await state.get_state() != ProgramDraftSG.picking.state:
        await callback.answer("Открой выбор заново.", show_alert=True)
        return
    draft_id = int((callback.data or "0").rsplit(":", 1)[-1])
    data = await state.get_data()
    ids = [int(x) for x in (data.get("ids") or [])]
    if draft_id in ids:
        ids = [x for x in ids if x != draft_id]
    else:
        ids.append(draft_id)
    await state.update_data(ids=ids)
    await _render_picker(callback, state)
    await callback.answer()


@router.callback_query(F.data == "pd:kk")
async def cb_toggle_keep(callback: CallbackQuery, state: FSMContext) -> None:
    if await state.get_state() != ProgramDraftSG.picking.state:
        await callback.answer("Открой выбор заново.", show_alert=True)
        return
    data = await state.get_data()
    await state.update_data(keep=not bool(data.get("keep")))
    await _render_picker(callback, state)
    await callback.answer()


@router.callback_query(F.data == "pd:go")
async def cb_launch(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not await _guard_user(callback) or callback.from_user is None:
        return
    if await state.get_state() != ProgramDraftSG.picking.state:
        await callback.answer("Открой выбор заново.", show_alert=True)
        return
    data = await state.get_data()
    crew_id = int(data.get("crew_id") or 0)
    ids = [int(x) for x in (data.get("ids") or [])]
    keep = bool(data.get("keep"))
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        if not await _allowed(session, user, crew_id):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        chat = await active_group_for_crew(session, crew_id)
        if chat is None:
            await callback.answer("Нет активного чата тусовки.", show_alert=True)
            return
        vote, err, old = await start_choice_vote(
            session,
            crew_id=crew_id,
            author_user_id=int(user.id),
            draft_ids=ids,
            include_keep=keep,
        )
        if vote is None or err:
            await session.rollback()
            await callback.answer(err or "Не вышло.", show_alert=True)
            return
        old_msgs = [
            (v.group_chat_id, v.group_message_id)
            for v in old
            if v.group_chat_id and v.group_message_id
        ]
        ballots = await load_ballots(session, int(vote.id))
        text = render_choice_html(vote, ballots)
        labels = [opt["label"] for opt in parse_options(vote.options_json)]
        try:
            sent = await bot.send_message(
                int(chat.chat_id),
                text,
                reply_markup=choice_vote_kb(int(vote.id), labels),
            )
        except Exception:
            logger.exception("choice vote send failed")
            await session.rollback()
            await callback.answer("Не смог написать в чат тусовки.", show_alert=True)
            return
        vote.group_chat_id = int(chat.chat_id)
        vote.group_message_id = int(sent.message_id)
        await session.commit()
    await state.clear()
    await safe_edit_text(callback.message, "Выбор запущен в чате тусовки.")
    for chat_id, message_id in old_msgs:
        try:
            await bot.edit_message_text(
                "🗳 Этот выбор снят — запущен новый.",
                chat_id=int(chat_id),
                message_id=int(message_id),
                reply_markup=None,
            )
        except Exception:
            logger.debug("old choice card edit failed", exc_info=True)
    await callback.answer("Голосование в чате")


@router.callback_query(F.data.startswith("pd:vc:"))
async def cb_cancel_vote(callback: CallbackQuery, bot: Bot) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    vote_id = int(callback.data.rsplit(":", 1)[-1])
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        vote, err = await cancel_choice_vote(session, vote_id, user)
        if vote is None:
            await callback.answer(err or "Нельзя.", show_alert=True)
            return
        chat_id, message_id = vote.group_chat_id, vote.group_message_id
        text = render_choice_html(vote, await load_ballots(session, int(vote.id)))
        crew = await session.get(Crew, int(vote.crew_id))
        await session.commit()
        if crew is not None:
            await _show_list(callback, session, user, crew)
    if chat_id and message_id:
        try:
            await bot.edit_message_text(
                text, chat_id=int(chat_id), message_id=int(message_id), reply_markup=None
            )
        except Exception:
            logger.debug("cancel choice edit failed", exc_info=True)
    await callback.answer("Выбор снят")


@router.callback_query(F.data.regexp(r"^pc:\d+:\d+$"))
async def cb_ballot(callback: CallbackQuery, bot: Bot) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    _, vote_s, idx_s = callback.data.split(":")
    vote_id, index = int(vote_s), int(idx_s)
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        from app.db.models import ProgramChoiceVote

        vote = await session.get(ProgramChoiceVote, vote_id)
        if vote is None or vote.status != "open":
            await callback.answer("Голосование уже закрыто.", show_alert=True)
            return
        if (
            callback.message.chat.id != vote.group_chat_id
            or callback.message.message_id != vote.group_message_id
        ):
            await callback.answer("Это не актуальное голосование.", show_alert=True)
            return
        options = parse_options(vote.options_json)
        if not (0 <= index < len(options)):
            await callback.answer("Нет такого варианта.", show_alert=True)
            return
        cast = await cast_choice_ballot(session, vote_id, int(user.id), options[index]["key"])
        if not cast.get("ok"):
            await callback.answer(str(cast.get("error") or "Не вышло."), show_alert=True)
            return
        fin = await finalize_choice_vote(session, vote_id)
        await session.commit()
    async with SessionLocal() as session:
        fin2 = await finalize_choice_vote(session, vote_id)
        await session.commit()
    shown = fin2 if fin2.get("text") else fin
    kb = None
    if not shown.get("closed"):
        labels = [label for _, label in (shown.get("option_labels") or [])]
        if not labels:
            labels = [opt["label"] for opt in options]
        kb = choice_vote_kb(vote_id, labels)
    try:
        await bot.edit_message_text(
            str(shown.get("text") or ""),
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
            reply_markup=kb,
        )
    except Exception:
        logger.debug("choice ballot edit failed", exc_info=True)
    if shown.get("closed"):
        await callback.answer("Выбор закрыт")
    else:
        await callback.answer("Голос учтён")


@router.callback_query(F.data.regexp(r"^pde:ok:\d+$"))
async def cb_posted_accept(callback: CallbackQuery) -> None:
    """«Принять» on a posted draft card — apply, including schedule_mode."""
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    if callback.message is None:
        return
    draft_id = int(callback.data.rsplit(":", 1)[-1])
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft = await get_program_draft(session, draft_id)
        if draft is None or draft.crew_id is None:
            await callback.answer("Черновик не найден.", show_alert=True)
            return
        if not await _can_touch_posted(session, user, draft, callback.message.chat.type):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        if draft.status != "open":
            await callback.answer("Черновик уже закрыт.", show_alert=True)
            return
        result = await apply_program_draft_to_crew(
            session,
            draft,
            int(draft.crew_id),
            int(user.id),
            user=user,
            allow_group=True,
        )
        if not result.get("ok"):
            await callback.answer(str(result.get("error") or "Не вышло."), show_alert=True)
            return
        await session.commit()
        text = ui.esc(str(result.get("message") or "Программа обновлена."))
    try:
        await callback.message.edit_text(f"{ui.ICO_DONE} {text}", parse_mode="HTML")
    except Exception:
        logger.debug("accept card edit failed", exc_info=True)
    await callback.answer("Принято")


@router.callback_query(F.data.regexp(r"^pde:ed:\d+$"))
async def cb_posted_edit(callback: CallbackQuery) -> None:
    """«Править» starts a short edit thread on this draft."""
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    if callback.message is None:
        return
    draft_id = int(callback.data.rsplit(":", 1)[-1])
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft = await get_program_draft(session, draft_id)
        if draft is None:
            await callback.answer("Черновик не найден.", show_alert=True)
            return
        if not await _can_touch_posted(session, user, draft, callback.message.chat.type):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        if draft.status != "open":
            await callback.answer("Черновик уже закрыт.", show_alert=True)
            return
        version = int(draft.version or 1)
        name = draft.name or "вариант"
        private = callback.message.chat.type not in _GROUP
        prompt = (
            f"Что поменять в «{ui.esc(name)}» (версия {version})?\n"
            "Напиши правку ответом на это сообщение."
        )
        try:
            sent = await callback.message.reply(prompt, parse_mode="HTML")
        except Exception:
            logger.debug("edit prompt failed", exc_info=True)
            await callback.answer("Не смог спросить в чате.", show_alert=True)
            return
        from app.services.program_draft_edit import open_edit_session

        root = int(draft.message_id or callback.message.message_id)
        await open_edit_session(
            session,
            draft_id=int(draft.id),
            chat_id=int(callback.message.chat.id),
            user_id=int(user.id),
            message_ids=[root, int(callback.message.message_id), int(sent.message_id)],
            awaiting=private,
            root_message_id=root,
        )
        await session.commit()
    await callback.answer("Напиши, что поменять")


@router.callback_query(F.data.regexp(r"^pde:un:\d+$"))
async def cb_posted_undo(callback: CallbackQuery) -> None:
    if not await _guard_user(callback) or callback.data is None or callback.from_user is None:
        return
    if callback.message is None:
        return
    draft_id = int(callback.data.rsplit(":", 1)[-1])
    async with SessionLocal() as session:
        user = await _db_user(session, callback.from_user)
        draft = await get_program_draft(session, draft_id)
        if draft is None:
            await callback.answer("Черновик не найден.", show_alert=True)
            return
        if not await _can_touch_posted(session, user, draft, callback.message.chat.type):
            await callback.answer("Нет доступа.", show_alert=True)
            return
        from app.services.program_draft_edit import (
            render_posted_draft_html,
            undo_named_draft,
        )
        from app.keyboards.drafts import posted_draft_kb

        result = await undo_named_draft(session, draft, int(user.id))
        if not result.get("ok"):
            await callback.answer(str(result.get("error") or "Нечего возвращать."), show_alert=True)
            return
        fresh = await get_program_draft(session, int(draft.id))
        html = render_posted_draft_html(
            fresh or draft,
            change=str(result.get("summary") or ""),
            conflict=None,
        )
        markup = posted_draft_kb(
            int(draft.id),
            can_undo=int((fresh or draft).version or 1) > 1,
        )
    try:
        await callback.message.edit_text(html, reply_markup=markup, parse_mode="HTML")
    except Exception:
        logger.debug("undo card edit failed", exc_info=True)
    await callback.answer("Вернул прошлую версию")


async def _can_touch_posted(session, user: User, draft: ProgramDraft, chat_type: ChatType) -> bool:
    from app.services.program_draft_edit import can_edit_named_draft

    return await can_edit_named_draft(
        session,
        draft,
        user,
        in_group=chat_type in _GROUP,
    )
