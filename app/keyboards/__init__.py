from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

from app.db.models import Difficulty, LogLevel, TemplateExercise, TrainingPhase, UserExerciseState
from app.services.progression import PHASE_LABELS
from app import ui_copy as ui
from app.ui_buttons import ai, bad, btn, cta, ok


def main_menu(
    *,
    user: object | None = None,
    show_admin: bool = False,
    full_admin: bool | None = None,
) -> ReplyKeyboardMarkup:
    """Reply keyboard. Full admin sees «Админка», program admin — «Настройки»."""
    rows = [
        [KeyboardButton(text=ui.BTN_WORKOUT), KeyboardButton(text=ui.BTN_TODAY)],
        [KeyboardButton(text=ui.BTN_HISTORY), KeyboardButton(text=ui.BTN_PROGRAM)],
        [KeyboardButton(text=ui.BTN_PROFILE), KeyboardButton(text=ui.BTN_TENNIS)],
    ]
    if user is not None:
        from app.services.users import can_open_admin

        show_admin = can_open_admin(user)  # type: ignore[arg-type]
        if full_admin is None:
            full_admin = bool(getattr(user, "is_admin", False))
    if show_admin:
        label = ui.BTN_ADMIN if full_admin else ui.BTN_SETTINGS
        if full_admin:
            rows.append(
                [
                    KeyboardButton(text=label),
                    KeyboardButton(text=ui.BTN_ADM_CHAT_MENU),
                ]
            )
        else:
            rows.append([KeyboardButton(text=label)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def skip_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=ui.BTN_SKIP, callback_data="onb:skip_height")]]
    )


def phase_kb(current: TrainingPhase) -> InlineKeyboardMarkup:
    rows = []
    for phase in TrainingPhase:
        mark = "✓ " if phase == current else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}{PHASE_LABELS[phase]}",
                    callback_data=f"profile:phase:{phase.value}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def profile_kb(
    current_phase: TrainingPhase,
    current_log: LogLevel,
    *,
    sex: str | None = None,
    persona_title: str | None = None,
) -> InlineKeyboardMarkup:
    rows = []
    for phase in TrainingPhase:
        mark = "✓ " if phase == current_phase else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}{PHASE_LABELS[phase]}",
                    callback_data=f"profile:phase:{phase.value}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text="—— Детализация лога ——", callback_data="adm:noop")]
    )
    level_row = []
    for level in LogLevel:
        mark = "✓ " if level == current_log else ""
        label = ui.LOG_LEVEL_LABELS.get(level.value, level.value)
        level_row.append(
            InlineKeyboardButton(
                text=f"{mark}{label}",
                callback_data=f"profile:log:{level.value}",
            )
        )
    rows.append(level_row)
    male_m = "✓ " if sex == "male" else ""
    female_m = "✓ " if sex == "female" else ""
    rows.append(
        [
            InlineKeyboardButton(
                text=f"{male_m}Пол: М", callback_data="profile:sex:male"
            ),
            InlineKeyboardButton(
                text=f"{female_m}Пол: Ж", callback_data="profile:sex:female"
            ),
        ]
    )
    p_label = persona_title or "по умолчанию"
    if len(p_label) > 28:
        p_label = p_label[:25] + "…"
    rows.append(
        [
            InlineKeyboardButton(
                text=f"🎭 Стиль тренера: {p_label}",
                callback_data="profile:persona",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_PROFILE_EDIT_NAME, callback_data="profile:edit:name"
            ),
            InlineKeyboardButton(
                text=ui.BTN_PROFILE_EDIT_CODE, callback_data="profile:edit:code"
            ),
            InlineKeyboardButton(
                text=ui.BTN_PROFILE_EDIT_AGE, callback_data="profile:edit:age"
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_PROFILE_EDIT_WEIGHT, callback_data="profile:edit:weight"
            ),
            InlineKeyboardButton(
                text=ui.BTN_PROFILE_EDIT_HEIGHT, callback_data="profile:edit:height"
            ),
        ]
    )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_PROFILE_PROGRESS, callback_data="profile:progress")]
    )
    rows.append(
        [ai(ui.BTN_PROFILE_AI, "profile:ai")]
    )
    rows.append(
        [ai(ui.BTN_COACH, "coach:menu")]
    )
    rows.append(
        [bad(ui.BTN_PROFILE_RESET, "profile:reset")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def profile_progress_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=ui.BTN_PROFILE_RANKS, callback_data="profile:ranks"
                )
            ],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="profile:home")],
        ]
    )


def profile_ranks_kb(
    *,
    tab: str = "overall",
    page: int = 0,
    pages: int = 1,
    crews: list | None = None,
    active_crew_id: int | None = None,
) -> InlineKeyboardMarkup:
    """tab: overall | abs | ex | titles | attend. crews: list of Crew for switcher."""
    def _mark(name: str, label: str) -> str:
        return f"· {label} ·" if tab == name else label

    rows: list[list[InlineKeyboardButton]] = []
    if crews and len(crews) > 1:
        crew_row: list[InlineKeyboardButton] = []
        for c in crews[:4]:
            mark = "✓ " if active_crew_id == c.id else ""
            label = (c.name or f"#{c.id}")[:18]
            crew_row.append(
                InlineKeyboardButton(
                    text=f"{mark}{label}",
                    callback_data=f"profile:ranks:crew:{c.id}:{tab}:{page}",
                )
            )
        rows.append(crew_row)
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text=_mark("overall", ui.BTN_RANKS_OVERALL),
                    callback_data="profile:ranks:overall",
                ),
                InlineKeyboardButton(
                    text=_mark("abs", ui.BTN_RANKS_ABS),
                    callback_data="profile:ranks:abs",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=_mark("ex", ui.BTN_RANKS_BY_EX),
                    callback_data="profile:ranks:ex:0",
                ),
                InlineKeyboardButton(
                    text=_mark("titles", ui.BTN_RANKS_TITLES),
                    callback_data="profile:ranks:titles:0",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=_mark("attend", ui.BTN_RANKS_ATTEND),
                    callback_data="profile:ranks:attend",
                ),
            ],
        ]
    )
    if tab in {"ex", "titles"} and pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton(
                    text=ui.ICO_PREV,
                    callback_data=f"profile:ranks:{tab}:{page - 1}",
                )
            )
        if page + 1 < pages:
            nav.append(
                InlineKeyboardButton(
                    text=ui.ICO_NEXT,
                    callback_data=f"profile:ranks:{tab}:{page + 1}",
                )
            )
        if nav:
            rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_BACK, callback_data="profile:progress"
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def profile_reset_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                bad(ui.BTN_PROFILE_RESET_OK, "profile:resetok"),
                btn(ui.BTN_CANCEL, "profile:home"),
            ]
        ]
    )


def profile_ai_kb(
    *,
    session_on: bool,
    week_on: bool,
    dest: str,
) -> InlineKeyboardMarkup:
    dest = dest if dest in {"dm", "group", "both"} else "both"
    s_mark = "✓ " if session_on else ""
    w_mark = "✓ " if week_on else ""
    rows = [
        [
            InlineKeyboardButton(
                text=f"{s_mark}Разбор тренировки: {'вкл' if session_on else 'выкл'}",
                callback_data="profile:ai:sess",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"{w_mark}Недельный разбор: {'вкл' if week_on else 'выкл'}",
                callback_data="profile:ai:week",
            )
        ],
        [InlineKeyboardButton(text="—— Куда слать ——", callback_data="adm:noop")],
    ]
    for key, label in (
        ("dm", "Личка с ботом"),
        ("group", "Общий чат"),
        ("both", "Личка + общий чат"),
    ):
        mark = "✓ " if dest == key else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}{label}", callback_data=f"profile:ai:dest:{key}"
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_PROFILE_AI_MEMORY, callback_data="profile:ai:mem"
            )
        ]
    )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="profile:home")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def profile_ai_memory_kb(
    items: list[tuple[int, str]], *, confirm_clear: bool = False
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for mid, text in items:
        label = text if len(text) <= 48 else text[:45] + "…"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🗑 {label}",
                    callback_data=f"profile:ai:mem:del:{mid}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_PROFILE_AI_MEM_ADD, callback_data="profile:ai:mem:add"
            )
        ]
    )
    if items:
        if confirm_clear:
            rows.append(
                [bad(ui.BTN_PROFILE_AI_MEM_CLEAR_OK, "profile:ai:mem:clearok")]
            )
        else:
            rows.append(
                [bad(ui.BTN_PROFILE_AI_MEM_CLEAR, "profile:ai:mem:clear")]
            )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="profile:ai")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def scale_1_5_kb(prefix: str, *, skip_label: str | None = None) -> InlineKeyboardMarkup:
    row = [
        InlineKeyboardButton(text=str(n), callback_data=f"{prefix}:{n}") for n in range(1, 6)
    ]
    rows = [row]
    if skip_label:
        rows.append([InlineKeyboardButton(text=skip_label, callback_data=f"{prefix}:skip")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def rpe_kb() -> InlineKeyboardMarkup:
    row1 = [InlineKeyboardButton(text=str(n), callback_data=f"wo:rpe:{n}") for n in range(1, 6)]
    row2 = [InlineKeyboardButton(text=str(n), callback_data=f"wo:rpe:{n}") for n in range(6, 11)]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            row1,
            row2,
            [
                InlineKeyboardButton(text=ui.BTN_SKIP, callback_data="wo:rpe:skip"),
                InlineKeyboardButton(text=ui.BTN_BACK, callback_data="wo:back"),
            ],
        ]
    )


def workout_mode_kb(
    *,
    has_today: bool,
    has_templates: bool = False,
    rotation_days: list | None = None,
    next_template_id: int | None = None,
) -> InlineKeyboardMarkup:
    rows = []
    if rotation_days:
        for tpl in rotation_days:
            mark = "➡️ " if next_template_id and tpl.id == next_template_id else ""
            rows.append(
                [btn(f"{mark}{tpl.name}", f"wo:rot:{tpl.id}")]
            )
    elif has_today:
        rows.append([cta(ui.BTN_MODE_TODAY, "wo:mode:today")])
    rows.append([btn(ui.BTN_MODE_NEW_DAY, "wo:mode:newday")])
    rows.append([btn(ui.BTN_MODE_FREE, "wo:mode:free")])
    if has_templates:
        rows.append([btn(ui.BTN_MODE_OTHER, "wo:mode:other")])
    rows.append([bad(ui.BTN_CANCEL, "wo:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def workout_templates_kb(templates: list) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"📋 {t.name}", callback_data=f"wo:tpl:{t.id}")]
        for t in templates
    ]
    rows.append([InlineKeyboardButton(text=ui.BTN_FROM_ARCHIVE, callback_data="wo:arch")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="wo:mode:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def workout_archive_kb(
    items: list, *, page: int = 0, back_cb: str = "wo:mode:back"
) -> InlineKeyboardMarkup:
    page_size = 8
    start = page * page_size
    chunk = items[start : start + page_size]
    rows: list[list] = []
    rows.extend(
        [InlineKeyboardButton(text=item.name, callback_data=f"wo:archpick:{item.id}")]
        for item in chunk
    )
    nav = []
    pages = max(1, (len(items) + page_size - 1) // page_size) if items else 1
    if page > 0:
        nav.append(InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"wo:archp:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"wo:archp:{page + 1}"))
    if nav:
        rows.append(nav)
    if not chunk:
        rows.append([InlineKeyboardButton(text="📭 Пул пуст — сфоткай тренажёр", callback_data="adm:noop")])
    rows.append([cta(ui.BTN_ARCH_PHOTO, "wo:archphoto")])
    rows.append([ok(ui.BTN_FINISH_WORKOUT, "wo:finish")])
    rows.append([btn(ui.BTN_BACK, back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def workout_replace_kb(
    candidates: list,
    *,
    page: int = 0,
    mode: str = "repl",
    scope: str = "archive",
) -> InlineKeyboardMarkup:
    """candidates: list of ReplaceCandidate (or objects with .archive and button label).

    scope: mine | archive — kept in paging callbacks.
    """
    from app.services.exercise_replace import candidate_button_label

    scope_key = "m" if (scope or "archive").startswith("m") else "a"
    pick_prefix = "wo:addpick" if mode in ("add_today", "add_prog", "arch") else "wo:replpick"
    if mode == "arch":
        back = "wo:archmenu"
    elif mode == "add_today":
        back = "wo:addtoday"
    elif mode == "add_prog":
        back = "wo:addprog"
    else:
        back = "wo:repl"
    page_size = 8
    start = page * page_size
    chunk = candidates[start : start + page_size]
    rows = [
        [
            InlineKeyboardButton(
                text=candidate_button_label(c),
                callback_data=f"{pick_prefix}:{c.archive.id}",
            )
        ]
        for c in chunk
    ]
    nav = []
    pages = max(1, (len(candidates) + page_size - 1) // page_size) if candidates else 1
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text=ui.ICO_PREV, callback_data=f"wo:replp:{scope_key}:{page - 1}"
            )
        )
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop"))
    if page + 1 < pages:
        nav.append(
            InlineKeyboardButton(
                text=ui.ICO_NEXT, callback_data=f"wo:replp:{scope_key}:{page + 1}"
            )
        )
    if nav:
        rows.append(nav)
    if not chunk:
        empty = (
            ui.BTN_EX_SEARCH_EMPTY_MINE
            if scope_key == "m"
            else "Нет подходящих в архиве"
        )
        rows.append([InlineKeyboardButton(text=empty, callback_data="adm:noop")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def workout_replace_confirm_kb(arch_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [ok(ui.BTN_REPLACE_CONFIRM, f"wo:replok:{arch_id}")],
            [btn(ui.BTN_BACK, "wo:repllist")],
        ]
    )


def workout_replace_menu_kb(*, mode: str = "repl") -> InlineKeyboardMarkup:
    """mode: repl | add_today | add_prog | arch — same actions, different back target."""
    if mode == "arch":
        back = "wo:arch"
    elif mode in ("add_today", "add_prog"):
        back = "wo:map"
    else:
        back = "wo:replback"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn(ui.BTN_EX_SEARCH, "xs:start")],
            [btn(ui.BTN_POOL_MINE, "wo:repllist:m")],
            [btn(ui.BTN_POOL_ARCHIVE, "wo:repllist:a")],
            [btn(ui.BTN_REPLACE_NEW, "wo:replnew")],
            [btn(ui.BTN_REPLACE_PHOTO, "wo:replphoto")],
            [btn(ui.BTN_BACK, back)],
        ]
    )


def workout_replace_matches_kb(
    matches: list[tuple[int, str]], *, has_draft: bool, mode: str = "repl"
) -> InlineKeyboardMarkup:
    """matches: (archive_id, label). Existing first, then continue with own draft."""
    pick_prefix = "wo:addpick" if mode in ("add_today", "add_prog", "arch") else "wo:replpick"
    rows = [
        [btn(f"📦 Взять: {label[:40]}", f"{pick_prefix}:{arch_id}")]
        for arch_id, label in matches[:5]
    ]
    if has_draft:
        rows.append([ok(ui.BTN_REPLACE_NEW, "wo:rd:show")])
    # С экрана дублей «Назад» = меню режима (пул/карта — уже следующий шаг назад).
    if mode == "arch":
        back = "wo:archmenu"
    elif mode == "add_today":
        back = "wo:addtoday"
    elif mode == "add_prog":
        back = "wo:addprog"
    else:
        back = "wo:repl"
    rows.append([btn(ui.BTN_BACK, back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def workout_replace_draft_kb(
    *, bodyweight: bool, timed: bool = False, mode: str = "repl"
) -> InlineKeyboardMarkup:
    load = "⚖️ → Свой вес" if not bodyweight else "⚖️ → Внешний вес"
    time_label = "⏱ На время: да" if timed else "⏱ На время: нет"
    if mode == "arch":
        save_label = ui.BTN_ARCH_SAVE
    elif mode == "add_today":
        save_label = ui.BTN_ADD_TODAY_SAVE
    elif mode == "add_prog":
        save_label = ui.BTN_ADD_PROGRAM_SAVE
    else:
        save_label = ui.BTN_REPLACE_SAVE
    # Back → экран дублей («Взять…»), если пришли оттуда; иначе меню режима.
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("✏️ Название", "wo:rd:name"), btn("🏋️ Тренажёр", "wo:rd:mach")],
            [btn("💪 Мышцы", "wo:rd:mus"), btn("🎯 Цель", "wo:rd:tgt")],
            [btn(load, "wo:rd:bw"), btn(time_label, "wo:rd:time")],
            [ok(save_label, "wo:rd:save")],
            [btn(ui.BTN_BACK, "wo:rd:matches")],
        ]
    )


def workout_exercise_kb(
    exercises: list[TemplateExercise],
    done_ids: set[int],
    *,
    weight_hints: dict[int, float] | None = None,
    session_results: dict[int, str] | None = None,
    next_id: int | None = None,
    started_ids: set[int] | None = None,
    can_reset: bool = False,
    can_add_program: bool = False,
    crew_marks: dict[int, list[str]] | None = None,
) -> InlineKeyboardMarkup:
    from app.ui_buttons import STYLE_PRIMARY, btn as styled_btn

    started = started_ids or set()
    marks = crew_marks or {}
    rows = []
    for ex in exercises:
        is_done = ex.id in done_ids
        is_now = next_id is not None and ex.id == next_id
        is_started = ex.id in started and not is_done
        if is_done:
            mark = f"{ui.ICO_DONE} "
        elif is_now:
            mark = f"{ui.ICO_NEXT} "
        else:
            mark = ""
        target = f"{ex.target_sets}×{ex.target_reps_min}-{ex.target_reps_max}"
        hint = ""
        if weight_hints and ex.id in weight_hints and ex.id not in done_ids:
            hint = f" · {weight_hints[ex.id]:g}кг"
        style = STYLE_PRIMARY if (is_done or is_now or is_started) else None
        crew = f"[{'·'.join(marks[ex.id])}] " if marks.get(ex.id) else ""
        rows.append(
            [
                styled_btn(
                    f"{crew}{mark}{ex.name} ({target}){hint}",
                    f"wo:ex:{ex.id}",
                    style=style,
                )
            ]
        )
    rows.append([btn(ui.BTN_ADD_TODAY, "wo:addtoday")])
    if can_add_program:
        rows.append([btn(ui.BTN_ADD_PROGRAM, "wo:addprog")])
    rows.append([ok(ui.BTN_FINISH_WORKOUT, "wo:finish")])
    if can_reset:
        rows.append([bad(ui.BTN_RESET_WORKOUT, "wo:reset")])
    rows.append([bad(ui.BTN_CANCEL, "wo:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def workout_free_session_kb(
    entries: list[dict],
    *,
    archive_items: list | None = None,
    archive_open: bool = False,
    archive_page: int = 0,
    can_reset: bool = False,
    back_cb: str = "wo:mode:other",
) -> InlineKeyboardMarkup:
    """Free/build-day map: blue done cards + collapsible archive + photo/finish."""
    from app.ui_buttons import STYLE_PRIMARY, btn as styled_btn

    rows: list[list] = []
    for item in entries:
        arch_id = int(item["archive_id"])
        name = str(item["name"])
        target = (
            f"{int(item.get('target_sets') or 3)}×"
            f"{int(item.get('target_reps_min') or 8)}-"
            f"{int(item.get('target_reps_max') or 12)}"
        )
        label = f"{ui.ICO_DONE} {name} ({target})"
        if len(label) > 64:
            label = label[:63] + "…"
        rows.append(
            [
                styled_btn(
                    label,
                    f"wo:freex:{arch_id}",
                    style=STYLE_PRIMARY,
                )
            ]
        )

    rows.append([btn(ui.BTN_EX_SEARCH, "xs:start")])
    rows.append([btn(ui.BTN_POOL_MINE, "wo:archmenu")])
    rows.append([cta(ui.BTN_ARCH_PHOTO, "wo:archphoto")])
    rows.append([ok(ui.BTN_FINISH_WORKOUT, "wo:finish")])
    if can_reset:
        rows.append([bad(ui.BTN_RESET_WORKOUT, "wo:reset")])

    if archive_open:
        rows.append([btn(ui.BTN_ARCH_CLOSE, "wo:freearch:close")])
        items = archive_items or []
        page_size = 8
        page = max(0, int(archive_page))
        start = page * page_size
        chunk = items[start : start + page_size]
        rows.extend(
            [InlineKeyboardButton(text=it.name, callback_data=f"wo:archpick:{it.id}")]
            for it in chunk
        )
        nav: list = []
        pages = max(1, (len(items) + page_size - 1) // page_size) if items else 1
        if page > 0:
            nav.append(
                InlineKeyboardButton(
                    text=ui.ICO_PREV, callback_data=f"wo:freearch:{page - 1}"
                )
            )
        if pages > 1:
            nav.append(
                InlineKeyboardButton(
                    text=f"{page + 1}/{pages}", callback_data="adm:noop"
                )
            )
        if page + 1 < pages:
            nav.append(
                InlineKeyboardButton(
                    text=ui.ICO_NEXT, callback_data=f"wo:freearch:{page + 1}"
                )
            )
        if nav:
            rows.append(nav)
        if not chunk:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=ui.BTN_EX_SEARCH_EMPTY_MINE,
                        callback_data="adm:noop",
                    )
                ]
            )
    else:
        rows.append([btn(ui.BTN_POOL_ARCHIVE, "wo:freearch:0")])

    rows.append([btn(ui.BTN_BACK, back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def workout_reset_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [bad(ui.BTN_RESET_WORKOUT_OK, "wo:resetok")],
            [btn(ui.BTN_BACK, "wo:map")],
        ]
    )


def weight_kb(
    exercise: TemplateExercise,
    state: UserExerciseState | None,
    draft_weight: float | None = None,
    *,
    weight_options: list[float] | None = None,
    show_coach: bool = False,
    show_replace: bool = False,
    show_as_last: bool = False,
    ai_kg: float | None = None,
    working_kg: float | None = None,
    show_pin: bool = False,
) -> InlineKeyboardMarkup:
    """Weight picker: top center = draft (★ if AI); row-2 center = last working."""
    step = float(exercise.weight_step or 2.5)
    pinned = state.pinned_weight if state is not None else None
    base = draft_weight
    if base is None:
        if state and state.suggested_weight is not None:
            base = state.suggested_weight
        elif state and state.working_weight is not None:
            base = state.working_weight
        else:
            base = 20.0
    top = float(base)

    def _w_label(val: float) -> str:
        if pinned is not None and abs(float(val) - float(pinned)) < 0.01:
            return f"{ui.ICO_PIN}{val:g}"
        star = ai_kg is not None and abs(float(val) - float(ai_kg)) < 0.01
        return f"★{val:g}" if star else f"{val:g}"

    buttons = [
        [
            InlineKeyboardButton(text=f"−{step:g}", callback_data=f"wo:w:-:{step}"),
            InlineKeyboardButton(text=_w_label(top), callback_data=f"wo:w:=:{top}"),
            InlineKeyboardButton(text=f"+{step:g}", callback_data=f"wo:w:+:{step}"),
        ]
    ]

    work: float | None = None
    if working_kg is not None and abs(float(working_kg) - top) >= 0.01:
        work = float(working_kg)

    candidates: list[float] = []
    if weight_options:
        candidates.extend(float(w) for w in weight_options)
    else:
        for delta in (-step * 2, -step, step, step * 2):
            candidates.append(max(0.0, top + delta))
    if work is not None:
        candidates.append(work)
    if pinned is not None:
        candidates.insert(0, float(pinned))
    if ai_kg is not None:
        candidates.append(float(ai_kg))

    # Dedupe candidates, keep order
    uniq: list[float] = []
    seen_c: set[float] = set()
    for w in candidates:
        key = round(float(w), 2)
        if key in seen_c:
            continue
        seen_c.add(key)
        uniq.append(float(w))

    presets: list[InlineKeyboardButton] = []
    used: set[float] = {round(top, 2)}

    if work is not None:
        others = [w for w in uniq if abs(w - top) >= 0.01 and abs(w - work) >= 0.01]
        lower = [w for w in others if w < work]
        higher = [w for w in others if w > work]
        left = max(lower) if lower else max(0.0, work - step)
        right = min(higher) if higher else work + step
        if abs(left - work) < 0.01 or abs(left - top) < 0.01:
            left = max(0.0, work - step)
            if abs(left - work) < 0.01 or abs(left - top) < 0.01:
                left = max(0.0, work - 2 * step)
        if abs(right - work) < 0.01 or abs(right - top) < 0.01:
            right = work + step
            if abs(right - work) < 0.01 or abs(right - top) < 0.01:
                right = work + 2 * step
        for val in (left, work, right):
            key = round(float(val), 2)
            if key in used and abs(val - work) >= 0.01:
                continue
            used.add(key)
            presets.append(
                InlineKeyboardButton(text=_w_label(val), callback_data=f"wo:w:=:{val}")
            )

    for val in uniq:
        key = round(float(val), 2)
        if key in used:
            continue
        if abs(float(val) - top) < 0.01:
            continue
        used.add(key)
        presets.append(
            InlineKeyboardButton(text=_w_label(val), callback_data=f"wo:w:=:{val}")
        )
        if len(presets) >= 6:
            break

    for i in range(0, len(presets), 3):
        buttons.append(presets[i : i + 3])
    if show_pin:
        label = ui.btn_pin_current(pinned) if pinned is not None else ui.BTN_PIN_SET
        buttons.append([btn(label, "wo:pin")])
    if show_coach:
        buttons.append(
            [ai(ui.BTN_COACH_SET, "wo:coach")]
        )
    # Under «Совет ИИ» (or in that slot if coach offline)
    if show_as_last:
        buttons.append([btn(ui.BTN_AS_LAST, "wo:aslast")])
    if show_replace:
        buttons.append(
            [InlineKeyboardButton(text=ui.BTN_REPLACE_EX, callback_data="wo:repl")]
        )
    buttons.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="wo:back")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def pin_weight_kb(value: float, step: float, *, pinned: float | None) -> InlineKeyboardMarkup:
    """Pick a working weight: ± to adjust, center to save."""
    big = step * 4
    rows = [
        [
            btn(f"−{big:g}", f"wo:pin:v:{max(0.0, value - big):g}"),
            btn(f"−{step:g}", f"wo:pin:v:{max(0.0, value - step):g}"),
            btn(f"+{step:g}", f"wo:pin:v:{value + step:g}"),
            btn(f"+{big:g}", f"wo:pin:v:{value + big:g}"),
        ],
        [btn(ui.btn_pin_save(value), f"wo:pin:set:{value:g}")],
    ]
    if pinned is not None:
        rows.append([btn(ui.BTN_PIN_CLEAR, "wo:pin:clr")])
    rows.append([btn(ui.BTN_BACK, "wo:pin:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reps_kb(
    target_min: int,
    target_max: int,
    last_reps: int | None = None,
    *,
    reps_options: list[int] | None = None,
    show_coach: bool = False,
    show_replace: bool = False,
    ai_reps: int | None = None,
) -> InlineKeyboardMarkup:
    options = list(reps_options or [8, 10, 12, 15])
    for value in (target_min, target_max, last_reps, ai_reps):
        if value and value not in options:
            options.append(int(value))
    options = sorted(set(int(r) for r in options))
    row = [
        InlineKeyboardButton(
            text=(
                f"★{r}"
                if ai_reps is not None and r == int(ai_reps)
                else (("✓ " if last_reps and r == last_reps else "") + str(r))
            ),
            callback_data=f"wo:r:{r}",
        )
        for r in options
    ]
    rows = [row[i : i + 4] for i in range(0, len(row), 4)]
    if show_coach:
        rows.append([ai(ui.BTN_COACH_SET, "wo:coach")])
    if show_replace:
        rows.append([InlineKeyboardButton(text=ui.BTN_REPLACE_EX, callback_data="wo:repl")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="wo:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def sets_kb(target_sets: int, last_sets: int | None = None) -> InlineKeyboardMarkup:
    options = [2, 3, 4, 5]
    for value in (target_sets, last_sets):
        if value and value not in options:
            options.append(value)
    options = sorted(set(options))
    row = [InlineKeyboardButton(text=str(s), callback_data=f"wo:s:{s}") for s in options]
    return InlineKeyboardMarkup(
        inline_keyboard=[row, [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="wo:back")]]
    )


def hold_timer_kb(
    presets: list[int],
    *,
    show_fix: bool = False,
    show_replace: bool = False,
) -> InlineKeyboardMarkup:
    from app.services.progression import format_duration

    rows: list[list[InlineKeyboardButton]] = []
    chips = [
        InlineKeyboardButton(text=format_duration(int(sec)), callback_data=f"wo:tsec:{int(sec)}")
        for sec in presets
        if int(sec) > 0
    ]
    for i in range(0, len(chips), 4):
        rows.append(chips[i : i + 4])
    rows.append([InlineKeyboardButton(text="⏹ Стоп", callback_data="wo:thold:stop")])
    rows.append([InlineKeyboardButton(text="⌨️ Ввести секунды", callback_data="wo:thold:manual")])
    if show_fix:
        rows.append([InlineKeyboardButton(text="✏️ Поправить последний", callback_data="wo:thold:fix")])
    if show_replace:
        rows.append([InlineKeyboardButton(text=ui.BTN_REPLACE_EX, callback_data="wo:repl")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="wo:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def after_set_kb(
    target_sets: int,
    done_sets: int,
    *,
    show_coach: bool = False,
    grip_switch_label: str | None = None,
    grip_switch_cb: str | None = None,
    rest_label: str | None = None,
    show_time_fix: bool = False,
) -> InlineKeyboardMarkup:
    """After a set.

    A superset still offers the partner, and also another set of this
    exercise plus a way to leave the pair for the rest of the workout.
    """
    rows: list[list[InlineKeyboardButton]] = []
    if rest_label is not None:
        rows.append(
            [
                btn("−15", "wo:rest:-"),
                btn(rest_label, "wo:rest:noop"),
                btn("+15", "wo:rest:+"),
            ]
        )
        rows.append(
            [
                btn("Пропустить", "wo:rest:skip"),
                btn("Готов к следующему подходу", "wo:rest:ready"),
            ]
        )
    paired = bool(grip_switch_label and grip_switch_cb)
    if paired:
        rows.append(
            [InlineKeyboardButton(text=grip_switch_label, callback_data=grip_switch_cb)]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=ui.same_exercise_set_label(target_sets, done_sets),
                    callback_data="wo:more",
                )
            ]
        )
        rows.append(
            [InlineKeyboardButton(text=ui.BTN_SS_LEAVE, callback_data="wo:ss:off")]
        )
    else:
        more = ui.more_set_label(target_sets, done_sets)
        rows.append([InlineKeyboardButton(text=more, callback_data="wo:more")])
    rows.extend(
        [
            [btn(ui.BTN_DROP_SET, "wo:drop")],
            [ok(ui.BTN_EX_DONE, "wo:exdone")],
            [btn(ui.BTN_UNDO_SET, "wo:undo")],
        ]
    )
    if show_coach:
        rows.append([ai(ui.BTN_COACH_SET, "wo:coach")])
    if show_time_fix:
        rows.append([btn("✏️ Поправить время", "wo:thold:fix")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def onboarding_sex_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Мужской", callback_data="onb:sex:male"),
                InlineKeyboardButton(text="Женский", callback_data="onb:sex:female"),
            ]
        ]
    )


def difficulty_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=ui.BTN_EASY, callback_data=f"wo:d:{Difficulty.easy.value}"),
                InlineKeyboardButton(text=ui.BTN_NORMAL, callback_data=f"wo:d:{Difficulty.normal.value}"),
            ],
            [
                InlineKeyboardButton(text=ui.BTN_HARD, callback_data=f"wo:d:{Difficulty.hard.value}"),
                InlineKeyboardButton(text=ui.BTN_FAILURE, callback_data=f"wo:d:{Difficulty.failure.value}"),
            ],
            [InlineKeyboardButton(text=ui.BTN_NOTE, callback_data="wo:note")],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="wo:back")],
        ]
    )


def admin_menu_kb(*, full: bool = True) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=ui.BTN_ADM_TEMPLATES, callback_data="adm:templates")],
        [InlineKeyboardButton(text=ui.BTN_ADM_CURRENT, callback_data="adm:current")],
        [InlineKeyboardButton(text=ui.BTN_ADM_MY_EX, callback_data="adm:myex")],
        [InlineKeyboardButton(text=ui.BTN_ADM_SCHEDULE, callback_data="adm:schedule")],
        [InlineKeyboardButton(text=ui.BTN_ADM_PROPOSALS, callback_data="adm:proposals")],
    ]
    if full:
        rows.insert(
            2,
            [InlineKeyboardButton(text=ui.BTN_ADM_ARCHIVE, callback_data="adm:archive")],
        )
        # Retention + hours near top so they are easy to find
        rows.extend(
            [
                [cta(ui.BTN_ADM_AI_CHAT, "adm:achat")],
                [InlineKeyboardButton(text=ui.BTN_ADM_RETENTION, callback_data="adm:ret:7")],
                [InlineKeyboardButton(text=ui.BTN_ADM_HOURS, callback_data="adm:hours")],
                [InlineKeyboardButton(text=ui.BTN_ADM_TASKS, callback_data="adm:tasks")],
                [
                    InlineKeyboardButton(
                        text=ui.BTN_ADM_ATHLETES_HIST, callback_data="hist:athletes:adm"
                    )
                ],
                [InlineKeyboardButton(text=ui.BTN_ADM_MISSING, callback_data="adm:missing")],
                [InlineKeyboardButton(text=ui.BTN_ADM_USERS, callback_data="adm:users")],
                [InlineKeyboardButton(text=ui.BTN_ADM_CREWS, callback_data="adm:crews")],
                [btn(ui.BTN_ADM_PROG_ACCESS, "adm:pa")],
                [
                    InlineKeyboardButton(
                        text=ui.BTN_ADM_RANKS_GLOBAL, callback_data="adm:ranks:global"
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=ui.BTN_ADM_ACTION_LOGS, callback_data="adm:actlogs:0"
                    )
                ],
                [InlineKeyboardButton(text=ui.BTN_ADM_CHATS, callback_data="adm:chats")],
                [InlineKeyboardButton(text=ui.BTN_ADM_LEVELS, callback_data="adm:levels")],
                [InlineKeyboardButton(text=ui.BTN_ADM_BACKUPS, callback_data="adm:backups")],
                [btn(ui.BTN_ADM_SNAPSHOT, "adm:snapshot")],
                [btn(ui.BTN_ADM_NN_LOAD, "adm:nnload")],
                [btn(ui.BTN_ADM_BCAST, "adm:bcast")],
                [btn(ui.BTN_ADM_ARTICLES, "adm:articles")],
                [btn(ui.BTN_ADM_HIDDEN_AI, "adm:hidden")],
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_retention_kb(
    *,
    days: int = 7,
    crew_id: int | None = None,
    crews: list | None = None,
) -> InlineKeyboardMarkup:
    days = 28 if days >= 28 else 7
    cid = crew_id if crew_id is not None else 0
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"{'✓ ' if days == 7 else ''}7 дн",
                callback_data=f"adm:ret:7:{cid}",
            ),
            InlineKeyboardButton(
                text=f"{'✓ ' if days == 28 else ''}28 дн",
                callback_data=f"adm:ret:28:{cid}",
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"{'✓ ' if crew_id is None else ''}Все тусовки",
                callback_data=f"adm:ret:{days}:0",
            )
        ],
    ]
    for c in (crews or [])[:12]:
        mark = "✓ " if crew_id == c.id else ""
        label = f"{mark}{c.name}"[:40]
        rows.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"adm:ret:{days}:{c.id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 Обновить",
                callback_data=f"adm:ret:{days}:{cid}",
            )
        ]
    )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_hours_kb(
    *,
    morning_on: bool,
    nudge_on: bool,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"{'✓ ' if morning_on else ''}Утро в группу: {'вкл' if morning_on else 'выкл'}",
                    callback_data="adm:hours:morning",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"{'✓ ' if nudge_on else ''}Nudge «кто не залогировал»: {'вкл' if nudge_on else 'выкл'}",
                    callback_data="adm:hours:nudge",
                )
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Задать часы текстом",
                    callback_data="adm:hours:edit",
                )
            ],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")],
        ]
    )


def admin_quota_kb(*, enabled: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"{'✓ ' if enabled else ''}Лимиты: {'вкл' if enabled else 'выкл'}",
                    callback_data="adm:quota:toggle",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Дефолт соло", callback_data="adm:quota:def:solo"
                ),
                InlineKeyboardButton(
                    text="Дефолт тусовка", callback_data="adm:quota:def:crew"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="Лимит юзеру (id)", callback_data="adm:quota:user:set"
                ),
                InlineKeyboardButton(
                    text="+пакет юзеру", callback_data="adm:quota:user:grant"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📊 Лимит тусовки чата",
                    callback_data="adm:quota:crew",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Обновить", callback_data="adm:quota"
                )
            ],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnload")],
        ]
    )


def admin_crew_quota_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Задать лимит месяца",
                    callback_data="adm:quota:crew:set",
                )
            ],
            [
                InlineKeyboardButton(
                    text="+пакет тусовке",
                    callback_data="adm:quota:crew:grant",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Сброс на дефолт",
                    callback_data="adm:quota:crew:clear",
                )
            ],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:quota")],
        ]
    )


def admin_persona_list_kb(
    entries: list[dict],
    *,
    default_slug: str,
    default_female_slug: str,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="➕ Создать персону", callback_data="adm:persona:new"
            )
        ],
    ]
    for e in entries:
        slug = str(e.get("slug") or "")
        title = str(e.get("title") or slug)
        marks = []
        if slug == default_slug:
            marks.append("★")
        if slug == default_female_slug:
            marks.append("♀")
        if not e.get("active"):
            marks.append("off")
        prefix = (" ".join(marks) + " ") if marks else ""
        label = f"{prefix}{title}"[:60]
        rows.append(
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"adm:persona:v:{slug}"
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnload")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_persona_card_kb(
    *,
    slug: str,
    is_builtin: bool,
    is_active: bool,
    is_default: bool,
    is_default_female: bool,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="✏️ Текст", callback_data=f"adm:persona:edit:{slug}"
            ),
            InlineKeyboardButton(
                text="🏷 Имя", callback_data=f"adm:persona:ren:{slug}"
            ),
        ],
        [
            InlineKeyboardButton(
                text=("★ Дефолт ✓" if is_default else "★ Сделать дефолтом"),
                callback_data=f"adm:persona:def:{slug}",
            )
        ],
        [
            InlineKeyboardButton(
                text=("♀ Дефолт Ж ✓" if is_default_female else "♀ Дефолт для Ж"),
                callback_data=f"adm:persona:deff:{slug}",
            )
        ],
        [
            InlineKeyboardButton(
                text="🧪 Тест", callback_data=f"adm:persona:test:{slug}"
            )
        ],
    ]
    if not is_builtin and is_active:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑 Деактивировать",
                    callback_data=f"adm:persona:off:{slug}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:persona")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def profile_persona_kb(
    entries: list[dict], *, current_slug: str | None
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=("✓ " if not current_slug else "") + "По умолчанию",
                callback_data="profile:persona:clear",
            )
        ]
    ]
    for e in entries:
        slug = str(e.get("slug") or "")
        title = str(e.get("title") or slug)
        mark = "✓ " if slug == current_slug else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}{title}"[:60],
                    callback_data=f"profile:persona:set:{slug}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="profile:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_crew_persona_kb(
    crew_id: int,
    entries: list[dict],
    *,
    current_slug: str | None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=("✓ " if not current_slug else "") + "По умолчанию",
                callback_data=f"adm:crew:{crew_id}:persona:clear",
            )
        ]
    ]
    for e in entries:
        slug = str(e.get("slug") or "")
        title = str(e.get("title") or slug)
        mark = "✓ " if slug == current_slug else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}{title}"[:60],
                    callback_data=f"adm:crew:{crew_id}:persona:set:{slug}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data=f"adm:crew:{crew_id}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def as_last_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [ok(ui.BTN_AS_LAST_OK, "wo:aslast:ok")],
            [btn(ui.BTN_BACK, "wo:aslast:back")],
        ]
    )


def admin_crews_kb(crews: list) -> InlineKeyboardMarkup:
    rows = []
    for c in crews:
        kind = "solo" if getattr(c, "kind", None) and c.kind.value == "solo" else "group"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{c.name} · {kind}",
                    callback_data=f"adm:crew:{c.id}",
                )
            ]
        )
    rows.append(
        [btn(ui.BTN_ADM_CREWS_SYNC, "adm:crews:sync")]
    )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_crew_detail_kb(
    crew_id: int, *, is_group: bool = False
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [cta(ui.BTN_ADM_CREW_MOVE, f"adm:cmv:{crew_id}")],
    ]
    if is_group:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🎭 Личность тусовки",
                    callback_data=f"adm:crew:{crew_id}:persona",
                )
            ]
        )
    rows.append([btn(ui.BTN_BACK, "adm:crews")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_crew_move_users_kb(crew_id: int, members: list) -> InlineKeyboardMarkup:
    rows = []
    for member in members:
        label = f"{member.short_code} — {member.display_name}".replace("\n", " ")
        if len(label) > 40:
            label = label[:39] + "…"
        rows.append([btn(label, f"adm:cmv:u:{crew_id}:{member.id}")])
    rows.append([btn(ui.BTN_BACK, f"adm:crew:{crew_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_crew_move_dest_kb(
    crew_id: int,
    user_id: int,
    crews: list,
    *,
    show_solo: bool,
) -> InlineKeyboardMarkup:
    rows = []
    for crew in crews:
        label = crew.name.replace("\n", " ")
        if len(label) > 40:
            label = label[:39] + "…"
        rows.append([btn(label, f"adm:cmv:c:{crew_id}:{user_id}:{crew.id}")])
    if show_solo:
        rows.append([cta(ui.BTN_ADM_CREW_MOVE_SOLO, f"adm:cmv:c:{crew_id}:{user_id}:s")])
    rows.append([btn(ui.BTN_BACK, f"adm:cmv:{crew_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_crew_move_confirm_kb(
    crew_id: int, user_id: int, token: str
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [ok(ui.BTN_ADM_CREW_MOVE_OK, f"adm:cmv:ok:{crew_id}:{user_id}:{token}")],
            [bad(ui.BTN_CANCEL, f"adm:cmv:u:{crew_id}:{user_id}")],
        ]
    )


def admin_ranks_global_kb(
    *,
    tab: str = "overall",
    page: int = 0,
    pages: int = 1,
) -> InlineKeyboardMarkup:
    def _mark(name: str, label: str) -> str:
        return f"· {label} ·" if tab == name else label

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=_mark("overall", ui.BTN_RANKS_OVERALL),
                callback_data="adm:ranks:global:overall",
            ),
            InlineKeyboardButton(
                text=_mark("abs", ui.BTN_RANKS_ABS),
                callback_data="adm:ranks:global:abs",
            ),
        ],
        [
            InlineKeyboardButton(
                text=_mark("ex", ui.BTN_RANKS_BY_EX),
                callback_data="adm:ranks:global:ex:0",
            ),
            InlineKeyboardButton(
                text=_mark("titles", ui.BTN_RANKS_TITLES),
                callback_data="adm:ranks:global:titles:0",
            ),
        ],
        [
            InlineKeyboardButton(
                text=_mark("attend", ui.BTN_RANKS_ATTEND),
                callback_data="adm:ranks:global:attend",
            ),
        ],
    ]
    if tab in {"ex", "titles"} and pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton(
                    text=ui.ICO_PREV,
                    callback_data=f"adm:ranks:global:{tab}:{page - 1}",
                )
            )
        if page + 1 < pages:
            nav.append(
                InlineKeyboardButton(
                    text=ui.ICO_NEXT,
                    callback_data=f"adm:ranks:global:{tab}:{page + 1}",
                )
            )
        if nav:
            rows.append(nav)
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_tasks_kb(jobs: list) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for job in jobs:
        rows.append(
            [
                InlineKeyboardButton(
                    text=job.button_line[:64],
                    callback_data=f"adm:tasks:v:{job.kind}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:tasks")]
    )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_task_detail_kb(job) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if job.status == "cancelled":
        rows.append(
            [
                InlineKeyboardButton(
                    text="↩️ Вернуть сегодня",
                    callback_data=f"adm:tasks:restore:{job.kind}",
                )
            ]
        )
    elif job.status in {"pending", "missed", "not_today"}:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🚫 Отменить сегодня",
                    callback_data=f"adm:tasks:cancel:{job.kind}",
                )
            ]
        )
    # Force always available (except maybe not_today for week jobs — still allow)
    force_kinds = {
        "recap",
        "week_digest",
        "week_plan",
        "program_review",
        "backup",
    }
    if job.kind in force_kinds:
        rows.append(
            [
                InlineKeyboardButton(
                    text="▶️ Форс сейчас",
                    callback_data=f"adm:tasks:force:{job.kind}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:tasks")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_snapshot_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=ui.BTN_ADM_SNAPSHOT_DL, callback_data="adm:snapshot:dl"
                )
            ],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")],
        ]
    )


def admin_backups_kb(*, enabled: bool) -> InlineKeyboardMarkup:
    toggle = "⏹ Выключить авто" if enabled else "▶️ Включить авто"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=toggle, callback_data="adm:bak:toggle")],
            [
                InlineKeyboardButton(text="⏰ Час", callback_data="adm:bak:hour"),
                InlineKeyboardButton(text="🗓 Хранить", callback_data="adm:bak:keep"),
            ],
            [
                InlineKeyboardButton(text="💾 Сделать сейчас", callback_data="adm:bak:run"),
                InlineKeyboardButton(text="📜 Архивы", callback_data="adm:bak:hist:0"),
            ],
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:backups")],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")],
        ]
    )


def admin_backup_hour_kb() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for h in (20, 21, 22, 23, 0, 1):
        row.append(InlineKeyboardButton(text=f"{h:02d}:00", callback_data=f"adm:bak:h:{h}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [InlineKeyboardButton(text="✏️ Другой час", callback_data="adm:bak:hour:ask")]
    )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:backups")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_backup_keep_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="7 дн", callback_data="adm:bak:k:7"),
                InlineKeyboardButton(text="14 дн", callback_data="adm:bak:k:14"),
                InlineKeyboardButton(text="30 дн", callback_data="adm:bak:k:30"),
            ],
            [InlineKeyboardButton(text="✏️ Другое", callback_data="adm:bak:keep:ask")],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:backups")],
        ]
    )


def admin_backup_history_kb(items: list, *, page: int = 0) -> InlineKeyboardMarkup:
    page_size = 8
    start = page * page_size
    chunk = items[start : start + page_size]
    rows: list[list[InlineKeyboardButton]] = []
    for info in chunk:
        stem = info.name.removeprefix("gymflex_").removesuffix(".zip")
        mark = "✅ " if info.ok else "⚠️ "
        sets = f" · {info.sets_rows}с" if info.sets_rows is not None else ""
        # Prefer human date from manifest stem often looks like 20260921_202700
        label = f"{mark}{stem}{sets}"[:58]
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=f"adm:bak:view:{stem}")]
        )
    pages = max(1, (len(items) + page_size - 1) // page_size) if items else 1
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"adm:bak:hist:{page - 1}"))
    if pages > 1:
        nav.append(
            InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop")
        )
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"adm:bak:hist:{page + 1}"))
    if nav:
        rows.append(nav)
    if not chunk:
        rows.append(
            [InlineKeyboardButton(text="📭 Пока пусто", callback_data="adm:noop")]
        )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:backups")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_backup_detail_kb(stem: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn(ui.BTN_ADM_BACKUP_DOWNLOAD, f"adm:bak:dl:{stem}")],
            [btn("🗑️ Удалить", f"adm:bak:del:{stem}")],
            [btn(ui.BTN_BACK, "adm:bak:hist:0")],
        ]
    )


def admin_chats_kb(destinations: list | None = None, *, page: int = 0) -> InlineKeyboardMarkup:
    """destinations: list of ChatProbe (or objects with chat_id/button_label/can_write)."""
    items = list(destinations or [])
    page_size = 8
    start = page * page_size
    chunk = items[start : start + page_size]
    rows: list[list[InlineKeyboardButton]] = []
    for d in chunk:
        rows.append(
            [
                InlineKeyboardButton(
                    text=d.button_label,
                    callback_data=f"adm:chat:to:{d.chat_id}",
                )
            ]
        )
    pages = max(1, (len(items) + page_size - 1) // page_size) if items else 1
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"adm:chats:p:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"adm:chats:p:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="🔄 Обновить статусы", callback_data="adm:chats")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_compose_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=ui.BTN_CANCEL, callback_data="adm:chat:cancel")],
        ]
    )


def admin_levels_kb(items: list, *, page: int = 0) -> InlineKeyboardMarkup:
    """items: ExerciseStrengthStandard rows."""
    page_size = 8
    start = page * page_size
    chunk = items[start : start + page_size]
    rows: list[list[InlineKeyboardButton]] = []
    for std in chunk:
        mark = "⚠ " if std.needs_review else ""
        mode = "R" if std.mode == "reps" else "×"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}{mode} {std.name}"[:58],
                    callback_data=f"adm:lvl:{std.id}",
                )
            ]
        )
    pages = max(1, (len(items) + page_size - 1) // page_size) if items else 1
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"adm:levels:p:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"adm:levels:p:{page + 1}"))
    if nav:
        rows.append(nav)
    if not chunk:
        rows.append([InlineKeyboardButton(text="📭 Пока пусто", callback_data="adm:noop")])
    rows.append(
        [InlineKeyboardButton(text="🔄 Синхронизировать каталог", callback_data="adm:levels:sync")]
    )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_level_detail_kb(std_id: int, *, mode: str) -> InlineKeyboardMarkup:
    other = "reps" if mode == "ratio" else "ratio"
    other_label = "Переключить на reps" if mode == "ratio" else "Переключить на ×BW"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✏️ Пороги М", callback_data=f"adm:lvl:edit:{std_id}:male"
                ),
                InlineKeyboardButton(
                    text="✏️ Пороги Ж", callback_data=f"adm:lvl:edit:{std_id}:female"
                ),
            ],
            [
                InlineKeyboardButton(
                    text=other_label, callback_data=f"adm:lvl:mode:{std_id}:{other}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="↩️ Сброс к сиду", callback_data=f"adm:lvl:reset:{std_id}"
                )
            ],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:levels")],
        ]
    )


def admin_nn_load_kb(
    providers: list[dict] | None = None,
    *,
    coach_enabled: bool = True,
    calibration_sessions: int = 3,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if coach_enabled:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⏹ Выключить ИИ", callback_data="adm:nntoggle:0"
                )
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    text="▶️ Включить ИИ", callback_data="adm:nntoggle:1"
                )
            ]
        )
    for p in providers or []:
        if not p.get("configured"):
            continue
        label = p.get("label") or p.get("id") or "?"
        if p.get("active"):
            text = f"✓ {label}"
        else:
            text = f"→ {label}"
        rows.append(
            [
                InlineKeyboardButton(
                    text=text, callback_data=f"adm:nnprov:{p.get('id')}"
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔑 Ключ Tokenn", callback_data="adm:nntokennkey"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="⚙️ Tokenn: модель / web / think",
                callback_data="adm:nntokennopts",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🎭 Личности бота",
                callback_data="adm:persona",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="📊 Лимиты ИИ",
                callback_data="adm:quota",
            )
        ]
    )
    cal_row: list[InlineKeyboardButton] = []
    for n in (2, 3, 4):
        mark = "✓" if n == calibration_sessions else ""
        cal_row.append(
            InlineKeyboardButton(
                text=f"{mark}{n} трен.".strip(),
                callback_data=f"adm:nncal:{n}",
            )
        )
    rows.append(cal_row)
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_ADM_NN_LOGS, callback_data="adm:nnlogs:0"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_ADM_AGENT_RUNS, callback_data="adm:agruns:0"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_ADM_AGENT_FEEDBACK, callback_data="adm:agfb:0:all:all"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_ADM_NN_DYN, callback_data="adm:nndyn:kind:7"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_ADM_NN_PROMPTS, callback_data="adm:nnprompts"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_ADM_NN_TOOLS, callback_data="adm:tools"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_ADM_NN_SOFT_ASK, callback_data="adm:softasks"
            )
        ]
    )
    rows.append(
        [InlineKeyboardButton(text="🔄 Обновить / проверить", callback_data="adm:nnload")]
    )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_nn_dyn_kb(*, mode: str = "kind", days: int = 7) -> InlineKeyboardMarkup:
    mode = "user" if mode == "user" else "kind"
    days = days if days in (7, 14, 30) else 7
    mode_row = [
        InlineKeyboardButton(
            text=("✓ типы" if mode == "kind" else "типы"),
            callback_data=f"adm:nndyn:kind:{days}",
        ),
        InlineKeyboardButton(
            text=("✓ люди" if mode == "user" else "люди"),
            callback_data=f"adm:nndyn:user:{days}",
        ),
    ]
    days_row = []
    for n in (7, 14, 30):
        mark = "✓" if n == days else ""
        days_row.append(
            InlineKeyboardButton(
                text=f"{mark}{n}д".strip(),
                callback_data=f"adm:nndyn:{mode}:{n}",
            )
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            mode_row,
            days_row,
            [
                InlineKeyboardButton(
                    text="🔄 Обновить", callback_data=f"adm:nndyn:{mode}:{days}"
                )
            ],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnload")],
        ]
    )


def admin_tokenn_opts_kb(
    *,
    models: list[str],
    current_model: str,
    web: bool,
    thinking: str,
    page: int = 0,
    page_size: int = 8,
) -> InlineKeyboardMarkup:
    """Tokenn model / web / thinking controls."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"Web: {'✓ ON' if web else '✗ OFF'}",
                callback_data="adm:nntokennopts:web",
            )
        ]
    ]
    think_row: list[InlineKeyboardButton] = []
    for lvl, label in (("medium", "med"), ("high", "high"), ("x-high", "x-hi")):
        mark = "●" if thinking == lvl else "○"
        think_row.append(
            InlineKeyboardButton(
                text=f"{mark}{label}",
                callback_data=f"adm:nntokennopts:th:{lvl}",
            )
        )
    rows.append(think_row)

    total = len(models)
    if total:
        pages = max(1, (total + page_size - 1) // page_size)
        page = max(0, min(int(page), pages - 1))
        start = page * page_size
        chunk = models[start : start + page_size]
        for i, mid in enumerate(chunk):
            idx = start + i
            mark = "✓ " if mid == current_model else ""
            label = f"{mark}{mid}"
            if len(label) > 60:
                label = label[:57] + "…"
            rows.append(
                [
                    InlineKeyboardButton(
                        text=label,
                        callback_data=f"adm:nntokennopts:m:{idx}",
                    )
                ]
            )
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton(
                    text="‹",
                    callback_data=f"adm:nntokennopts:p:{page - 1}",
                )
            )
        nav.append(
            InlineKeyboardButton(
                text=f"{page + 1}/{pages}",
                callback_data=f"adm:nntokennopts:p:{page}",
            )
        )
        if page < pages - 1:
            nav.append(
                InlineKeyboardButton(
                    text="›",
                    callback_data=f"adm:nntokennopts:p:{page + 1}",
                )
            )
        rows.append(nav)
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    text="(модели не загрузились)",
                    callback_data="adm:nntokennopts:refresh",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 Обновить список",
                callback_data="adm:nntokennopts:refresh",
            ),
            InlineKeyboardButton(
                text="✏️ Ввести model",
                callback_data="adm:nntokennopts:setmodel",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="↩ Model → .env",
                callback_data="adm:nntokennopts:clearmodel",
            )
        ]
    )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnload")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_tokenn_key_kb(
    *,
    entries: list[dict] | None = None,
    has_db_keys: bool = False,
) -> InlineKeyboardMarkup:
    """Tokenn key pool: add / activate / remove DB keys / clear DB pool."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="➕ Добавить ключ", callback_data="adm:nntokennkey:set"
            )
        ]
    ]
    for e in entries or []:
        fp = str(e.get("fp") or "")
        if not fp:
            continue
        mark = "● " if e.get("active") else "○ "
        mask = str(e.get("mask") or fp)[:24]
        src = str(e.get("source") or "")
        label = f"{mark}{mask}"
        if src:
            label = f"{label} · {src}"
        row: list[InlineKeyboardButton] = [
            InlineKeyboardButton(
                text=label[:64],
                callback_data=f"adm:nntokennkey:act:{fp}",
            )
        ]
        if e.get("removable"):
            row.append(
                InlineKeyboardButton(
                    text="🗑",
                    callback_data=f"adm:nntokennkey:del:{fp}",
                )
            )
        rows.append(row)
    if has_db_keys:
        rows.append(
            [
                InlineKeyboardButton(
                    text="↩ Очистить DB-ключи → .env",
                    callback_data="adm:nntokennkey:clear",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnload")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_bcast_kb(*, test_dm_on: bool) -> InlineKeyboardMarkup:
    tdm = (
        "⏹ Выкл divert → личка"
        if test_dm_on
        else "▶️ Divert все → моя личка"
    )
    rows = [
        [InlineKeyboardButton(text=tdm, callback_data="adm:bcast:tdm:0" if test_dm_on else "adm:bcast:tdm:1")],
    ]
    from app.services.broadcast_admin import FORCE_KINDS

    for key, title in FORCE_KINDS.items():
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"▶️ {title}"[:64],
                    callback_data=f"adm:bcast:k:{key}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_bcast_targets_kb(
    kind: str,
    *,
    admin_telegram_id: int,
    groups: list,
) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text="👤 Мне в личку",
                callback_data=f"adm:bcast:go:{kind}:me",
            )
        ]
    ]
    for g in groups:
        gid = g.id
        title = (g.title or str(g.chat_id))[:40]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"👥 {title}",
                    callback_data=f"adm:bcast:go:{kind}:g{gid}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:bcast")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_hidden_kb(*, running: bool = False) -> InlineKeyboardMarkup:
    from app.services.week_plan import HIDDEN_JOBS

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:hidden"),
            InlineKeyboardButton(text="📜 История", callback_data="adm:hidden:hist"),
        ],
    ]
    for key, title in HIDDEN_JOBS.items():
        label = f"⏳ {title}" if running else f"▶️ {title}"
        rows.append(
            [InlineKeyboardButton(text=label[:64], callback_data=f"adm:hidden:k:{key}")]
        )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_hidden_week_plan_kb(*, running: bool = False) -> InlineKeyboardMarkup:
    if running:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="⏳ Уже выполняется — обновить",
                        callback_data="adm:hidden",
                    )
                ],
                [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:hidden")],
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="▶️ Всем атлетам",
                    callback_data="adm:hidden:go:week_plan:all",
                )
            ],
            [
                InlineKeyboardButton(
                    text="👤 Только мне",
                    callback_data="adm:hidden:go:week_plan:me",
                )
            ],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:hidden")],
        ]
    )


def admin_hidden_program_review_kb(*, running: bool = False) -> InlineKeyboardMarkup:
    if running:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="⏳ Уже выполняется — обновить",
                        callback_data="adm:hidden",
                    )
                ],
                [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:hidden")],
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="▶️ Запустить разбор",
                    callback_data="adm:hidden:go:program_review:force",
                )
            ],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:hidden")],
        ]
    )


def program_card_kb(
    alarm_level: int | None, *, can_change: bool = False, can_pick: bool = False
) -> InlineKeyboardMarkup:
    """Inline buttons under Program card: optional change, changelog, AI tip, switch."""
    rows: list[list[InlineKeyboardButton]] = []
    if can_pick:
        rows.append([btn(ui.BTN_PROGRAM_PICK, "prog:pick")])
    if can_change:
        rows.append(
            [
                cta(ui.BTN_PROGRAM_EDIT, "prop:start")
            ]
        )
    rows.append([btn(ui.BTN_PROGRAM_DRAFTS, "pd:list")])
    rows.append(
        [
            InlineKeyboardButton(
                text=f"{ui.ICO_HISTORY} {ui.BTN_PROGRAM_CHANGES}",
                callback_data="prog:log",
            )
        ]
    )
    if alarm_level is not None:
        from app.services.program_review import alarm_emoji

        emoji = alarm_emoji(alarm_level)
        rows.append([ai(f"{emoji} {ui.BTN_PROGRAM_AI}", "prog:ai")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def program_pick_kb(programs: list[tuple[int, str, bool]], active_id: int | None) -> InlineKeyboardMarkup:
    """programs: (crew_id, name, is_group)."""
    rows = [
        [
            btn(
                ui.program_pick_row(name, is_group=is_group, active=cid == active_id),
                f"prog:use:{cid}",
            )
        ]
        for cid, name, is_group in programs
    ]
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="prog:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def program_empty_kb(*, can_pick: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if can_pick:
        rows.append([btn(ui.BTN_PROGRAM_PICK, "prog:pick")])
    rows.append([btn(ui.BTN_PROGRAM_DRAFTS, "pd:list")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_prog_access_users_kb(rows: list[tuple[int, str]]) -> InlineKeyboardMarkup:
    """rows: (user_id, label)."""
    kb = [[btn(label[:60], f"adm:pa:u:{uid}")] for uid, label in rows]
    kb.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def admin_prog_access_user_kb(
    user_id: int,
    programs: list[tuple[int, str, bool, bool]],
    active_id: int | None,
) -> InlineKeyboardMarkup:
    """programs: (crew_id, name, is_group, has_access). Left = access, right = active."""
    kb: list[list[InlineKeyboardButton]] = []
    for cid, name, is_group, has in programs:
        ico = ui.ICO_GROUP_PROGRAM if is_group else ui.ICO_SOLO_PROGRAM
        row = [btn(f"{'✅' if has else '▫️'} {ico} {name}"[:48], f"adm:pa:t:{user_id}:{cid}")]
        if has:
            row.append(btn("★" if cid == active_id else "☆", f"adm:pa:a:{user_id}:{cid}"))
        kb.append(row)
    kb.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:pa")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def program_advice_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="prog:back")]
        ]
    )


def admin_hidden_result_kb(report: dict | None) -> InlineKeyboardMarkup:
    """After force: expand raw preview per athlete."""
    rows: list[list[InlineKeyboardButton]] = []
    results = (report or {}).get("results") or []
    for r in results:
        uid = r.get("user_id")
        if uid is None:
            continue
        code = str(r.get("code") or uid)[:16]
        mark = "✓" if r.get("ok") else "✗"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📜 {mark} {code}",
                    callback_data=f"adm:hidden:raw:{int(uid)}:0",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:hidden")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_hidden_raw_chunk_kb(
    user_id: int,
    chunk: int,
    *,
    has_prev: bool,
    has_next: bool,
) -> InlineKeyboardMarkup:
    nav: list[InlineKeyboardButton] = []
    if has_prev:
        nav.append(
            InlineKeyboardButton(
                text=f"{ui.ICO_PREV} Назад",
                callback_data=f"adm:hidden:raw:{user_id}:{chunk - 1}",
            )
        )
    if has_next:
        nav.append(
            InlineKeyboardButton(
                text=f"Далее {ui.ICO_NEXT}",
                callback_data=f"adm:hidden:raw:{user_id}:{chunk + 1}",
            )
        )
    rows: list[list[InlineKeyboardButton]] = []
    if nav:
        rows.append(nav)
    rows.append(
        [InlineKeyboardButton(text="⬅️ К результату", callback_data="adm:hidden:last")]
    )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:hidden")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_nn_prompts_kb(items: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    """items: (key, title)."""
    rows = [
        [
            InlineKeyboardButton(
                text=ui.BTN_ADM_NN_DIALOG_HIST, callback_data="adm:nnhist"
            )
        ]
    ]
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text=title[:64], callback_data=f"adm:nnprompt:{idx}"
                )
            ]
            for idx, (_key, title) in enumerate(items)
        ]
    )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnload")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_nn_dialog_hist_kb(*, digest: int, chat: int) -> InlineKeyboardMarkup:
    from app.services.nn_dialog_settings import CHAT_PRESETS, DIGEST_PRESETS

    rows: list[list[InlineKeyboardButton]] = []
    dig_row: list[InlineKeyboardButton] = []
    for n in DIGEST_PRESETS:
        mark = "✓" if n == digest else ""
        dig_row.append(
            InlineKeyboardButton(
                text=f"{mark}{n}".strip(),
                callback_data=f"adm:nnhist:d:{n}",
            )
        )
    rows.append(dig_row)
    chat_row: list[InlineKeyboardButton] = []
    for n in CHAT_PRESETS:
        mark = "✓" if n == chat else ""
        chat_row.append(
            InlineKeyboardButton(
                text=f"{mark}{n}".strip(),
                callback_data=f"adm:nnhist:c:{n}",
            )
        )
    rows.append(chat_row)
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnprompts")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_tools_places_kb(
    counts: dict[str, tuple[int, int]],
) -> InlineKeyboardMarkup:
    """counts: place -> (enabled, total)."""
    from app.services.agent.tool_policy import PLACE_LABELS_RU, PLACES

    rows: list[list[InlineKeyboardButton]] = []
    for place in PLACES:
        on, total = counts.get(place, (0, 0))
        label = PLACE_LABELS_RU.get(place, place)
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{label} · {on}/{total}",
                    callback_data=f"adm:tools:p:{place}:0",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnload")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_tools_list_kb(
    *,
    place: str,
    names: list[str],
    enabled: set[str],
    page: int = 0,
    page_size: int = 12,
) -> InlineKeyboardMarkup:
    total = len(names)
    pages = max(1, (total + page_size - 1) // page_size) if total else 1
    page = max(0, min(int(page), pages - 1))
    start = page * page_size
    chunk = names[start : start + page_size]
    rows: list[list[InlineKeyboardButton]] = []
    for name in chunk:
        mark = "✓" if name in enabled else "·"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark} {name}"[:64],
                    callback_data=f"adm:tools:t:{place}:{page}:{name}",
                )
            ]
        )
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text=ui.ICO_PREV, callback_data=f"adm:tools:p:{place}:{page - 1}"
            )
        )
    if page < pages - 1:
        nav.append(
            InlineKeyboardButton(
                text=ui.ICO_NEXT, callback_data=f"adm:tools:p:{place}:{page + 1}"
            )
        )
    if nav:
        rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(
                text="↩ Defaults", callback_data=f"adm:tools:reset:{place}"
            )
        ]
    )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:tools")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_soft_asks_kb(items: list[tuple[int, str, bool]]) -> InlineKeyboardMarkup:
    """items: (id, title, active)."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="➕ Новый запрос", callback_data="adm:softask:new"
            )
        ]
    ]
    for ask_id, title, active in items:
        mark = "🟢" if active else "⏸"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark} #{ask_id} {title}"[:64],
                    callback_data=f"adm:softask:{ask_id}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnload")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_soft_ask_detail_kb(ask_id: int, *, active: bool) -> InlineKeyboardMarkup:
    toggle = "⏸ Выключить" if active else "▶️ Включить"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=toggle, callback_data=f"adm:softask:tog:{ask_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="👁 Кто увидел", callback_data=f"adm:softask:seen:{ask_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="⏳ Ещё не видели", callback_data=f"adm:softask:pend:{ask_id}"
                )
            ],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:softasks")],
        ]
    )


def admin_soft_ask_audience_kb() -> InlineKeyboardMarkup:
    from app.services.coach_soft_ask import AUDIENCE_LABELS

    rows = [
        [
            InlineKeyboardButton(
                text=label, callback_data=f"adm:softask:aud:{key}"
            )
        ]
        for key, label in AUDIENCE_LABELS.items()
    ]
    rows.append(
        [InlineKeyboardButton(text="❌ Отмена", callback_data="adm:softasks")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_articles_kb(
    topics: list, *, slots_label: str = ""
) -> InlineKeyboardMarkup:
    """topics: ArticleTopic with chats/users loaded."""
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ Новая тема", callback_data="adm:article:new")],
        [
            InlineKeyboardButton(
                text="⚙️ Слоты рассылки", callback_data="adm:articles:slots"
            )
        ],
    ]
    for t in topics:
        if t.last_sent_at is not None:
            mark = "✓"
        elif t.active:
            mark = "·"
        else:
            mark = "⏸"
        label = f"{mark} {t.title}"[:64]
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=f"adm:article:{t.id}")]
        )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_article_detail_kb(topic_id: int, *, active: bool, sent: bool = False) -> InlineKeyboardMarkup:
    toggle = "⏸ Выключить" if active else "▶️ Включить"
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="📍 Куда", callback_data=f"adm:article:dest:{topic_id}"
            ),
            InlineKeyboardButton(
                text="🗓 Слот", callback_data=f"adm:article:sched:{topic_id}"
            ),
        ],
        [
            InlineKeyboardButton(
                text="✏️ Название", callback_data=f"adm:article:et:{topic_id}"
            ),
            InlineKeyboardButton(
                text="📝 Бриф", callback_data=f"adm:article:eb:{topic_id}"
            ),
        ],
    ]
    if not sent:
        rows.append(
            [
                InlineKeyboardButton(
                    text=toggle, callback_data=f"adm:article:tog:{topic_id}"
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="▶️ Форс сейчас", callback_data=f"adm:article:force:{topic_id}"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🗑 Удалить", callback_data=f"adm:article:del:{topic_id}"
            )
        ]
    )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:articles")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_article_del_confirm_kb(topic_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⚠️ Да, удалить",
                    callback_data=f"adm:article:delok:{topic_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Отмена", callback_data=f"adm:article:{topic_id}"
                )
            ],
        ]
    )


def admin_article_global_slots_kb(weekdays: list[int], hour: int) -> InlineKeyboardMarkup:
    from app.services.articles import WEEKDAY_SHORT

    days = set(weekdays)
    day_row: list[InlineKeyboardButton] = []
    for i, name in enumerate(WEEKDAY_SHORT):
        mark = "✓" if i in days else ""
        day_row.append(
            InlineKeyboardButton(
                text=f"{mark}{name}".strip() or name,
                callback_data=f"adm:articles:swd:{i}",
            )
        )
    rows = [day_row[:4], day_row[4:]]
    hour_row: list[InlineKeyboardButton] = []
    for h in (12, 15, 17, 19, 21):
        mark = "✓" if int(hour) == h else ""
        hour_row.append(
            InlineKeyboardButton(
                text=f"{mark}{h}:00".strip(),
                callback_data=f"adm:articles:shr:{h}",
            )
        )
    rows.append(hour_row)
    rows.append(
        [
            InlineKeyboardButton(
                text="✏️ Другой час…",
                callback_data="adm:articles:shrx",
            )
        ]
    )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:articles")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_article_sched_kb(
    topic_id: int,
    choices: list[tuple],
    *,
    current: object | None = None,
) -> InlineKeyboardMarkup:
    """choices: list[(date, occupied: bool)]."""
    from app.services.articles import format_slot_date

    rows: list[list[InlineKeyboardButton]] = []
    for d, occupied in choices:
        iso = d.isoformat()
        cur = current is not None and d == current
        if cur:
            label = f"✓ {format_slot_date(d)}"
        elif occupied:
            label = f"· {format_slot_date(d)} (занят)"
        else:
            label = f"{format_slot_date(d)}"
        if occupied and not cur:
            # still allow? no — skip clickable occupied
            rows.append(
                [
                    InlineKeyboardButton(
                        text=label[:64],
                        callback_data=f"adm:article:sched:{topic_id}",
                    )
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=label[:64],
                        callback_data=f"adm:article:slot:{topic_id}:{iso}",
                    )
                ]
            )
    if not rows:
        rows.append(
            [
                InlineKeyboardButton(
                    text="(нет слотов — настрой дни)",
                    callback_data="adm:articles:slots",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data=f"adm:article:{topic_id}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_article_chats_kb(
    topic_id: int, groups: list, selected_ids: set[int]
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="👤 Люди…", callback_data=f"adm:article:users:{topic_id}"
            )
        ]
    ]
    for g in groups:
        mark = "✓ " if g.id in selected_ids else ""
        title = (g.title or str(g.chat_id))[:40]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}👥 {title}".strip()[:64],
                    callback_data=f"adm:article:cg:{topic_id}:{g.id}",
                )
            ]
        )
    if len(rows) == 1:
        rows.append(
            [
                InlineKeyboardButton(
                    text="(нет известных групп)",
                    callback_data=f"adm:article:dest:{topic_id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="✅ Готово", callback_data=f"adm:article:{topic_id}"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_BACK, callback_data=f"adm:article:dest:{topic_id}"
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_article_users_kb(
    topic_id: int, users: list, selected_ids: set[int]
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="👥 Группы…", callback_data=f"adm:article:chats:{topic_id}"
            )
        ]
    ]
    for u in users:
        mark = "✓ " if u.id in selected_ids else ""
        label = f"{u.display_name} ({u.short_code})"[:40]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}👤 {label}".strip()[:64],
                    callback_data=f"adm:article:cu:{topic_id}:{u.id}",
                )
            ]
        )
    if len(rows) == 1:
        rows.append(
            [
                InlineKeyboardButton(
                    text="(нет пользователей)",
                    callback_data=f"adm:article:dest:{topic_id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="✅ Готово", callback_data=f"adm:article:{topic_id}"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_BACK, callback_data=f"adm:article:dest:{topic_id}"
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_article_dest_kb(
    topic_id: int, *, groups_n: int, users_n: int
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"👥 Группы · {groups_n}",
                    callback_data=f"adm:article:chats:{topic_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"👤 Люди · {users_n}",
                    callback_data=f"adm:article:users:{topic_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text=ui.BTN_BACK, callback_data=f"adm:article:{topic_id}"
                )
            ],
        ]
    )


def admin_bcast_article_topics_kb(topics: list) -> InlineKeyboardMarkup:
    from app.services.articles import topic_schedule_label

    rows: list[list[InlineKeyboardButton]] = []
    for t in topics:
        if not t.active:
            continue
        label = f"{t.title} · {topic_schedule_label(t)}"[:64]
        rows.append(
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"adm:bcast:art:{t.id}"
                )
            ]
        )
    if not rows:
        rows.append(
            [
                InlineKeyboardButton(
                    text="(нет активных тем)", callback_data="adm:bcast"
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:bcast")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_bcast_article_targets_kb(
    topic_id: int, groups: list, users: list | None = None
) -> InlineKeyboardMarkup:
    users = users or []
    rows = [
        [
            InlineKeyboardButton(
                text="👤 Мне в личку (превью)",
                callback_data=f"adm:bcast:artgo:{topic_id}:me",
            )
        ],
        [
            InlineKeyboardButton(
                text="📣 Всем получателям темы",
                callback_data=f"adm:bcast:artgo:{topic_id}:all",
            )
        ],
    ]
    for g in groups:
        title = (g.title or str(g.chat_id))[:40]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"👥 {title}",
                    callback_data=f"adm:bcast:artgo:{topic_id}:g{g.id}",
                )
            ]
        )
    for u in users:
        label = f"{u.display_name} ({u.short_code})"[:40]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"👤 {label}",
                    callback_data=f"adm:bcast:artgo:{topic_id}:u{u.id}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:bcast")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_nn_prompt_view_kb(idx: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=ui.BTN_ADM_NN_PROMPT_DATA,
                    callback_data=f"adm:nnprompt:data:{idx}",
                )
            ],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnprompts")],
        ]
    )


def admin_nn_prompt_data_kb(idx: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=ui.BTN_BACK, callback_data=f"adm:nnprompt:{idx}"
                )
            ]
        ]
    )


def admin_nn_logs_kb(
    items: list[dict],
    *,
    page: int,
    total: int,
    page_size: int = 8,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for h in items:
        lid = h.get("id")
        kind = h.get("kind") or "?"
        status = h.get("status") or "?"
        when_full = ui.format_user_datetime(h.get("finished_at"))
        # dd.mm.YYYY HH:MM → HH:MM (Moscow)
        when = (
            when_full[-5:]
            if when_full and when_full != "—" and len(when_full) >= 5
            else "??:??"
        )
        qcost = int(h.get("quota_cost") or 0)
        toks = int(h.get("prompt_tokens") or 0) + int(h.get("output_tokens") or 0)
        cost = f"{qcost}q" if qcost > 0 else f"{toks}t"
        mark = "✓" if status == "ok" else "!"
        who = h.get("user_label") or "?"
        label = f"{mark} #{lid} {when} {kind} {who} {cost}"[:64]
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=f"adm:nnlog:{lid}:{page}")]
        )
    pages = max(1, (total + page_size - 1) // page_size) if total else 1
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"adm:nnlogs:{page - 1}")
        )
    if pages > 1:
        nav.append(
            InlineKeyboardButton(
                text=f"{page + 1}/{pages}", callback_data="adm:noop"
            )
        )
    if page + 1 < pages:
        nav.append(
            InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"adm:nnlogs:{page + 1}")
        )
    if nav:
        rows.append(nav)
    rows.append(
        [InlineKeyboardButton(text="🔄 Обновить", callback_data=f"adm:nnlogs:{page}")]
    )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnload")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_nn_log_detail_kb(log_id: int, page: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📤 Отправлено",
                    callback_data=f"adm:nnlogv:{log_id}:req:0:{page}",
                ),
                InlineKeyboardButton(
                    text="📥 Ответ",
                    callback_data=f"adm:nnlogv:{log_id}:resp:0:{page}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=ui.BTN_BACK, callback_data=f"adm:nnlogs:{page}"
                )
            ],
        ]
    )


def admin_agent_runs_kb(
    items: list,
    *,
    page: int,
    total: int,
    page_size: int = 10,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for row in items:
        rid = getattr(row, "id", None)
        who = getattr(row, "user_label", None) or "?"
        kind = getattr(row, "kind", None) or "?"
        status = getattr(row, "status", None) or "?"
        mark = "✓" if status == "ok" else "!"
        label = f"{mark} #{rid} {kind} {who}"[:64]
        rows.append(
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"adm:agruni:{rid}:{page}"
                )
            ]
        )
    pages = max(1, (total + page_size - 1) // page_size) if total else 1
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"adm:agruns:{page - 1}")
        )
    if pages > 1:
        nav.append(
            InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop")
        )
    if page + 1 < pages:
        nav.append(
            InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"adm:agruns:{page + 1}")
        )
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnload")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_agent_run_detail_kb(run_id: int, page: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=ui.BTN_BACK, callback_data=f"adm:agruns:{page}"
                )
            ]
        ]
    )


def _agfb_chip(code: str, current: str, label: str) -> str:
    return f"✓ {label}" if code == current else label


def admin_agent_feedback_kb(
    items: list,
    *,
    page: int,
    total: int,
    page_size: int,
    kind_code: str,
    sev_code: str,
    counts: dict[int, tuple[int, str]] | None = None,
) -> InlineKeyboardMarkup:
    """Short number buttons. The readable lines live in the message text."""
    del counts  # list text already shows the counts
    rows: list[list[InlineKeyboardButton]] = []
    number_row: list[InlineKeyboardButton] = []
    start = page * page_size
    for offset, row in enumerate(items, start=1):
        rid = int(getattr(row, "id", 0) or 0)
        number_row.append(
            InlineKeyboardButton(
                text=str(start + offset),
                callback_data=f"adm:agfbi:{rid}:{page}:{kind_code}:{sev_code}:0",
            )
        )
        if len(number_row) == 4:
            rows.append(number_row)
            number_row = []
    if number_row:
        rows.append(number_row)

    pages = max(1, (total + page_size - 1) // page_size) if total else 1
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text="◀️",
                callback_data=f"adm:agfb:{page - 1}:{kind_code}:{sev_code}",
            )
        )
    nav.append(
        InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop")
    )
    if page + 1 < pages:
        nav.append(
            InlineKeyboardButton(
                text="▶️",
                callback_data=f"adm:agfb:{page + 1}:{kind_code}:{sev_code}",
            )
        )
    rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(
                text="✓ все" if kind_code == "all" and sev_code == "all" else "все",
                callback_data="adm:agfb:0:all:all",
            ),
            InlineKeyboardButton(
                text=_agfb_chip("bug", kind_code, "🐞"),
                callback_data=f"adm:agfb:0:bug:{sev_code}",
            ),
            InlineKeyboardButton(
                text=_agfb_chip("fail", kind_code, "🛠"),
                callback_data=f"adm:agfb:0:fail:{sev_code}",
            ),
            InlineKeyboardButton(
                text=_agfb_chip("idea", kind_code, "💡"),
                callback_data=f"adm:agfb:0:idea:{sev_code}",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=_agfb_chip("data", kind_code, "❓"),
                callback_data=f"adm:agfb:0:data:{sev_code}",
            ),
            InlineKeyboardButton(
                text=_agfb_chip("fric", kind_code, "⚠️"),
                callback_data=f"adm:agfb:0:fric:{sev_code}",
            ),
            InlineKeyboardButton(
                text=_agfb_chip("low", sev_code, "🟢"),
                callback_data=f"adm:agfb:0:{kind_code}:low",
            ),
            InlineKeyboardButton(
                text=_agfb_chip("med", sev_code, "🟠"),
                callback_data=f"adm:agfb:0:{kind_code}:med",
            ),
            InlineKeyboardButton(
                text=_agfb_chip("high", sev_code, "🔴"),
                callback_data=f"adm:agfb:0:{kind_code}:high",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="Частые",
                callback_data=f"adm:agfba:{kind_code}",
            ),
            InlineKeyboardButton(
                text="Сводка",
                callback_data="adm:agfbd:day",
            ),
        ]
    )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:nnload")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_agent_feedback_detail_kb(
    run_id: int,
    page: int,
    kind_code: str,
    sev_code: str,
    *,
    chunk: int = 0,
    chunks: int = 1,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if chunks > 1:
        nav: list[InlineKeyboardButton] = []
        if chunk > 0:
            nav.append(
                InlineKeyboardButton(
                    text="◀️",
                    callback_data=(
                        f"adm:agfbi:{run_id}:{page}:{kind_code}:{sev_code}:{chunk - 1}"
                    ),
                )
            )
        nav.append(
            InlineKeyboardButton(
                text=f"{chunk + 1}/{chunks}",
                callback_data="adm:noop",
            )
        )
        if chunk + 1 < chunks:
            nav.append(
                InlineKeyboardButton(
                    text="▶️",
                    callback_data=(
                        f"adm:agfbi:{run_id}:{page}:{kind_code}:{sev_code}:{chunk + 1}"
                    ),
                )
            )
        rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_BACK,
                callback_data=f"adm:agfb:{page}:{kind_code}:{sev_code}",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_agent_feedback_agg_kb(kind_code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=ui.BTN_BACK,
                    callback_data=f"adm:agfb:0:{kind_code}:all",
                )
            ]
        ]
    )


def admin_agent_feedback_digest_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Сутки", callback_data="adm:agfbd:day"),
                InlineKeyboardButton(text="Неделя", callback_data="adm:agfbd:week"),
            ],
            [
                InlineKeyboardButton(
                    text=ui.BTN_BACK, callback_data="adm:agfb:0:all:all"
                )
            ],
        ]
    )


def admin_nn_log_chunk_kb(
    log_id: int, which: str, chunk: int, page: int, *, has_prev: bool, has_next: bool
) -> InlineKeyboardMarkup:
    nav: list[InlineKeyboardButton] = []
    if has_prev:
        nav.append(
            InlineKeyboardButton(
                text=ui.ICO_PREV,
                callback_data=f"adm:nnlogv:{log_id}:{which}:{chunk - 1}:{page}",
            )
        )
    nav.append(
        InlineKeyboardButton(
            text="Карточка", callback_data=f"adm:nnlog:{log_id}:{page}"
        )
    )
    if has_next:
        nav.append(
            InlineKeyboardButton(
                text=ui.ICO_NEXT,
                callback_data=f"adm:nnlogv:{log_id}:{which}:{chunk + 1}:{page}",
            )
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            nav,
            [
                InlineKeyboardButton(
                    text=ui.BTN_BACK, callback_data=f"adm:nnlogs:{page}"
                )
            ],
        ]
    )


def admin_action_logs_kb(
    items: list[dict],
    *,
    page: int,
    total: int,
    page_size: int = 8,
    user_id: int | None = None,
) -> InlineKeyboardMarkup:
    """Global or per-user action log list.

    Callbacks:
      adm:actlogs:{page}
      adm:actlogs:u:{user_id}:{page}
      adm:actlog:{id}:{page}
      adm:actlog:{id}:u:{user_id}:{page}
    """
    prefix = f"adm:actlogs:u:{user_id}" if user_id is not None else "adm:actlogs"
    rows: list[list[InlineKeyboardButton]] = []
    for h in items:
        lid = h.get("id")
        when = ui.format_user_datetime(h.get("created_at"))
        code = h.get("code") or "?"
        label_act = (h.get("label") or h.get("action") or "?")[:28]
        detail = (h.get("detail") or "").replace("\n", " ")
        if detail:
            detail = detail[:24]
            title = f"{when} {code} {label_act} · {detail}"
        else:
            title = f"{when} {code} {label_act}"
        if user_id is not None:
            cb = f"adm:actlog:{lid}:u:{user_id}:{page}"
        else:
            cb = f"adm:actlog:{lid}:{page}"
        rows.append([InlineKeyboardButton(text=title[:64], callback_data=cb)])
    pages = max(1, (total + page_size - 1) // page_size) if total else 1
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"{prefix}:{page - 1}")
        )
    if pages > 1:
        nav.append(
            InlineKeyboardButton(
                text=f"{page + 1}/{pages}", callback_data="adm:noop"
            )
        )
    if page + 1 < pages:
        nav.append(
            InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"{prefix}:{page + 1}")
        )
    if nav:
        rows.append(nav)
    rows.append(
        [InlineKeyboardButton(text="🔄 Обновить", callback_data=f"{prefix}:{page}")]
    )
    back = "adm:users" if user_id is not None else "adm:home"
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_action_log_detail_kb(
    log_id: int,
    page: int,
    *,
    user_id: int | None = None,
) -> InlineKeyboardMarkup:
    if user_id is not None:
        back = f"adm:actlogs:u:{user_id}:{page}"
    else:
        back = f"adm:actlogs:{page}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data=back)]
        ]
    )


def current_exercises_kb(items: list[tuple], *, page: int = 0) -> InlineKeyboardMarkup:
    """items: list of (exercise_id, label)."""
    page_size = 10
    start = page * page_size
    chunk = items[start : start + page_size]
    rows = [
        [InlineKeyboardButton(text=label[:64], callback_data=f"adm:cur:ex:{ex_id}")]
        for ex_id, label in chunk
    ]
    nav = []
    pages = max(1, (len(items) + page_size - 1) // page_size) if items else 1
    if page > 0:
        nav.append(InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"adm:cur:p:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"adm:cur:p:{page + 1}"))
    if nav:
        rows.append(nav)
    if not chunk:
        rows.append([InlineKeyboardButton(text="📭 Пока пусто", callback_data="adm:noop")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_users_kb(users: list) -> InlineKeyboardMarkup:
    rows = []
    for u in users:
        if u.is_admin:
            mark = "⭐ admin"
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{mark} · {u.short_code} {u.display_name}",
                        callback_data="adm:noop",
                    )
                ]
            )
        else:
            flag = "✓" if u.is_program_admin else "✗"
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"[{flag} прог] {u.short_code} · {u.display_name}",
                        callback_data=f"adm:u:prog:{u.id}",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🧾 Лог · {u.short_code}",
                    callback_data=f"adm:actlogs:u:{u.id}:0",
                )
            ]
        )
    if not rows:
        rows.append([InlineKeyboardButton(text="📭 Пока никого", callback_data="adm:noop")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def templates_list_kb(templates: list) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"📋 {t.name}", callback_data=f"adm:tpl:{t.id}")]
        for t in templates
    ]
    rows.append([InlineKeyboardButton(text="➕ Новый шаблон", callback_data="adm:tpl:new")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def template_detail_kb(template_id: int, exercises: list | None = None) -> InlineKeyboardMarkup:
    rows = []
    for ex in exercises or []:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{ex.position + 1}. {ex.name}",
                    callback_data=f"adm:ex:view:{ex.id}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text="➕ Упражнение", callback_data=f"adm:ex:add:{template_id}")]
    )
    rows.append(
        [btn("🗑️ Удалить шаблон", f"adm:tpl:del:{template_id}")]
    )
    rows.append([InlineKeyboardButton(text="⬅️ К шаблонам", callback_data="adm:templates")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def template_delete_confirm_kb(template_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                btn("🗑️ Да, удалить", f"adm:tpl:delok:{template_id}"),
                btn(ui.BTN_CANCEL, f"adm:tpl:{template_id}"),
            ],
            [btn(ui.BTN_BACK, f"adm:tpl:{template_id}")],
        ]
    )


def exercise_edit_kb(
    exercise_id: int,
    template_id: int,
    *,
    back: str | None = None,
) -> InlineKeyboardMarkup:
    back_cb = back or f"adm:tpl:{template_id}"
    back_label = "⬅️ К текущим" if back_cb == "adm:current" else "⬅️ К шаблону"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⬆️ Выше", callback_data=f"adm:ex:up:{exercise_id}"),
                InlineKeyboardButton(text="⬇️ Ниже", callback_data=f"adm:ex:dn:{exercise_id}"),
            ],
            [InlineKeyboardButton(text="✏️ Переименовать", callback_data=f"adm:ex:name:{exercise_id}")],
            [InlineKeyboardButton(text="🏋️ Тренажёр", callback_data=f"adm:ex:mach:{exercise_id}")],
            [InlineKeyboardButton(text="💪 Мышцы", callback_data=f"adm:ex:mus:{exercise_id}")],
            [InlineKeyboardButton(text="🔗 Суперсет-пара", callback_data=f"adm:ex:pair:{exercise_id}")],
            [InlineKeyboardButton(text="⚖️ Нагрузка (свой/внешний)", callback_data=f"adm:ex:bw:{exercise_id}")],
            [InlineKeyboardButton(text="⏱ На время", callback_data=f"adm:ex:timed:{exercise_id}")],
            [InlineKeyboardButton(text="🎯 Цели (подходы/повторы)", callback_data=f"adm:ex:tgt:{exercise_id}")],
            [InlineKeyboardButton(text="↗️ В другой шаблон", callback_data=f"adm:ex:move:{exercise_id}")],
            [btn("🗑️ Удалить упражнение", f"adm:ex:del:{exercise_id}")],
            [InlineKeyboardButton(text=back_label, callback_data=back_cb)],
        ]
    )


def exercise_delete_confirm_kb(
    exercise_id: int,
    template_id: int,
    *,
    back: str | None = None,
) -> InlineKeyboardMarkup:
    back_cb = back or f"adm:tpl:{template_id}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                btn("🗑️ Да, удалить", f"adm:ex:delok:{exercise_id}"),
                btn(ui.BTN_CANCEL, f"adm:ex:view:{exercise_id}"),
            ],
            [btn(ui.BTN_BACK, back_cb)],
        ]
    )


def exercise_move_kb(exercise_id: int, templates: list, current_template_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=t.name, callback_data=f"adm:ex:mvto:{exercise_id}:{t.id}")]
        for t in templates
        if t.id != current_template_id
    ]
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data=f"adm:ex:view:{exercise_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def rotation_today_kb(
    days: list, *, current_id: int | None, can_start: bool
) -> InlineKeyboardMarkup:
    rows = []
    for tpl in days:
        mark = "➡️ " if current_id and tpl.id == current_id else ""
        action = "go" if can_start else "view"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}{tpl.name}",
                    callback_data=f"td:{action}:{tpl.id}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def schedule_kb(
    assignments: dict[int, str], *, mode: str = "weekdays"
) -> InlineKeyboardMarkup:
    names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    rows = []
    for weekday, label in enumerate(names):
        current = assignments.get(weekday, "—")
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📅 {label}: {current}",
                    callback_data=f"adm:sch:{weekday}",
                )
            ]
        )
    if mode == "rotation":
        rows.append([btn("🔁 Ротация дней", "adm:rot")])
    rows.append([btn("🔀 Режим расписания", "adm:schmode")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def rotation_editor_kb(
    templates: list, reminder_days: set[int] | None
) -> InlineKeyboardMarkup:
    """reminder_days None = every day. Empty set = no automatic reminders."""
    short = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    rows: list[list] = []
    last = len(templates) - 1
    for i, tpl in enumerate(templates):
        up = btn("⬆️", f"adm:rot:up:{tpl.id}") if i else btn("·", "adm:noop")
        down = btn("⬇️", f"adm:rot:dn:{tpl.id}") if i < last else btn("·", "adm:noop")
        rows.append(
            [up, btn(f"{i + 1}. {tpl.name}"[:40], f"adm:rot:ren:{tpl.id}"), down]
        )
    rows.append([btn("➕ День ротации", "adm:rot:add")])
    active = set(range(7)) if reminder_days is None else set(reminder_days)
    marks = []
    for wd, name in enumerate(short):
        flag = "✅" if wd in active else "·"
        marks.append(btn(f"{flag}{name}", f"adm:rot:rem:{wd}"))
    rows.append(marks[:4])
    rows.append(marks[4:])
    rows.append(
        [
            btn("Каждый день", "adm:rot:rem:all"),
            btn("Без напоминаний", "adm:rot:rem:none"),
        ]
    )
    rows.append([btn("По дням недели", "adm:schmode:weekdays")])
    rows.append([btn(ui.BTN_BACK, "adm:schedule")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def schedule_mode_kb(mode: str) -> InlineKeyboardMarkup:
    rows = [
        [btn("📅 По дням недели", "adm:schmode:weekdays")],
        [btn("🔁 Ротация (A/B/C)", "adm:schmode:rotation")],
        [btn(ui.BTN_BACK, "adm:schedule")],
    ]
    _ = mode
    return InlineKeyboardMarkup(inline_keyboard=rows)


def schedule_pick_template_kb(weekday: int, templates: list) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=t.name, callback_data=f"adm:schset:{weekday}:{t.id}")]
        for t in templates
    ]
    rows.append(
        [btn("🧹 Очистить день", f"adm:schclear:{weekday}")]
    )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:schedule")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


ARCHIVE_PAGE = 8


def _page_nav(page: int, total: int, prefix: str) -> list[list[InlineKeyboardButton]]:
    pages = max(1, (total + ARCHIVE_PAGE - 1) // ARCHIVE_PAGE)
    if pages <= 1:
        return []
    row = []
    if page > 0:
        row.append(InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"{prefix}:{page - 1}"))
    row.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop"))
    if page + 1 < pages:
        row.append(InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"{prefix}:{page + 1}"))
    return [row]


def admin_ex_add_menu_kb(template_id: int) -> InlineKeyboardMarkup:
    """Source menu when adding an exercise to a template."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=ui.BTN_EX_SEARCH, callback_data="xs:start")],
            [
                InlineKeyboardButton(
                    text=ui.BTN_POOL_MINE, callback_data=f"adm:ex:pool:{template_id}:m"
                )
            ],
            [
                InlineKeyboardButton(
                    text=ui.BTN_POOL_ARCHIVE,
                    callback_data=f"adm:ex:pool:{template_id}:a",
                )
            ],
            [
                InlineKeyboardButton(
                    text="➕ Новое упражнение",
                    callback_data=f"adm:ex:new:{template_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📷 С фото", callback_data=f"adm:ex:photo:{template_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К шаблону", callback_data=f"adm:tpl:{template_id}"
                )
            ],
        ]
    )


def archive_pick_kb(
    template_id: int,
    items: list,
    page: int = 0,
    *,
    in_template_keys: set[str] | None = None,
    scope: str = "archive",
) -> InlineKeyboardMarkup:
    """Scoped catalog; exercises already in this template are shown as ✓ (noop)."""
    in_tpl = in_template_keys or set()
    scope_key = "m" if (scope or "archive").startswith("m") else "a"
    start = page * ARCHIVE_PAGE
    chunk = items[start : start + ARCHIVE_PAGE]
    rows = []
    for item in chunk:
        if item.name_key in in_tpl:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"✓ {item.name}",
                        callback_data="adm:noop",
                    )
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=item.name,
                        callback_data=f"adm:ex:from:{template_id}:{item.id}",
                    )
                ]
            )
    if not chunk:
        empty = (
            ui.BTN_EX_SEARCH_EMPTY_MINE
            if scope_key == "m"
            else ui.BTN_EX_SEARCH_EMPTY_ARCH
        )
        rows.append([InlineKeyboardButton(text=empty, callback_data="adm:noop")])
    rows.extend(_page_nav(page, len(items), f"adm:ex:pick:{template_id}:{scope_key}"))
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_BACK, callback_data=f"adm:ex:add:{template_id}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def archive_list_kb(
    items: list, page: int = 0, *, prefix: str = "adm:arch"
) -> InlineKeyboardMarkup:
    start = page * ARCHIVE_PAGE
    chunk = items[start : start + ARCHIVE_PAGE]
    # Always open via adm:arch:v — ownership gated in handler
    page_cb = f"{prefix}:p"
    rows = [
        [InlineKeyboardButton(text=item.name, callback_data=f"adm:arch:v:{item.id}")]
        for item in chunk
    ]
    if not chunk:
        rows.append([InlineKeyboardButton(text="📭 Пока пусто", callback_data="adm:noop")])
    rows.extend(_page_nav(page, len(items), page_cb))
    if prefix == "adm:myex":
        rows.append(
            [InlineKeyboardButton(text=ui.BTN_EX_SEARCH, callback_data="xs:start")]
        )
        rows.append(
            [InlineKeyboardButton(text="📷 С фото", callback_data="adm:myex:photo")]
        )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def machine_photo_confirm_kb(
    *,
    tpl_id: int | None = None,
    name_dups: list[tuple[int, str]] | None = None,
    machine_dup: bool = False,
) -> InlineKeyboardMarkup:
    """Confirm save; when duplicates — use existing / force create / cancel.

    name_dups: list of (archive_id, short_label).
    """
    _ = tpl_id
    rows: list[list[InlineKeyboardButton]] = []
    for arch_id, label in (name_dups or [])[:3]:
        short = (label or "?")[:28]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📦 Взять: {short}",
                    callback_data=f"adm:photo:use:{arch_id}",
                )
            ]
        )
    if name_dups:
        rows.append([btn("➕ Всё равно создать своё", "adm:photo:ok")])
    elif machine_dup:
        rows.append([btn("✅ Всё равно сохранить", "adm:photo:ok")])
    else:
        rows.append([btn("✅ Сохранить", "adm:photo:ok")])
    rows.append([btn("❌ Отмена", "adm:photo:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def archive_item_kb(
    item_id: int, *, back: str = "adm:archive"
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💪 Мышцы", callback_data=f"adm:arch:mus:{item_id}")],
            [InlineKeyboardButton(text="🔗 Суперсет-пара", callback_data=f"adm:arch:pair:{item_id}")],
            [
                InlineKeyboardButton(
                    text="⚖️ Нагрузка (свой/внешний)",
                    callback_data=f"adm:arch:bw:{item_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⏱ На время",
                    callback_data=f"adm:arch:timed:{item_id}",
                )
            ],
            [btn("🗑️ Удалить", f"adm:arch:del:{item_id}")],
            [btn("⬅️ Назад", back)],
        ]
    )


def muscle_groups_kb(
    *,
    selected: list[str],
    zone_idx: int,
    callback_prefix: str,
    back_cb: str,
) -> InlineKeyboardMarkup:
    """Toggle keyboard by zone. callback_prefix e.g. adm:ex:mus:12 or adm:arch:mus:3."""
    from app.data.muscle_groups import MUSCLE_BY_KEY, MUSCLE_KEY_INDEX, MUSCLE_ZONES

    zone_idx = max(0, min(zone_idx, len(MUSCLE_ZONES) - 1))
    zone_label, zone_keys = MUSCLE_ZONES[zone_idx]
    selected_set = set(selected)
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=f"📂 {zone_label}", callback_data="adm:noop")]
    ]
    row: list[InlineKeyboardButton] = []
    for key in zone_keys:
        idx = MUSCLE_KEY_INDEX[key]
        mark = "✓ " if key in selected_set else ""
        label = f"{mark}{MUSCLE_BY_KEY[key]}"[:32]
        row.append(
            InlineKeyboardButton(
                text=label, callback_data=f"{callback_prefix}:t:{idx}"
            )
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    nav: list[InlineKeyboardButton] = []
    if zone_idx > 0:
        nav.append(
            InlineKeyboardButton(
                text=ui.ICO_PREV, callback_data=f"{callback_prefix}:z:{zone_idx - 1}"
            )
        )
    nav.append(
        InlineKeyboardButton(
            text=f"{zone_idx + 1}/{len(MUSCLE_ZONES)}", callback_data="adm:noop"
        )
    )
    if zone_idx + 1 < len(MUSCLE_ZONES):
        nav.append(
            InlineKeyboardButton(
                text=ui.ICO_NEXT, callback_data=f"{callback_prefix}:z:{zone_idx + 1}"
            )
        )
    rows.append(nav)
    rows.append([btn("✅ Готово", f"{callback_prefix}:done")])
    rows.append([btn(ui.BTN_BACK, back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_home_kb(*, is_admin: bool = False, viewing_other: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=ui.BTN_HIST_SESSIONS, callback_data="hist:sessions")],
        [InlineKeyboardButton(text=ui.BTN_HIST_EXERCISES, callback_data="hist:exercises")],
        [InlineKeyboardButton(text=ui.BTN_HIST_EXCEL, callback_data="hist:xlsx")],
    ]
    if viewing_other:
        rows.append([InlineKeyboardButton(text=ui.BTN_HIST_WEEK, callback_data="hist:week")])
        rows.append([InlineKeyboardButton(text=ui.BTN_HIST_ATHLETES, callback_data="hist:athletes")])
    else:
        rows.append([InlineKeyboardButton(text=ui.BTN_HIST_EDIT_LAST, callback_data="hist:editlast")])
        if is_admin:
            rows.append(
                [InlineKeyboardButton(text=ui.BTN_HIST_OTHERS, callback_data="hist:athletes")]
            )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_athletes_kb(
    users: list,
    *,
    page: int = 0,
    back: str = "hist:home",
) -> InlineKeyboardMarkup:
    page_size = 8
    start = page * page_size
    chunk = users[start : start + page_size]
    rows = []
    for u in chunk:
        mark = "⭐ " if getattr(u, "is_admin", False) else "👤 "
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}{u.short_code} · {u.display_name}",
                    callback_data=f"hist:au:{u.id}",
                )
            ]
        )
    nav = []
    pages = max(1, (len(users) + page_size - 1) // page_size) if users else 1
    if page > 0:
        nav.append(InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"hist:ap:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"hist:ap:{page + 1}"))
    if nav:
        rows.append(nav)
    if not chunk:
        rows.append([InlineKeyboardButton(text="📭 Пока никого", callback_data="adm:noop")])
    back_label = ui.BTN_HIST_ADMIN if back == "adm:home" else ui.BTN_HIST_MY
    rows.append([InlineKeyboardButton(text=back_label, callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_sessions_kb(sessions: list, *, back: str = "hist:home") -> InlineKeyboardMarkup:
    rows = []
    for ws in sessions:
        title = ws.template.name if ws.template else "Тренировка"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📅 {ui.format_user_date(ws.session_date)} · {title}",
                    callback_data=f"hist:s:{ws.id}",
                )
            ]
        )
    if not rows:
        rows.append([InlineKeyboardButton(text="📭 Пока пусто", callback_data="adm:noop")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_exercises_kb(names: list[str], page: int = 0, *, back: str = "hist:home") -> InlineKeyboardMarkup:
    page_size = 8
    start = page * page_size
    chunk = names[start : start + page_size]
    rows = [
        [InlineKeyboardButton(text=f"💪 {name}", callback_data=f"hist:e:{start + offset}")]
        for offset, name in enumerate(chunk)
    ]
    nav = []
    pages = max(1, (len(names) + page_size - 1) // page_size) if names else 1
    if page > 0:
        nav.append(InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"hist:ep:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"hist:ep:{page + 1}"))
    if nav:
        rows.append(nav)
    if not chunk:
        rows.append([InlineKeyboardButton(text="📭 Пока пусто", callback_data="adm:noop")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_session_detail_kb(
    session_id: int,
    *,
    can_edit: bool,
    back: str = "hist:sessions",
) -> InlineKeyboardMarkup:
    rows = []
    if can_edit:
        rows.append(
            [InlineKeyboardButton(text=ui.BTN_HIST_EDIT_SETS, callback_data=f"hist:edit:{session_id}")]
        )
        rows.append([bad(ui.BTN_HIST_DELETE_SESSION, f"hist:sdel:{session_id}")])
    rows.append([btn(ui.BTN_BACK, back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_delete_session_kb(session_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                bad(ui.BTN_HIST_DELETE_CONFIRM, f"hist:sdelok:{session_id}"),
                btn(ui.BTN_CANCEL, f"hist:s:{session_id}"),
            ]
        ]
    )


def history_edit_sets_kb(sets: list, session_id: int) -> InlineKeyboardMarkup:
    from app.services.progression import duration_of, format_segment

    rows = []
    for s in sets:
        drop = f" d{s.drop_index}" if (s.drop_index or 0) else ""
        seg = format_segment(
            int(s.reps or 0), float(s.weight or 0), duration_sec=duration_of(s)
        )
        label = f"#{s.set_number}{drop}: {seg} · {s.exercise_name}"
        rows.append(
            [InlineKeyboardButton(text=label[:64], callback_data=f"hist:es:{s.id}")]
        )
    if not rows:
        rows.append([InlineKeyboardButton(text="📭 Пусто", callback_data="adm:noop")])
    rows.append([InlineKeyboardButton(text="⬅️ К тренировке", callback_data=f"hist:s:{session_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_edit_set_kb(
    set_id: int, session_id: int, *, timed: bool = False
) -> InlineKeyboardMarkup:
    if timed:
        rows = [
            [InlineKeyboardButton(text="⏱ Изменить секунды", callback_data=f"hist:er:{set_id}")],
        ]
    else:
        rows = [
            [InlineKeyboardButton(text="⚖️ Изменить вес", callback_data=f"hist:ew:{set_id}")],
            [InlineKeyboardButton(text="🔢 Изменить повторы", callback_data=f"hist:er:{set_id}")],
        ]
    rows.extend(
        [
            [bad("🗑️ Удалить подход", f"hist:edel:{set_id}")],
            [btn("⬅️ К подходам", f"hist:edit:{session_id}")],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_back_kb(to: str = "hist:home") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=ui.BTN_BACK, callback_data=to)]]
    )


def coach_menu_kb(
    *, online: bool, turns: int = 0, profile_enabled: bool = False
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if online:
        rows.append(
            [InlineKeyboardButton(text=ui.BTN_COACH_CHAT, callback_data="coach:chat")]
        )
    if online and profile_enabled:
        rows.extend(
            [
                [InlineKeyboardButton(text=ui.BTN_COACH_WEEK, callback_data="coach:week")],
                [InlineKeyboardButton(text=ui.BTN_COACH_MONTH, callback_data="coach:month")],
                [
                    InlineKeyboardButton(
                        text=ui.BTN_COACH_EXERCISE, callback_data="coach:exlist"
                    )
                ],
            ]
        )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_COACH_PROMPT, callback_data="coach:prompt")]
    )
    clear_label = ui.BTN_COACH_CLEAR
    if turns:
        clear_label = f"{ui.BTN_COACH_CLEAR} ({turns})"
    rows.append(
        [bad(clear_label, "coach:clear")]
    )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_COACH_REFRESH, callback_data="coach:refresh")]
    )
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="profile:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def coach_chat_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="coach:menu")],
        ]
    )


def coach_clear_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [bad(ui.BTN_COACH_CLEAR_OK, "coach:clearok")],
            [btn(ui.BTN_BACK, "coach:menu")],
        ]
    )


def coach_prompt_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="coach:menu")],
        ]
    )


def coach_exercises_kb(
    items: list[tuple[int, str]],
    *,
    page: int = 0,
    per_page: int = 8,
) -> InlineKeyboardMarkup:
    start = page * per_page
    chunk = items[start : start + per_page]
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=name[:40], callback_data=f"coach:e:{ex_id}")]
        for ex_id, name in chunk
    ]
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"coach:expage:{page - 1}"))
    if start + per_page < len(items):
        nav.append(InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"coach:expage:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="coach:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tennis_home_kb(
    active: list,
    *,
    can_create: bool,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for m in active:
        a = m.player_a.short_code if m.player_a else "?"
        b = m.player_b.short_code if m.player_b else "?"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"#{m.id} {a} vs {b}",
                    callback_data=f"tn:m:{m.id}",
                )
                
            ]
        )
    if can_create:
        rows.append([ok(ui.BTN_TN_NEW, "tn:new")])
    rows.append(
        [
            InlineKeyboardButton(text=ui.BTN_TN_HISTORY, callback_data="tn:hist:0"),
            InlineKeyboardButton(text=ui.BTN_TN_STATS, callback_data="tn:stats"),
        ]
    )
    rows.append(
        [InlineKeyboardButton(text="🔄 Обновить", callback_data="tn:home")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tennis_pick_user_kb(
    users: list,
    *,
    step: str,
    exclude_id: int | None = None,
) -> InlineKeyboardMarkup:
    """step: a | b"""
    rows: list[list[InlineKeyboardButton]] = []
    for u in users:
        if exclude_id is not None and u.id == exclude_id:
            continue
        label = f"{u.short_code} · {u.display_name}"[:64]
        rows.append(
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"tn:pick:{step}:{u.id}"
                )
            ]
        )
    back = "tn:home" if step == "a" else "tn:new"
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tennis_match_kb(
    match,
    *,
    viewer_id: int,
    readonly: bool = False,
    is_admin: bool = False,
    hist_page: int | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    status = getattr(match, "status", None)
    status_v = status.value if hasattr(status, "value") else str(status) if status else ""
    is_player = viewer_id in (match.player_a_id, match.player_b_id)

    if not readonly and status_v == "active":
        rows.append([cta(ui.BTN_TN_SCORE, f"tn:score:{match.id}")])
        if is_player:
            rows.append([bad(ui.BTN_TN_LEAVE, f"tn:leave:{match.id}")])
        if is_admin and not is_player:
            rows.append([bad(ui.BTN_TN_ADMIN_CANCEL, f"tn:acancel:{match.id}")])

    if is_admin:
        if status_v == "finished":
            rows.append([cta(ui.BTN_TN_EDIT_SCORE, f"tn:edit:{match.id}")])
        rows.append([bad(ui.BTN_TN_DELETE, f"tn:del:{match.id}")])

    back = f"tn:hist:{hist_page}" if hist_page is not None else "tn:home"
    rows.append([btn(ui.BTN_BACK, back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tennis_delete_confirm_kb(
    match_id: int, *, hist_page: int | None = None
) -> InlineKeyboardMarkup:
    back = (
        f"tn:m:{match_id}"
        if hist_page is None
        else f"tn:hview:{match_id}:{hist_page}"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [bad(ui.BTN_TN_DELETE_OK, f"tn:delok:{match_id}")],
            [btn(ui.BTN_CANCEL, back)],
        ]
    )


def tennis_score_kb(
    match_id: int,
    *,
    side: str,
    label: str,
) -> InlineKeyboardMarkup:
    """side: a | b — quick 0..7 + custom + cancel."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for n in range(0, 8):
        row.append(
            InlineKeyboardButton(
                text=str(n), callback_data=f"tn:sc:{match_id}:{side}:{n}"
            )
        )
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [
            InlineKeyboardButton(
                text=ui.BTN_TN_CUSTOM_SCORE,
                callback_data=f"tn:scustom:{match_id}:{side}",
            )
        ]
    )
    rows.append(
        [InlineKeyboardButton(text=ui.BTN_CANCEL, callback_data=f"tn:m:{match_id}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tennis_history_kb(
    matches: list,
    *,
    page: int,
    total: int,
    per_page: int = 10,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for m in matches:
        a = m.player_a.short_code if m.player_a else "?"
        b = m.player_b.short_code if m.player_b else "?"
        if getattr(m.status, "value", str(m.status)) == "cancelled":
            text = f"#{m.id} {a} vs {b} · ✕"
        else:
            text = f"#{m.id} {a} {m.score_a}:{m.score_b} {b}"
        rows.append(
            [
                InlineKeyboardButton(
                    text=text[:64], callback_data=f"tn:hview:{m.id}:{page}"
                )
            ]
        )
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"tn:hist:{page - 1}")
        )
    if (page + 1) * per_page < total:
        nav.append(
            InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"tn:hist:{page + 1}")
        )
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data="tn:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tennis_stats_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data="tn:home")]
        ]
    )


def _prop_btn(text: str, data: str, *, kind: str | None = None) -> InlineKeyboardButton:
    """Same colors as the rest of the bot: ok / bad / cta / ai, otherwise plain."""
    label = text[:60]
    if kind == "ok":
        return ok(label, data)
    if kind == "bad":
        return bad(label, data)
    if kind == "cta":
        return cta(label, data)
    if kind == "ai":
        return ai(label, data)
    return btn(label, data)


def proposal_home_kb(pid: int, names: list[str], *, can_submit: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for i, name in enumerate(names):
        rows.append([_prop_btn(f"{i + 1}. {name}", f"prop:t:{pid}:{i}")])
    rows.append([_prop_btn("➕ Добавить шаблон", f"prop:nt:{pid}", kind="ok")])
    rows.append([_prop_btn("📅 График недели", f"prop:sc:{pid}")])
    if can_submit:
        rows.append([_prop_btn(ui.BTN_PROPOSAL_SUBMIT, f"prop:go:{pid}", kind="ok")])
    rows.append([_prop_btn(ui.BTN_PROPOSAL_CANCEL, f"prop:x:{pid}", kind="bad")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def proposal_template_kb(pid: int, ti: int, exercises: list[str]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for i, name in enumerate(exercises):
        rows.append([_prop_btn(f"{i + 1}. {name}", f"prop:e:{pid}:{ti}:{i}")])
    rows.append([_prop_btn("➕ Добавить упражнение", f"prop:ne:{pid}:{ti}", kind="ok")])
    rows.append([_prop_btn("✏️ Переименовать", f"prop:rt:{pid}:{ti}")])
    rows.append([_prop_btn("🗑️ Удалить", f"prop:dt:{pid}:{ti}", kind="bad")])
    rows.append([_prop_btn(ui.BTN_BACK, f"prop:h:{pid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def proposal_exercise_kb(pid: int, ti: int, ei: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_prop_btn("✏️ Переименовать", f"prop:re:{pid}:{ti}:{ei}")],
            [_prop_btn("🎯 Сеты и повторы", f"prop:se:{pid}:{ti}:{ei}")],
            [_prop_btn("🗑️ Удалить", f"prop:de:{pid}:{ti}:{ei}", kind="bad")],
            [_prop_btn(ui.BTN_BACK, f"prop:t:{pid}:{ti}")],
        ]
    )


def proposal_schedule_kb(pid: int, labels: list[str]) -> InlineKeyboardMarkup:
    rows = [[_prop_btn(label, f"prop:sd:{pid}:{i}")] for i, label in enumerate(labels)]
    rows.append([_prop_btn(ui.BTN_BACK, f"prop:h:{pid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def proposal_day_kb(pid: int, weekday: int, names: list[str]) -> InlineKeyboardMarkup:
    rows = [[_prop_btn(name, f"prop:ss:{pid}:{weekday}:{i}")] for i, name in enumerate(names)]
    rows.append([_prop_btn("Отдых", f"prop:ss:{pid}:{weekday}:-1")])
    rows.append([_prop_btn(ui.BTN_BACK, f"prop:sc:{pid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def proposal_preview_kb(pid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_prop_btn(ui.BTN_PROPOSAL_REWRITE, f"prop:rw:{pid}")],
            [_prop_btn(ui.BTN_PROPOSAL_REASK, f"prop:ai:{pid}", kind="ai")],
            [_prop_btn(ui.BTN_PROPOSAL_SEND, f"prop:ok:{pid}", kind="ok")],
            [_prop_btn(ui.BTN_PROPOSAL_BACK, f"prop:bd:{pid}")],
        ]
    )


def proposal_vote_kb(pid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _prop_btn(ui.BTN_VOTE_YES, f"prop:v:{pid}:y", kind="ok"),
                _prop_btn(ui.BTN_VOTE_NO, f"prop:v:{pid}:n", kind="bad"),
            ]
        ]
    )


def proposal_delete_kb(yes_data: str, back_data: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_prop_btn("🗑️ Да, удалить", yes_data, kind="bad")],
            [_prop_btn(ui.BTN_BACK, back_data)],
        ]
    )


def proposal_cancel_kb(pid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_prop_btn("Да, отменить", f"prop:xy:{pid}", kind="bad")],
            [_prop_btn(ui.BTN_BACK, f"prop:h:{pid}")],
        ]
    )


def proposal_exists_kb(pid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_prop_btn("Продолжить", f"prop:c:{pid}", kind="ok")],
            [_prop_btn(ui.BTN_PROPOSAL_CANCEL, f"prop:x:{pid}", kind="bad")],
        ]
    )


def admin_proposals_kb(
    items: list[tuple[int, str]],
    *,
    offset: int,
    has_next: bool,
    vote_enabled: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=(
                    "🗳 Голосования: вкл"
                    if vote_enabled
                    else "⚡️ Голосования: выкл (сразу в программу)"
                ),
                callback_data="adm:proposals:vote",
            )
        ]
    ]
    rows.extend([_prop_btn(label, f"adm:prop:{pid}")] for pid, label in items)
    nav: list[InlineKeyboardButton] = []
    if offset > 0:
        prev = max(0, offset - 8)
        nav.append(_prop_btn("Назад", f"adm:proposals:{prev}"))
    if has_next:
        nav.append(_prop_btn("Далее", f"adm:proposals:{offset + 8}"))
    if nav:
        rows.append(nav)
    rows.append([_prop_btn(ui.BTN_BACK, "adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_proposal_detail_kb(
    proposal_id: int | None = None,
    *,
    status: str | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if proposal_id is not None and status == "voting":
        rows.append(
            [
                ok("✅ Форс: принять", f"adm:prop:forceyes:{proposal_id}"),
                bad("❌ Форс: отклонить", f"adm:prop:forceno:{proposal_id}"),
            ]
        )
    rows.append([_prop_btn(ui.BTN_BACK, "adm:proposals")])
    rows.append([_prop_btn("В меню", "adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_proposal_force_confirm_kb(
    proposal_id: int, *, accept: bool
) -> InlineKeyboardMarkup:
    if accept:
        confirm = ok("Да, принять и применить", f"adm:prop:forceyesok:{proposal_id}")
    else:
        confirm = bad("Да, отклонить", f"adm:prop:forcenook:{proposal_id}")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [confirm],
            [_prop_btn(ui.BTN_BACK, f"adm:prop:{proposal_id}")],
        ]
    )


def agent_draft_kb(draft_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Применить", callback_data=f"agent:apply:{draft_id}"
                ),
                InlineKeyboardButton(
                    text="❌ Отменить", callback_data=f"agent:discard:{draft_id}"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Править в чате",
                    callback_data=f"agent:edit:{draft_id}",
                )
            ],
        ]
    )
