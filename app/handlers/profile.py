from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app import ui_copy as ui
from app.db.models import LogLevel, TrainingPhase
from app.db.session import SessionLocal
from app.filters import PrivateChat
from app.keyboards import (
    main_menu,
    profile_ai_kb,
    profile_ai_memory_kb,
    profile_kb,
    profile_persona_kb,
    profile_progress_kb,
    profile_ranks_kb,
    profile_reset_confirm_kb,
)
from app.services.coach_delivery import format_nn_status_line
from app.services.metrics_log import log_body_weight
from app.services.nn_client import get_nn_status
from app.services.progression import PHASE_LABELS, phase_from_experience
from app.services.strength_levels import (
    collect_athlete_levels,
    format_ranks_absolute,
    format_ranks_by_exercise,
    format_ranks_overall,
    format_ranks_titles,
    load_std_map,
    profile_progress_lines,
)
from app.services.users import can_open_admin, effective_experience_months, get_or_create_user, reset_own_training_data, set_experience_months
from app.services.user_actions import log_action
from app.states import ProfileSG

router = Router(name="profile")
router.message.filter(PrivateChat())
router.callback_query.filter(PrivateChat())


async def _require_user(message: Message):
    if message.from_user is None:
        return None
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            await message.answer(
                "Сначала познакомься с тренером — просто напиши мне."
            )
            return None
        return user


async def _require_user_cb(callback: CallbackQuery):
    if callback.from_user is None:
        return None
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            await callback.answer("Сначала /start", show_alert=True)
            return None
        return user


def _log_level_label(level: LogLevel | str | None) -> str:
    value = level.value if isinstance(level, LogLevel) else (level or LogLevel.minimal.value)
    name = ui.LOG_LEVEL_LABELS.get(value, value)
    hint = ui.LOG_LEVEL_HINTS.get(value, "")
    return f"{name} ({hint})" if hint else name


def _profile_text(user, *, nn_line: str | None = None) -> str:
    height = f"{user.height_cm:g} см" if user.height_cm else "—"
    exp = effective_experience_months(user)
    months = exp if exp is not None else "—"
    if user.is_admin:
        role = "полный админ"
    elif user.is_program_admin:
        role = "админ программы"
    else:
        role = "нет"
    log_level = getattr(user, "log_level", None) or LogLevel.minimal
    sex = getattr(user, "sex", None)
    sex_label = "Ж" if sex == "female" else ("М" if sex == "male" else "не указан")
    age = getattr(user, "age", None)
    age_s = str(age) if age else "—"
    lines = [
        f"{ui.b(ui.BTN_PROFILE)}",
        f"Имя: {ui.b(user.display_name)}",
        f"Код: {ui.b(user.short_code)}",
        f"Возраст: {ui.b(age_s)}",
        f"Вес: {ui.b(f'{user.body_weight:g} кг') if user.body_weight else ui.b('—')}",
        f"Рост: {ui.b(height)}",
        f"Стаж: {ui.b(f'{months} мес')}",
        f"Пол (для уровней): {ui.b(sex_label)}",
        f"Фаза: {ui.b(PHASE_LABELS[user.phase])}",
        f"Лог: {ui.b(_log_level_label(log_level))}",
        f"Админка: {ui.b(role)}",
    ]
    if nn_line:
        lines.append(nn_line)
    sess = bool(getattr(user, "ai_session_enabled", True))
    week = bool(getattr(user, "ai_week_enabled", True))
    dest = getattr(user, "ai_dest", None) or "both"
    dest_label = ui.AI_DEST_LABELS.get(dest, dest)
    lines.append(
        f"ИИ: тренировка {'вкл' if sess else 'выкл'} · "
        f"неделя {'вкл' if week else 'выкл'} · {dest_label}"
    )
    return "\n".join(lines)


def _ai_settings_text(user, *, memory_n: int = 0) -> str:
    sess = bool(getattr(user, "ai_session_enabled", True))
    week = bool(getattr(user, "ai_week_enabled", True))
    dest = getattr(user, "ai_dest", None) or "both"
    return (
        f"{ui.BTN_PROFILE_AI}\n\n"
        f"Разбор тренировки (после зала): {'вкл' if sess else 'выкл'}\n"
        f"Недельный разбор: {'вкл' if week else 'выкл'}\n"
        f"Куда слать: {ui.AI_DEST_LABELS.get(dest, dest)}\n"
        f"Память тренера: {memory_n} заметок\n\n"
        "Общий чат видят все участники — включай group/both только если ок.\n"
        "В общий чат разборы уходят одной сводкой (вечер / воскресенье), не по одному.\n"
        f"«{ui.BTN_PROFILE_AI_MEMORY}» — личные факты для ИИ (травмы, цели). "
        "В личке тренер может их упоминать; в общем чате — только учитывать молча, "
        "без огласки."
    )


def _memory_screen_text(items: list[tuple[int, str]]) -> str:
    lines = [
        f"{ui.BTN_PROFILE_AI_MEMORY}\n",
        "Сюда можно писать чувствительное: болячки, ограничения, цели.\n\n"
        "• Личный чат и личные разборы — ИИ может опираться и упоминать.\n"
        "• Общий чат (командные сводки) — ИИ может учесть в советах, "
        "но не должен оглашать эти факты публично.\n"
        "• «Очистить диалог» в меню ИИ память не трогает.\n",
    ]
    if not items:
        lines.append(
            "Пока пусто — добавь, например: «болит правое плечо» или «цель — сила»."
        )
    else:
        lines.append("Нажми на заметку, чтобы удалить:")
        for i, (_mid, text) in enumerate(items, 1):
            lines.append(f"{i}. {text}")
    return "\n".join(lines)


async def _nn_line() -> str:
    return format_nn_status_line(await get_nn_status())


async def _persona_title_for(user) -> str:
    from app.services.personas import resolve_persona

    async with SessionLocal() as session:
        pv = await resolve_persona(session, kind="chat", user_id=user.id)
    if getattr(user, "persona_slug", None):
        return pv.title
    return f"{pv.title} (деф.)"


async def _profile_settings_kb(user):
    log_level = getattr(user, "log_level", None) or LogLevel.minimal
    title = await _persona_title_for(user)
    return profile_kb(
        user.phase,
        log_level,
        sex=getattr(user, "sex", None),
        persona_title=title,
    )


@router.message(Command("profile"))
@router.message(F.text == ui.BTN_PROFILE)
async def show_profile(message: Message, state: FSMContext) -> None:
    await state.clear()
    user = await _require_user(message)
    if not user:
        return
    log_level = getattr(user, "log_level", None) or LogLevel.minimal
    nn_line = await _nn_line()
    await message.answer(
        _profile_text(user, nn_line=nn_line) + "\n\nФаза, пол и детализация лога — кнопки ниже.\n"
        "Имя / код / возраст — кнопки. Вес: /weight · Стаж: /experience",
        reply_markup=main_menu(user=user),
    )
    await message.answer(
        "Настройки профиля:",
        reply_markup=await _profile_settings_kb(user),
    )


@router.callback_query(F.data.startswith("profile:phase:"))
async def set_phase(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.data is None:
        return
    phase_value = callback.data.split(":")[-1]
    try:
        phase = TrainingPhase(phase_value)
    except ValueError:
        await callback.answer("Неизвестная фаза")
        return

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        user.phase = phase
        await session.commit()
        uid = user.id
        log_level = getattr(user, "log_level", None) or LogLevel.minimal
        sex = getattr(user, "sex", None)
        text = _profile_text(user, nn_line=await _nn_line())

    await log_action(uid, "profile.phase", detail=phase.value)
    if callback.message:
        await callback.message.edit_text(
            text + "\n\nФаза, пол и детализация лога — кнопки ниже.",
            reply_markup=await _profile_settings_kb(user),
        )
    await callback.answer("Фаза сохранена")


@router.callback_query(F.data.startswith("profile:log:"))
async def set_log_level(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.data is None:
        return
    raw = callback.data.split(":")[-1]
    try:
        level = LogLevel(raw)
    except ValueError:
        await callback.answer("Неизвестный уровень")
        return

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        user.log_level = level
        await session.commit()
        uid = user.id
        text = _profile_text(user, nn_line=await _nn_line())
        phase = user.phase
        sex = getattr(user, "sex", None)

    await log_action(uid, "profile.log_level", detail=level.value)
    if callback.message:
        await callback.message.edit_text(
            text + "\n\nФаза, пол и детализация лога — кнопки ниже.",
            reply_markup=await _profile_settings_kb(user),
        )
    await callback.answer(f"Лог: {ui.LOG_LEVEL_LABELS.get(level.value, level.value)}")


@router.callback_query(F.data.startswith("profile:sex:"))
async def set_sex(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.data is None or callback.message is None:
        return
    sex = callback.data.split(":")[-1]
    if sex not in {"male", "female"}:
        await callback.answer("Некорректно")
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        user.sex = sex
        await session.commit()
        uid = user.id
        log_level = getattr(user, "log_level", None) or LogLevel.minimal
        text = _profile_text(user, nn_line=await _nn_line())
        phase = user.phase
    await log_action(uid, "profile.sex", detail=sex)
    await callback.message.edit_text(
        text + "\n\nФаза, пол и детализация лога — кнопки ниже.",
        reply_markup=await _profile_settings_kb(user),
    )
    await callback.answer("Пол сохранён")


@router.callback_query(F.data == "profile:progress")
async def profile_progress(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            await callback.answer("Сначала /start", show_alert=True)
            return
        text = await profile_progress_lines(session, user)
    if len(text) > 4000:
        text = text[:3990] + "…"
    await callback.message.edit_text(text, reply_markup=profile_progress_kb())
    await callback.answer()


async def _render_ranks(
    callback: CallbackQuery,
    *,
    tab: str,
    page: int = 0,
    crew_id: int | None = None,
) -> None:
    if callback.from_user is None or callback.message is None:
        return
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew, list_user_crews

        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            await callback.answer("Сначала /start", show_alert=True)
            return
        crews = await list_user_crews(session, user.id)
        if crew_id is not None and any(c.id == crew_id for c in crews):
            user.active_crew_id = crew_id
            await session.commit()
        else:
            await fix_active_crew(session, user)
            await session.commit()
        view_crew = user.active_crew_id
        athletes = await collect_athlete_levels(session, crew_id=view_crew)
        std_map = await load_std_map(session)
        attend_rows = None
        if tab == "attend":
            from app.services.streaks import collect_attendance_ranks

            attend_rows = await collect_attendance_ranks(session, crew_id=view_crew)
        viewer_id = user.id
        crew_name = next(
            (c.name for c in crews if c.id == view_crew), "Тусовка"
        )

    pages = 1
    if tab == "ex":
        text, pages = format_ranks_by_exercise(
            athletes, viewer_id=viewer_id, page=page
        )
    elif tab == "titles":
        text, pages = format_ranks_titles(athletes, viewer_id=viewer_id, page=page)
    elif tab == "abs":
        text = format_ranks_absolute(athletes, viewer_id=viewer_id)
        page = 0
    elif tab == "attend":
        from app.services.streaks import format_ranks_attendance

        text = format_ranks_attendance(attend_rows or [], viewer_id=viewer_id)
        page = 0
    else:
        text = format_ranks_overall(
            athletes, viewer_id=viewer_id, std_map=std_map
        )
        tab = "overall"
        page = 0

    header = f"Тусовка: {crew_name}\n\n"
    text = header + text
    if len(text) > 4000:
        text = text[:3990] + "…"
    await callback.message.edit_text(
        text,
        reply_markup=profile_ranks_kb(
            tab=tab,
            page=page,
            pages=pages,
            crews=crews,
            active_crew_id=view_crew,
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("profile:ranks:crew:"))
async def profile_ranks_switch_crew(callback: CallbackQuery) -> None:
    if callback.data is None:
        return
    # profile:ranks:crew:{id}:{tab}:{page}
    parts = callback.data.split(":")
    try:
        cid = int(parts[3])
        tab = parts[4] if len(parts) > 4 else "overall"
        page = int(parts[5]) if len(parts) > 5 else 0
    except (IndexError, ValueError):
        await callback.answer("Ошибка", show_alert=True)
        return
    await _render_ranks(callback, tab=tab, page=page, crew_id=cid)


@router.callback_query(F.data == "profile:ranks")
@router.callback_query(F.data == "profile:ranks:overall")
async def profile_ranks_overall(callback: CallbackQuery) -> None:
    await _render_ranks(callback, tab="overall")


@router.callback_query(F.data == "profile:ranks:abs")
@router.callback_query(F.data.startswith("profile:ranks:abs:"))
async def profile_ranks_abs(callback: CallbackQuery) -> None:
    await _render_ranks(callback, tab="abs")


@router.callback_query(F.data == "profile:ranks:attend")
@router.callback_query(F.data.startswith("profile:ranks:attend:"))
async def profile_ranks_attend(callback: CallbackQuery) -> None:
    await _render_ranks(callback, tab="attend")


@router.callback_query(F.data.startswith("profile:ranks:ex"))
async def profile_ranks_ex(callback: CallbackQuery) -> None:
    page = 0
    if callback.data and callback.data.startswith("profile:ranks:ex:"):
        try:
            page = int(callback.data.rsplit(":", 1)[-1])
        except ValueError:
            page = 0
    await _render_ranks(callback, tab="ex", page=page)


@router.callback_query(F.data.startswith("profile:ranks:titles"))
async def profile_ranks_titles(callback: CallbackQuery) -> None:
    page = 0
    if callback.data and callback.data.startswith("profile:ranks:titles:"):
        try:
            page = int(callback.data.rsplit(":", 1)[-1])
        except ValueError:
            page = 0
    await _render_ranks(callback, tab="titles", page=page)


@router.callback_query(F.data == "profile:home")
async def profile_home_cb(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            await callback.answer("Сначала /start", show_alert=True)
            return
        text = _profile_text(user, nn_line=await _nn_line())
    await callback.message.edit_text(
        text + "\n\nФаза, пол и детализация лога — кнопки ниже.\n"
        "Вес: /weight · Стаж: /experience",
        reply_markup=await _profile_settings_kb(user),
    )
    await callback.answer()


@router.callback_query(F.data == "profile:persona")
async def profile_persona_menu(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    from app.services.personas import list_personas, persona_view

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            await callback.answer("Сначала /start", show_alert=True)
            return
        rows = await list_personas(session, include_inactive=False)
        entries = [
            {"slug": r.slug, "title": persona_view(r).title} for r in rows
        ]
        cur = (user.persona_slug or "").strip() or None
    await callback.message.edit_text(
        "Стиль тренера — тон ответов ИИ в личке.\n"
        "«По умолчанию»: для Ж — bestie, иначе общий дефолт.",
        reply_markup=profile_persona_kb(entries, current_slug=cur),
    )
    await callback.answer()


@router.callback_query(F.data == "profile:persona:clear")
async def profile_persona_clear(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    from app.services.personas import set_user_persona

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        await set_user_persona(session, user.id, None)
        user.persona_slug = None
        text = _profile_text(user, nn_line=await _nn_line())
    await log_action(user.id, "profile.persona", detail="default")
    await callback.message.edit_text(
        text + "\n\nФаза, пол и детализация лога — кнопки ниже.",
        reply_markup=await _profile_settings_kb(user),
    )
    await callback.answer("Стиль: по умолчанию")


@router.callback_query(F.data.startswith("profile:persona:set:"))
async def profile_persona_set(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    slug = callback.data.split(":")[-1].strip()
    if not slug:
        await callback.answer("Пусто")
        return
    from app.services.personas import set_user_persona

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        try:
            await set_user_persona(session, user.id, slug)
            user.persona_slug = slug
        except ValueError as e:
            await callback.answer(str(e)[:180], show_alert=True)
            return
        text = _profile_text(user, nn_line=await _nn_line())
    await log_action(user.id, "profile.persona", detail=slug)
    await callback.message.edit_text(
        text + "\n\nФаза, пол и детализация лога — кнопки ниже.",
        reply_markup=await _profile_settings_kb(user),
    )
    await callback.answer(f"Стиль: {slug}")


@router.callback_query(F.data == "profile:ai")
async def profile_ai_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    await state.clear()
    from app.services.nn_memory import memory_count

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            await callback.answer("Сначала /start", show_alert=True)
            return
        mem_n = await memory_count(session, user.id)
        text = _ai_settings_text(user, memory_n=mem_n)
        sess = bool(getattr(user, "ai_session_enabled", True))
        week = bool(getattr(user, "ai_week_enabled", True))
        dest = getattr(user, "ai_dest", None) or "both"
    await callback.message.edit_text(
        text, reply_markup=profile_ai_kb(session_on=sess, week_on=week, dest=dest)
    )
    await callback.answer()


async def _ai_menu_refresh(callback: CallbackQuery, user) -> None:
    from app.services.nn_memory import memory_count

    async with SessionLocal() as session:
        mem_n = await memory_count(session, user.id)
    text = _ai_settings_text(user, memory_n=mem_n)
    sess = bool(getattr(user, "ai_session_enabled", True))
    week = bool(getattr(user, "ai_week_enabled", True))
    dest = getattr(user, "ai_dest", None) or "both"
    await callback.message.edit_text(
        text, reply_markup=profile_ai_kb(session_on=sess, week_on=week, dest=dest)
    )


@router.callback_query(F.data == "profile:ai:sess")
async def profile_ai_toggle_session(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        user.ai_session_enabled = not bool(getattr(user, "ai_session_enabled", True))
        await session.commit()
        uid = user.id
        sess = bool(user.ai_session_enabled)
        await _ai_menu_refresh(callback, user)
    await log_action(uid, "profile.ai", detail=f"session={'on' if sess else 'off'}")
    await callback.answer("Сохранено")


@router.callback_query(F.data == "profile:ai:week")
async def profile_ai_toggle_week(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        user.ai_week_enabled = not bool(getattr(user, "ai_week_enabled", True))
        await session.commit()
        uid = user.id
        week = bool(user.ai_week_enabled)
        await _ai_menu_refresh(callback, user)
    await log_action(uid, "profile.ai", detail=f"week={'on' if week else 'off'}")
    await callback.answer("Сохранено")


@router.callback_query(F.data.startswith("profile:ai:dest:"))
async def profile_ai_set_dest(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    dest = callback.data.split(":")[-1]
    if dest not in {"dm", "group", "both"}:
        await callback.answer("?")
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        user.ai_dest = dest
        await session.commit()
        uid = user.id
        await _ai_menu_refresh(callback, user)
    await log_action(uid, "profile.ai", detail=f"dest={dest}")
    await callback.answer("Куда слать — сохранено")


@router.callback_query(F.data == "profile:ai:mem")
@router.callback_query(F.data == "profile:ai:mem:clear")
async def profile_ai_memory(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    await state.clear()
    from app.services.nn_memory import list_memory_rows

    confirm = callback.data.endswith(":clear")
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            await callback.answer("Сначала /start", show_alert=True)
            return
        items = await list_memory_rows(session, user.id)
    text = _memory_screen_text(items)
    if confirm and items:
        text += "\n\n" + ui.confirm_screen(
            title="Очистить всю память?",
            lines=["Все сохранённые заметки коуча будут удалены."],
        )
    await callback.message.edit_text(
        text,
        reply_markup=profile_ai_memory_kb(items, confirm_clear=confirm),
    )
    await callback.answer()


@router.callback_query(F.data == "profile:ai:mem:add")
async def profile_ai_memory_add(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _require_user_cb(callback)
    if not user:
        return
    await state.set_state(ProfileSG.add_coach_memory)
    await callback.message.answer(
        "Напиши заметку для тренера одним сообщением "
        "(например: «болит правое плечо» или «не давать советы по диете»).\n"
        "До ~400 символов."
    )
    await callback.answer()


@router.message(ProfileSG.add_coach_memory)
async def profile_ai_memory_save(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    note = (message.text or "").strip()
    if len(note) < 2:
        await message.answer("Слишком коротко — напиши нормальную заметку.")
        return
    from app.services.nn_memory import add_memory, list_memory_rows

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        saved = await add_memory(session, user.id, note)
        items = await list_memory_rows(session, user.id)
        uid = user.id
    await log_action(uid, "profile.ai_memory", detail=saved[:80])
    await state.clear()
    await message.answer(
        f"Сохранил: {saved}\n\n{_memory_screen_text(items)}",
        reply_markup=profile_ai_memory_kb(items),
    )


@router.callback_query(F.data.startswith("profile:ai:mem:del:"))
async def profile_ai_memory_del(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    try:
        mid = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("?")
        return
    from app.services.nn_memory import delete_memory, list_memory_rows

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        ok = await delete_memory(session, user.id, mid)
        items = await list_memory_rows(session, user.id)
        uid = user.id
    if ok:
        await log_action(uid, "profile.ai_memory", detail=f"del:{mid}")
    await callback.message.edit_text(
        _memory_screen_text(items),
        reply_markup=profile_ai_memory_kb(items),
    )
    await callback.answer("Удалено" if ok else "Уже нет")


@router.callback_query(F.data == "profile:ai:mem:clearok")
async def profile_ai_memory_clear(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    from app.services.nn_memory import clear_memories, list_memory_rows

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        n = await clear_memories(session, user.id)
        items = await list_memory_rows(session, user.id)
        uid = user.id
    await log_action(uid, "profile.ai_memory", detail=f"clear:{n}")
    await callback.message.edit_text(
        _memory_screen_text(items),
        reply_markup=profile_ai_memory_kb(items),
    )
    await callback.answer(f"Очищено ({n})")


@router.callback_query(F.data == "profile:reset")
async def profile_reset_ask(callback: CallbackQuery) -> None:
    if callback.message is None:
        return
    await callback.message.edit_text(
        ui.confirm_screen(
            title="Обнулить только свои данные?",
            lines=[
                "• все тренировки и подходы",
                "• автоподбор весов / состояния",
                "• история веса тела",
                "• заметки к упражнениям",
                "• диалог с нейросетью",
            ],
            footer=(
                "Останется: имя, код, вес/рост/стаж/фаза, "
                "настройки лога и роли.\n"
                "Чужие данные и программа не трогаются."
            ),
        ),
        reply_markup=profile_reset_confirm_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "profile:resetok")
async def profile_reset_ok(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            await callback.answer("Сначала /start", show_alert=True)
            return
        stats = await reset_own_training_data(session, user.id)
        uid = user.id
        log_level = getattr(user, "log_level", None) or LogLevel.minimal
        text = _profile_text(user, nn_line=await _nn_line())
        phase = user.phase
        sex = getattr(user, "sex", None)
        show_admin = can_open_admin(user)
    await log_action(uid, "profile.reset")
    await callback.message.edit_text(
        "Готово, данные обнулены.\n"
        f"Сессий: {stats['sessions']}, "
        f"состояний: {stats['exercise_states']}, "
        f"логов веса: {stats['body_weight_logs']}, "
        f"заметок: {stats['note_logs']}.\n\n"
        + text
        + "\n\nФаза, пол и детализация лога — кнопки ниже.",
        reply_markup=await _profile_settings_kb(user),
    )
    await callback.message.answer(
        "Можно начинать с чистого листа.",
        reply_markup=main_menu(user=user),
    )
    await callback.answer("Обнулено")


@router.callback_query(F.data == "profile:edit:name")
async def profile_edit_name_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _require_user_cb(callback)
    if not user:
        return
    await state.set_state(ProfileSG.edit_name)
    await callback.message.answer(f"Сейчас имя: {user.display_name}\nПришли новое имя:")
    await callback.answer()


@router.message(ProfileSG.edit_name)
async def profile_save_name(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    name = (message.text or "").strip()
    if len(name) < 1:
        await message.answer("Нужно имя.")
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        user.display_name = name[:64]
        await session.commit()
        uid = user.id
        show_admin = can_open_admin(user)
        text = _profile_text(user, nn_line=await _nn_line())
        log_level = getattr(user, "log_level", None) or LogLevel.minimal
        phase = user.phase
        sex = getattr(user, "sex", None)
    await log_action(uid, "profile.name", detail=name[:64])
    await state.clear()
    await message.answer(
        f"Имя обновлено.\n\n{text}",
        reply_markup=main_menu(user=user),
    )
    await message.answer(
        "Настройки профиля:",
        reply_markup=await _profile_settings_kb(user),
    )


@router.callback_query(F.data == "profile:edit:code")
async def profile_edit_code_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _require_user_cb(callback)
    if not user:
        return
    await state.set_state(ProfileSG.edit_code)
    await callback.message.answer(
        f"Сейчас код: {user.short_code}\nПришли новый код (1–4 символа):"
    )
    await callback.answer()


@router.message(ProfileSG.edit_code)
async def profile_save_code(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    code = (message.text or "").strip().upper()
    if not (1 <= len(code) <= 4):
        await message.answer("Код 1–4 символа.")
        return

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        user.short_code = code
        await session.commit()
        uid = user.id
        show_admin = can_open_admin(user)
        text = _profile_text(user, nn_line=await _nn_line())
        log_level = getattr(user, "log_level", None) or LogLevel.minimal
        phase = user.phase
        sex = getattr(user, "sex", None)
    await log_action(uid, "profile.code", detail=code)
    await state.clear()
    await message.answer(
        f"Код обновлён: {code}\n\n{text}",
        reply_markup=main_menu(user=user),
    )
    await message.answer(
        "Настройки профиля:",
        reply_markup=await _profile_settings_kb(user),
    )


@router.callback_query(F.data == "profile:edit:age")
async def profile_edit_age_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _require_user_cb(callback)
    if not user:
        return
    cur = getattr(user, "age", None)
    await state.set_state(ProfileSG.edit_age)
    await callback.message.answer(
        f"Сейчас возраст: {cur if cur else '—'}\nПришли возраст числом:"
    )
    await callback.answer()


@router.message(ProfileSG.edit_age)
async def profile_save_age(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    try:
        age = int((message.text or "").strip())
        if not (10 <= age <= 100):
            raise ValueError
    except ValueError:
        await message.answer("Возраст числом от 10 до 100.")
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        user.age = age
        await session.commit()
        uid = user.id
        show_admin = can_open_admin(user)
        text = _profile_text(user, nn_line=await _nn_line())
        log_level = getattr(user, "log_level", None) or LogLevel.minimal
        phase = user.phase
        sex = getattr(user, "sex", None)
    await log_action(uid, "profile.age", detail=str(age))
    await state.clear()
    await message.answer(
        f"Возраст обновлён: {age}\n\n{text}",
        reply_markup=main_menu(user=user),
    )
    await message.answer(
        "Настройки профиля:",
        reply_markup=await _profile_settings_kb(user),
    )


@router.callback_query(F.data == "profile:edit:weight")
async def profile_edit_weight_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _require_user_cb(callback)
    if not user:
        return
    cur = f"{user.body_weight:g} кг" if user.body_weight else "—"
    await state.set_state(ProfileSG.edit_weight)
    await callback.message.answer(
        f"Сейчас вес: {cur}\nПришли новый вес тела в кг (например 82.5):"
    )
    await callback.answer()


@router.callback_query(F.data == "profile:edit:height")
async def profile_edit_height_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _require_user_cb(callback)
    if not user:
        return
    cur = f"{user.height_cm:g} см" if user.height_cm else "—"
    await state.set_state(ProfileSG.edit_height)
    await callback.message.answer(
        f"Сейчас рост: {cur}\nПришли рост в см (например 178):"
    )
    await callback.answer()


@router.message(ProfileSG.edit_height)
async def profile_save_height(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    try:
        height = float((message.text or "").strip().replace(",", "."))
        if not (120 < height < 250):
            raise ValueError
    except ValueError:
        await message.answer("Рост в см числом, например 178.")
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        user.height_cm = height
        await session.commit()
        uid = user.id
        text = _profile_text(user, nn_line=await _nn_line())
    await log_action(uid, "profile.height", detail=f"{height:g} см")
    await state.clear()
    await message.answer(
        f"Рост обновлён: {height:g} см\n\n{text}",
        reply_markup=main_menu(user=user),
    )
    await message.answer(
        "Настройки профиля:",
        reply_markup=await _profile_settings_kb(user),
    )


@router.message(Command("weight"))
async def cmd_weight(message: Message, state: FSMContext) -> None:
    user = await _require_user(message)
    if not user:
        return
    await state.set_state(ProfileSG.edit_weight)
    await message.answer("Новый вес тела в кг:")


@router.message(ProfileSG.edit_weight)
async def save_weight(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    try:
        weight = float((message.text or "").replace(",", "."))
        if not (30 < weight < 300):
            raise ValueError
    except ValueError:
        await message.answer("Например 82.5")
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        user.body_weight = weight
        await log_body_weight(session, user.id, weight)
        await session.commit()
        uid = user.id
        text = _profile_text(user, nn_line=await _nn_line())
        show_admin = can_open_admin(user)
    await log_action(uid, "profile.weight", detail=f"{weight:g} кг")
    await state.clear()
    await message.answer(
        f"Вес обновлён: {weight:g} кг\n\n{text}",
        reply_markup=main_menu(user=user),
    )
    await message.answer(
        "Настройки профиля:",
        reply_markup=await _profile_settings_kb(user),
    )


@router.message(Command("experience"))
async def cmd_experience(message: Message, state: FSMContext) -> None:
    user = await _require_user(message)
    if not user:
        return
    await state.set_state(ProfileSG.edit_experience)
    cur = effective_experience_months(user)
    cur_s = f"{cur} мес" if cur is not None else "не указан"
    await message.answer(
        f"Текущий стаж: <b>{cur_s}</b> (растёт сам с месяцами).\n"
        "Пришли актуальное число месяцев — отсчёт продолжится с сегодня:"
    )


@router.message(ProfileSG.edit_experience)
async def save_experience(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    try:
        months = int((message.text or "").strip())
        if months < 0 or months > 600:
            raise ValueError
    except ValueError:
        await message.answer("Целое число месяцев.")
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        set_experience_months(user, months)
        user.phase = phase_from_experience(months)
        await session.commit()
        uid = user.id
        phase = user.phase
        show_admin = can_open_admin(user)
    await log_action(uid, "profile.experience", detail=f"{months} мес")
    await state.clear()
    await message.answer(
        f"Стаж: {months} мес, фаза: {PHASE_LABELS[phase]}",
        reply_markup=main_menu(user=user),
    )
