"""Pretty program-diff formatting for agent cards and group votes."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from app import ui_copy as ui


def _esc(text: Any, *, html: bool) -> str:
    s = "" if text is None else str(text)
    return ui.esc(s) if html else s


def _b(text: str, *, html: bool) -> str:
    return f"<b>{text}</b>" if html else f"**{text}**"


def _i(text: str, *, html: bool) -> str:
    return f"<i>{text}</i>" if html else f"_{text}_"


def _group_by_template(items: list[dict[str, Any]], name_key: str = "name") -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items or []:
        tpl = str(item.get("template") or "Без дня").strip() or "Без дня"
        out[tpl].append(item)
    return out


def format_program_diff(
    diff: dict[str, Any],
    *,
    html: bool = True,
    hide_reorders_with_content: bool = True,
    max_per_section: int = 14,
) -> str:
    """Group changes by day. Skip incidental reorders when real edits exist."""
    removed = list(diff.get("exercises_removed") or [])
    added = list(diff.get("exercises_added") or [])
    renamed = list(diff.get("exercises_renamed") or [])
    targets = list(diff.get("exercises_targets") or [])
    tpl_added = list(diff.get("templates_added") or [])
    tpl_removed = list(diff.get("templates_removed") or [])
    tpl_renamed = list(diff.get("templates_renamed") or [])
    schedule = list(diff.get("schedule") or [])
    reordered = list(diff.get("exercises_reordered") or [])

    substantive = bool(
        removed or added or renamed or targets or tpl_added or tpl_removed or tpl_renamed or schedule
    )
    show_reorder = bool(reordered) and not (hide_reorders_with_content and substantive)

    # Collect day names in stable order of first appearance
    day_order: list[str] = []

    def note_day(name: str) -> None:
        if name not in day_order:
            day_order.append(name)

    by_rm = _group_by_template(removed)
    by_add = _group_by_template(added)
    by_ren = _group_by_template(renamed)
    by_tgt = _group_by_template(targets)
    by_ord = _group_by_template(reordered) if show_reorder else {}

    for d in list(by_rm) + list(by_add) + list(by_ren) + list(by_tgt) + list(by_ord):
        note_day(d)

    blocks: list[str] = []

    if tpl_added or tpl_removed or tpl_renamed:
        blocks.append(_b("Дни программы", html=html))
        for x in tpl_added[:max_per_section]:
            blocks.append(f"  ➕ {_esc(x.get('name'), html=html)}")
        for x in tpl_removed[:max_per_section]:
            blocks.append(f"  ➖ {_esc(x.get('name'), html=html)}")
        for x in tpl_renamed[:max_per_section]:
            blocks.append(
                f"  ✏ «{_esc(x.get('before'), html=html)}» → "
                f"«{_esc(x.get('after'), html=html)}»"
            )
        blocks.append("")

    for day in day_order:
        blocks.append(_b(f"📅 {_esc(day, html=html)}", html=html))
        rm = by_rm.get(day) or []
        ad = by_add.get(day) or []
        rn = by_ren.get(day) or []
        tg = by_tgt.get(day) or []
        od = by_ord.get(day) or []

        if rm:
            blocks.append(_i("убрать", html=html))
            for x in rm[:max_per_section]:
                blocks.append(f"  ➖ {_esc(x.get('name'), html=html)}")
        if ad:
            blocks.append(_i("добавить", html=html))
            for x in ad[:max_per_section]:
                sets = (x.get("sets") or "").strip()
                line = f"  ➕ {_esc(x.get('name'), html=html)}"
                if sets:
                    line += f" — {_esc(sets, html=html)}"
                blocks.append(line)
        if rn:
            blocks.append(_i("переименовать", html=html))
            for x in rn[:max_per_section]:
                blocks.append(
                    f"  ✏ «{_esc(x.get('before'), html=html)}» → "
                    f"«{_esc(x.get('after'), html=html)}»"
                )
        if tg:
            blocks.append(_i("цели", html=html))
            for x in tg[:max_per_section]:
                blocks.append(
                    f"  · {_esc(x.get('name'), html=html)}: "
                    f"{_esc(x.get('before'), html=html)} → "
                    f"{_esc(x.get('after'), html=html)}"
                )
        if od:
            blocks.append(_i("порядок", html=html))
            for x in od[:max_per_section]:
                blocks.append(
                    f"  · {_esc(x.get('name'), html=html)}: "
                    f"{int(x.get('before') or 0)} → {int(x.get('after') or 0)}"
                )
        blocks.append("")

    if schedule:
        blocks.append(_b("📌 Расписание", html=html))
        for x in schedule[:max_per_section]:
            day = str(x.get("day") or "").capitalize()
            before = x.get("before") or "отдых"
            after = x.get("after") or "отдых"
            blocks.append(
                f"  · {_esc(day, html=html)}: "
                f"«{_esc(before, html=html)}» → «{_esc(after, html=html)}»"
            )
        blocks.append("")

    text = "\n".join(blocks).strip()
    if text:
        return text

    # Fallback to raw lines
    raw_lines = [str(x) for x in (diff.get("lines") or [])]
    main = [ln for ln in raw_lines if "порядок" not in ln.lower()]
    use = main if main else raw_lines
    if not use:
        return ""
    return "\n".join(f"· {_esc(ln, html=html)}" for ln in use[:20])


def format_vote_blurb(crew_name: str, diff: dict[str, Any], *, html: bool = True) -> str:
    """Group-chat proposal body (without vote roster)."""
    body = format_program_diff(diff, html=html)
    head = _b(f"🗳 Программа «{_esc(crew_name, html=html)}»", html=html)
    if not body:
        body = "Отличий от текущей программы нет."
    foot = (
        "Если все нажмут «Да» — применим.\n"
        "Один «Нет» — оставляем как было."
    )
    return f"{head}\n\n{body}\n\n{_i(foot, html=html)}"


def format_agent_card_body(diff: dict[str, Any], *, html: bool = True) -> str:
    return format_program_diff(diff, html=html)
