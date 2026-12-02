"""Inline keyboards for named program drafts and choice votes."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app import ui_copy as ui


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text[:60], callback_data=data[:64])


def drafts_list_kb(
    drafts: list[tuple[int, str]],
    *,
    crew_id: int,
    is_group: bool,
    vote_id: int | None,
    history: bool,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for draft_id, name in drafts:
        cb = f"pd:hv:{draft_id}" if history else f"pd:v:{draft_id}"
        rows.append([_btn(name or "Вариант", cb)])
    if not history:
        rows.append(
            [
                _btn("➕ Из текущей", f"pd:nl:{crew_id}"),
                _btn("Пустой", f"pd:ne:{crew_id}"),
            ]
        )
        if is_group:
            rows.append([_btn("🗳 Выбор между вариантами", f"pd:k:{crew_id}")])
        if vote_id is not None:
            rows.append([_btn("Снять выбор", f"pd:vc:{vote_id}")])
        rows.append([_btn("История", f"pd:h:{crew_id}")])
    else:
        rows.append([_btn(ui.BTN_BACK, f"pd:l:{crew_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def draft_view_kb(
    draft_id: int,
    *,
    crew_id: int,
    can_edit: bool,
    can_apply_solo: bool,
    can_propose: bool,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if can_edit:
        rows.append(
            [
                _btn("Переименовать", f"pd:r:{draft_id}"),
                _btn("Править", f"pd:e:{draft_id}"),
            ]
        )
        rows.append(
            [
                _btn("Копия", f"pd:c:{draft_id}"),
                _btn("Удалить", f"pd:d:{draft_id}"),
            ]
        )
    else:
        rows.append([_btn("Копия", f"pd:c:{draft_id}")])
    if can_apply_solo:
        rows.append([_btn("Применить к своей", f"pd:a:{draft_id}")])
    if can_propose:
        rows.append([_btn("В тусовку", f"pd:g:{draft_id}")])
    rows.append([_btn(ui.BTN_BACK, f"pd:l:{crew_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def draft_edit_kb(draft_id: int, template_names: list[str]) -> InlineKeyboardMarkup:
    rows = [[_btn(f"{i + 1}. {name}", f"pd:t:{draft_id}:{i}")] for i, name in enumerate(template_names)]
    rows.append([_btn("➕ День", f"pd:ta:{draft_id}")])
    rows.append([_btn("График", f"pd:s:{draft_id}")])
    rows.append([_btn(ui.BTN_BACK, f"pd:v:{draft_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def draft_day_kb(draft_id: int, ti: int, exercise_count: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            _btn("Переименовать", f"pd:tr:{draft_id}:{ti}"),
            _btn("Удалить день", f"pd:td:{draft_id}:{ti}"),
        ],
        [_btn("➕ Упражнение", f"pd:xa:{draft_id}:{ti}")],
    ]
    for ei in range(exercise_count):
        rows.append(
            [
                _btn(f"Цели {ei + 1}", f"pd:xt:{draft_id}:{ti}:{ei}"),
                _btn(f"Убрать {ei + 1}", f"pd:xd:{draft_id}:{ti}:{ei}"),
            ]
        )
    rows.append([_btn(ui.BTN_BACK, f"pd:e:{draft_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def draft_schedule_kb(draft_id: int, labels: list[str]) -> InlineKeyboardMarkup:
    rows = [[_btn(f"{labels[wd]}", f"pd:sd:{draft_id}:{wd}")] for wd in range(7)]
    rows.append([_btn(ui.BTN_BACK, f"pd:e:{draft_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def draft_schedule_day_kb(draft_id: int, weekday: int, template_names: list[str]) -> InlineKeyboardMarkup:
    rows = [[_btn("Отдых", f"pd:ss:{draft_id}:{weekday}:-1")]]
    rows.extend(
        [_btn(name, f"pd:ss:{draft_id}:{weekday}:{ti}")]
        for ti, name in enumerate(template_names)
    )
    rows.append([_btn(ui.BTN_BACK, f"pd:s:{draft_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def confirm_kb(yes_data: str, back_data: str, *, yes: str = "Да") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[_btn(yes, yes_data), _btn(ui.BTN_CANCEL, back_data)]]
    )


def crew_pick_kb(
    pairs: list[tuple[int, str]],
    *,
    prefix: str,
    back: str,
) -> InlineKeyboardMarkup:
    rows = [[_btn(name, f"{prefix}:{cid}")] for cid, name in pairs]
    rows.append([_btn(ui.BTN_BACK, back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def text_cancel_kb(back: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[_btn(ui.BTN_CANCEL, back)]])


def vote_picker_kb(
    drafts: list[tuple[int, str]],
    selected: set[int],
    *,
    keep: bool,
    crew_id: int,
) -> InlineKeyboardMarkup:
    rows = []
    for draft_id, name in drafts:
        mark = "✅ " if draft_id in selected else "▫️ "
        rows.append([_btn(f"{mark}{name}", f"pd:kt:{draft_id}")])
    rows.append([_btn(("✅ " if keep else "▫️ ") + "Оставить текущую", "pd:kk")])
    rows.append([_btn("Запустить выбор", "pd:go")])
    rows.append([_btn(ui.BTN_BACK, f"pd:l:{crew_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def posted_draft_kb(draft_id: int, *, can_undo: bool) -> InlineKeyboardMarkup:
    """Buttons under a draft card posted in a chat."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            _btn("Принять", f"pde:ok:{draft_id}"),
            _btn("Править", f"pde:ed:{draft_id}"),
        ]
    ]
    if can_undo:
        rows.append([_btn("Вернуть прошлую версию", f"pde:un:{draft_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def choice_vote_kb(vote_id: int, labels: list[str]) -> InlineKeyboardMarkup:
    rows = [[_btn(label, f"pc:{vote_id}:{index}")] for index, label in enumerate(labels)]
    return InlineKeyboardMarkup(inline_keyboard=rows)
