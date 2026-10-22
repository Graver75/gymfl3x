from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import SessionSet, SessionStatus, WorkoutSession, WorkoutTemplate
from app.services.progression import DIFFICULTY_LABELS, format_session_exercise
from app.services.users import public_name
from app import ui_copy as ui

# Places 1–3 by score
_PODIUM = ("🥇", "🥈", "🥉")


def _session_volume(ws: WorkoutSession) -> float:
    return float(sum(float(s.volume or 0) for s in ws.sets))


def _exercise_score(rows: list[SessionSet]) -> tuple[float, float, int]:
    """Rank key for one exercise: volume, then max weight, then total reps.

    Bodyweight (kg=0 → vol=0) still separates by reps.
    """
    vol = float(sum(float(s.volume or 0) for s in rows))
    max_w = max((float(s.weight or 0) for s in rows), default=0.0)
    total_reps = sum(int(s.reps or 0) for s in rows)
    return (vol, max_w, total_reps)


def _rank_sessions(sessions: list[WorkoutSession]) -> list[tuple[str, WorkoutSession, float]]:
    """Return (medal_or_empty, session, volume) sorted by volume desc, then name."""
    scored = [(ws, _session_volume(ws)) for ws in sessions]
    scored.sort(key=lambda x: (-x[1], public_name(x[0].user).lower()))
    out: list[tuple[str, WorkoutSession, float]] = []
    for i, (ws, vol) in enumerate(scored):
        medal = _PODIUM[i] if i < len(_PODIUM) else ""
        out.append((medal, ws, vol))
    return out


def _rank_exercise_lines(
    by_uid: dict[int, tuple[str, tuple[float, float, int]]],
) -> list[str]:
    """by_uid: user_id -> (line_without_medal, score). Return lines with per-exercise medals."""
    ranked = sorted(
        by_uid.items(),
        key=lambda kv: (-kv[1][1][0], -kv[1][1][1], -kv[1][1][2], kv[1][0].lower()),
    )
    lines: list[str] = []
    for i, (_uid, (body, _score)) in enumerate(ranked):
        medal = _PODIUM[i] if i < len(_PODIUM) else ""
        if medal:
            lines.append(f"{medal} {body}")
        else:
            lines.append(f"• {body}")
    return lines


async def build_group_recap(
    session: AsyncSession,
    template: WorkoutTemplate,
    day: date,
    *,
    crew_id: int | None = None,
) -> str:
    """Build chat recap: overall podium by session volume; per-exercise medals by that lift."""
    from app.services.crew import crew_member_user_ids

    result = await session.execute(
        select(WorkoutSession)
        .where(
            WorkoutSession.session_date == day,
            WorkoutSession.template_id == template.id,
            WorkoutSession.status == SessionStatus.finished,
        )
        .options(
            selectinload(WorkoutSession.user),
            selectinload(WorkoutSession.sets),
        )
    )
    sessions = list(result.scalars().all())
    if crew_id is not None:
        allowed = await crew_member_user_ids(session, crew_id)
        sessions = [ws for ws in sessions if ws.user_id in allowed]
    if not sessions:
        return f"{ui.ICO_RECAP} #{template.hashtag}\nПока никто не залогировал тренировку."

    ranked = _rank_sessions(sessions)

    # exercise_name -> user_id -> (display body without medal, score)
    by_exercise: dict[str, dict[int, tuple[str, tuple[float, float, int]]]] = defaultdict(
        dict
    )
    order: list[str] = []

    # Preserve template exercise order when possible, else first-seen
    for ex in template.exercises or []:
        if ex.name not in order:
            order.append(ex.name)

    for _medal, ws, _vol in ranked:
        label = public_name(ws.user)
        grouped: dict[str, list[SessionSet]] = defaultdict(list)
        for sset in ws.sets:
            grouped[sset.exercise_name].append(sset)
        for name, rows in grouped.items():
            if name not in order:
                order.append(name)
            diff = DIFFICULTY_LABELS[rows[-1].difficulty]
            body = f"{label} {format_session_exercise(rows)} {diff}"
            by_exercise[name][int(ws.user_id)] = (body, _exercise_score(rows))

    lines = [f"{ui.ICO_RECAP} #{template.hashtag}", "Подиум по объёму:"]
    for medal, ws, vol in ranked:
        label = public_name(ws.user)
        if medal:
            lines.append(f"{medal} {label} — {vol:g}")
        else:
            lines.append(f"• {label} — {vol:g}")
    lines.append("")

    for name in order:
        athletes = by_exercise.get(name) or {}
        if not athletes:
            continue
        lines.append(name)
        lines.extend(_rank_exercise_lines(athletes))
        lines.append("")
    return "\n".join(lines).rstrip()


async def build_personal_retrospective(
    session: AsyncSession,
    current: WorkoutSession,
) -> str:
    """Compare current finished session with previous same-template session."""
    result = await session.execute(
        select(WorkoutSession)
        .where(WorkoutSession.id == current.id)
        .options(
            selectinload(WorkoutSession.sets),
            selectinload(WorkoutSession.user),
            selectinload(WorkoutSession.template),
        )
    )
    current = result.scalar_one()
    template = current.template
    title = template.name if template else "Тренировка"

    prev_result = await session.execute(
        select(WorkoutSession)
        .where(
            WorkoutSession.user_id == current.user_id,
            WorkoutSession.template_id == current.template_id,
            WorkoutSession.status == SessionStatus.finished,
            WorkoutSession.id != current.id,
        )
        .options(selectinload(WorkoutSession.sets))
        .order_by(WorkoutSession.session_date.desc(), WorkoutSession.id.desc())
        .limit(1)
    )
    previous = prev_result.scalar_one_or_none()

    grouped_cur: dict[str, list] = defaultdict(list)
    for s in current.sets:
        grouped_cur[s.exercise_name].append(s)

    cur_volume = sum(s.volume for s in current.sets)
    lines = [
        f"{ui.ICO_MAP} Ретроспектива: {title}",
        f"Упражнений: {len(grouped_cur)}",
        f"Объём: {cur_volume:g} кг·повт",
    ]

    # Streak + PR
    try:
        from app.services.streaks import attendance_streak, streak_line
        from app.services.pr_alerts import detect_session_prs, format_pr_block

        crew_id = getattr(current.user, "active_crew_id", None) if current.user else None
        streak = await attendance_streak(
            session, user_id=current.user_id, crew_id=crew_id
        )
        s_line = streak_line(streak)
        if s_line:
            lines.append(s_line)
        pr_lines = await detect_session_prs(
            session, user_id=current.user_id, current=current
        )
        pr_block = format_pr_block(pr_lines)
        if pr_block:
            lines.append("")
            lines.append(pr_block)
    except Exception:
        pass

    if previous:
        grouped_prev: dict[str, list] = defaultdict(list)
        for s in previous.sets:
            grouped_prev[s.exercise_name].append(s)
        prev_volume = sum(s.volume for s in previous.sets)
        delta = cur_volume - prev_volume
        if prev_volume:
            pct = (delta / prev_volume) * 100
            sign = "+" if delta >= 0 else ""
            lines.append(f"Vs прошлый раз: {sign}{delta:g} ({sign}{pct:.0f}%)")
        else:
            lines.append("Есть с чем сравнивать в следующий раз.")

        progressed: list[str] = []
        stuck: list[str] = []
        for name, rows in grouped_cur.items():
            old_rows = grouped_prev.get(name)
            cur_w = max(s.weight for s in rows)
            if old_rows:
                old_w = max(s.weight for s in old_rows)
                if cur_w > old_w or sum(s.volume for s in rows) > sum(
                    s.volume for s in old_rows
                ):
                    progressed.append(
                        f"• {name}: {format_session_exercise(old_rows)} -> {format_session_exercise(rows)}"
                    )
            if rows[-1].difficulty.value in ("hard", "failure"):
                stuck.append(f"• {name} — тяжело/отказ")
        if progressed:
            lines.append("")
            lines.append("Прогресс:")
            lines.extend(progressed)
        if stuck:
            lines.append("")
            lines.append("На заметку:")
            lines.extend(stuck)
    else:
        lines.append("Первая тренировка этого дня — база зафиксирована.")

    lines.append("")
    lines.append("На следующий раз бот подставит предложенные веса.")
    return "\n".join(lines)


def _sets_brief(rows: list[SessionSet]) -> dict[str, Any]:
    """Sets as «кг×повт» (drops as ↘), best set by weight then reps, working set count."""
    ordered = sorted(
        rows, key=lambda s: (s.set_number or 0, s.drop_index or 0, s.id or 0)
    )
    parts: list[str] = []
    for s in ordered:
        piece = f"{float(s.weight or 0):g}×{int(s.reps or 0)}"
        parts.append(f"↘{piece}" if (s.drop_index or 0) > 0 else piece)
    top = max(ordered, key=lambda s: (float(s.weight or 0), int(s.reps or 0)), default=None)
    return {
        "sets": " · ".join(parts),
        "top": f"{float(top.weight or 0):g}×{int(top.reps or 0)}" if top else None,
        "sets_n": len({s.set_number for s in ordered if (s.drop_index or 0) == 0}),
    }


def _working_sets(rows: list[SessionSet]) -> list[tuple[float, int, bool]]:
    """Per set_number: (main kg, main reps, had_drop), ordered by set number."""
    by_set: dict[int, list[SessionSet]] = defaultdict(list)
    for s in rows:
        by_set[int(s.set_number or 0)].append(s)
    out: list[tuple[float, int, bool]] = []
    for _n, parts in sorted(by_set.items()):
        parts.sort(key=lambda s: (s.drop_index or 0, s.id or 0))
        main = parts[0]
        had_drop = any((p.drop_index or 0) > 0 for p in parts)
        out.append((float(main.weight or 0), int(main.reps or 0), had_drop))
    return out


def locked_new_weight(
    cur_rows: list[SessionSet], prev_rows: list[SessionSet]
) -> tuple[float, float] | None:
    """(prev_max_kg, new_kg) if every set today was done at one heavier weight.

    No drops, at least as many working sets as last time, and each set has at
    least the reps of the matching set last time (10×12·10×12 → 15×12·15×12).
    """
    cur = _working_sets(cur_rows)
    prev = _working_sets(prev_rows)
    if not cur or not prev or any(drop for _kg, _r, drop in cur):
        return None
    weights = {kg for kg, _r, _d in cur}
    if len(weights) != 1:
        return None
    new_kg = weights.pop()
    prev_max = max(kg for kg, _r, _d in prev)
    if new_kg <= 0 or new_kg <= prev_max or len(cur) < len(prev):
        return None
    if any(cur[i][1] < prev[i][1] for i in range(len(prev))):
        return None
    return prev_max, new_kg


async def progress_vs_prev_same_template(
    session: AsyncSession,
    *,
    user_id: int,
    template_id: int,
    current: WorkoutSession,
) -> dict[str, Any] | None:
    """Compact vs-previous snapshot for session_group AI (derivative / progress)."""
    prev = (
        await session.execute(
            select(WorkoutSession)
            .where(
                WorkoutSession.user_id == user_id,
                WorkoutSession.template_id == template_id,
                WorkoutSession.status == SessionStatus.finished,
                WorkoutSession.id != current.id,
            )
            .options(selectinload(WorkoutSession.sets))
            .order_by(WorkoutSession.session_date.desc(), WorkoutSession.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if prev is None:
        first: dict[str, list[SessionSet]] = defaultdict(list)
        for s in current.sets:
            first[s.exercise_name].append(s)
        return {
            "prev": None,
            "session_vol_delta": None,
            "session_vol_pct": None,
            "lifts": [
                {"name": n, "cur_sets": _sets_brief(r)["sets"], "new": True}
                for n, r in list(first.items())[:12]
            ],
        }

    cur_vol = _session_volume(current)
    prev_vol = _session_volume(prev)
    delta = cur_vol - prev_vol
    pct = round((delta / prev_vol) * 100, 1) if prev_vol else None

    cur_by: dict[str, list[SessionSet]] = defaultdict(list)
    prev_by: dict[str, list[SessionSet]] = defaultdict(list)
    for s in current.sets:
        cur_by[s.exercise_name].append(s)
    for s in prev.sets:
        prev_by[s.exercise_name].append(s)

    lifts: list[dict[str, Any]] = []
    for name, rows in cur_by.items():
        old = prev_by.get(name)
        cur_s = _exercise_score(rows)
        cur_b = _sets_brief(rows)
        if not old:
            lifts.append(
                {
                    "name": name,
                    "cur_sets": cur_b["sets"],
                    "cur_top": cur_b["top"],
                    "cur_sets_n": cur_b["sets_n"],
                    "cur_vol": round(cur_s[0], 1),
                    "prev_vol": None,
                    "delta_pct": None,
                    "new": True,
                }
            )
            continue
        old_s = _exercise_score(old)
        old_b = _sets_brief(old)
        d = cur_s[0] - old_s[0]
        dp = round((d / old_s[0]) * 100, 1) if old_s[0] else None
        locked = locked_new_weight(rows, old)
        lifts.append(
            {
                "name": name,
                "new_working_weight": (
                    {"from_kg": locked[0], "to_kg": locked[1]} if locked else None
                ),
                "cur_sets": cur_b["sets"],
                "prev_sets": old_b["sets"],
                "cur_top": cur_b["top"],
                "prev_top": old_b["top"],
                "cur_sets_n": cur_b["sets_n"],
                "prev_sets_n": old_b["sets_n"],
                "cur_vol": round(cur_s[0], 1),
                "prev_vol": round(old_s[0], 1),
                "delta_vol": round(d, 1),
                "delta_pct": dp,
                "cur_max_kg": cur_s[1],
                "prev_max_kg": old_s[1],
            }
        )
    lifts.sort(
        key=lambda x: (
            -(x.get("delta_pct") if x.get("delta_pct") is not None else -9999),
            x.get("name") or "",
        )
    )
    return {
        "prev_date": prev.session_date.isoformat() if prev.session_date else None,
        "session_vol_cur": round(cur_vol, 1),
        "session_vol_prev": round(prev_vol, 1),
        "session_vol_delta": round(delta, 1),
        "session_vol_pct": pct,
        "lifts": lifts[:12],
    }
