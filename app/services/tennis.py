"""1v1 tennis matches: create, finish with final score, history, stats."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import ui_copy as ui
from app.db.models import TennisMatch, TennisMatchStatus, User

MAX_ACTIVE = 2
HISTORY_PAGE = 10
FORM_N = 5
TREND_WINDOW = 5


class TennisError(Exception):
    """User-facing tennis rule violation."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


async def count_active(
    session: AsyncSession, *, crew_id: int | None = None
) -> int:
    q = select(TennisMatch.id).where(TennisMatch.status == TennisMatchStatus.active)
    if crew_id is not None:
        q = q.where(TennisMatch.crew_id == crew_id)
    rows = (await session.execute(q)).scalars().all()
    return len(rows)


async def list_active_matches(
    session: AsyncSession, *, crew_id: int | None = None
) -> list[TennisMatch]:
    q = (
        select(TennisMatch)
        .where(TennisMatch.status == TennisMatchStatus.active)
        .options(
            selectinload(TennisMatch.player_a),
            selectinload(TennisMatch.player_b),
            selectinload(TennisMatch.created_by),
        )
        .order_by(TennisMatch.id.asc())
    )
    if crew_id is not None:
        q = q.where(TennisMatch.crew_id == crew_id)
    result = await session.execute(q)
    return list(result.scalars().all())


async def get_match(session: AsyncSession, match_id: int) -> TennisMatch | None:
    result = await session.execute(
        select(TennisMatch)
        .where(TennisMatch.id == match_id)
        .options(
            selectinload(TennisMatch.player_a),
            selectinload(TennisMatch.player_b),
            selectinload(TennisMatch.winner),
            selectinload(TennisMatch.created_by),
            selectinload(TennisMatch.finished_by),
            selectinload(TennisMatch.cancelled_by),
        )
    )
    return result.scalar_one_or_none()


async def list_onboarded_users(
    session: AsyncSession, *, crew_id: int | None = None
) -> list[User]:
    q = (
        select(User)
        .where(User.onboarding_done.is_(True))
        .order_by(User.short_code.asc(), User.id.asc())
    )
    if crew_id is not None:
        from app.db.models import CrewMember

        q = q.join(CrewMember, CrewMember.user_id == User.id).where(
            CrewMember.crew_id == crew_id
        )
    result = await session.execute(q)
    return list(result.scalars().all())


async def _user_in_active(
    session: AsyncSession,
    user_id: int,
    *,
    crew_id: int | None = None,
) -> TennisMatch | None:
    cond = [
        TennisMatch.status == TennisMatchStatus.active,
        or_(
            TennisMatch.player_a_id == user_id,
            TennisMatch.player_b_id == user_id,
        ),
    ]
    if crew_id is not None:
        cond.append(TennisMatch.crew_id == crew_id)
    result = await session.execute(select(TennisMatch).where(*cond).limit(1))
    return result.scalar_one_or_none()


async def create_match(
    session: AsyncSession,
    *,
    player_a_id: int,
    player_b_id: int,
    created_by_id: int,
    crew_id: int | None = None,
) -> TennisMatch:
    if player_a_id == player_b_id:
        raise TennisError("Нужны два разных игрока")
    if await count_active(session, crew_id=crew_id) >= MAX_ACTIVE:
        raise TennisError(f"Уже {MAX_ACTIVE} активных матча — сначала завершите или отмените")

    for uid in (player_a_id, player_b_id):
        user = await session.get(User, uid)
        if user is None or not user.onboarding_done:
            raise TennisError("Игрок не найден или без онбординга")
        busy = await _user_in_active(session, uid, crew_id=crew_id)
        if busy is not None:
            code = user.short_code
            raise TennisError(f"{code} уже в активном матче #{busy.id}")

    match = TennisMatch(
        status=TennisMatchStatus.active,
        player_a_id=player_a_id,
        player_b_id=player_b_id,
        score_a=0,
        score_b=0,
        created_by_id=created_by_id,
        crew_id=crew_id,
    )
    session.add(match)
    await session.commit()
    return await get_match(session, match.id)  # type: ignore[return-value]


async def set_final_score_and_finish(
    session: AsyncSession,
    *,
    match_id: int,
    score_a: int,
    score_b: int,
    finished_by_id: int,
) -> TennisMatch:
    match = await get_match(session, match_id)
    if match is None:
        raise TennisError("Матч не найден")
    if match.status != TennisMatchStatus.active:
        raise TennisError("Матч уже не активен")

    _apply_scores(match, score_a, score_b)
    match.status = TennisMatchStatus.finished
    match.finished_at = _utc_now()
    match.finished_by_id = finished_by_id
    await session.commit()
    return await get_match(session, match_id)  # type: ignore[return-value]


async def cancel_as_player(
    session: AsyncSession,
    *,
    match_id: int,
    user_id: int,
) -> TennisMatch:
    match = await get_match(session, match_id)
    if match is None:
        raise TennisError("Матч не найден")
    if match.status != TennisMatchStatus.active:
        raise TennisError("Матч уже не активен")
    if user_id not in (match.player_a_id, match.player_b_id):
        raise TennisError("Снять себя может только участник матча")

    match.status = TennisMatchStatus.cancelled
    match.cancelled_at = _utc_now()
    match.cancelled_by_id = user_id
    await session.commit()
    return await get_match(session, match_id)  # type: ignore[return-value]


def _apply_scores(match: TennisMatch, score_a: int, score_b: int) -> None:
    if score_a < 0 or score_b < 0:
        raise TennisError("Счёт не может быть отрицательным")
    if score_a == score_b:
        raise TennisError("Ничья не допускается — счёт должен быть разным")
    match.score_a = int(score_a)
    match.score_b = int(score_b)
    match.winner_id = (
        match.player_a_id if score_a > score_b else match.player_b_id
    )


async def admin_set_score(
    session: AsyncSession,
    *,
    match_id: int,
    score_a: int,
    score_b: int,
    admin_user_id: int,
) -> TennisMatch:
    """Admin: set/edit final score on active or finished match. Winner = higher score."""
    match = await get_match(session, match_id)
    if match is None:
        raise TennisError("Матч не найден")
    if match.status == TennisMatchStatus.cancelled:
        raise TennisError("Отменённый матч нельзя править — удали или создай новый")
    if match.status not in (TennisMatchStatus.active, TennisMatchStatus.finished):
        raise TennisError("Матч недоступен для правки счёта")

    _apply_scores(match, score_a, score_b)
    if match.status == TennisMatchStatus.active:
        match.status = TennisMatchStatus.finished
        match.finished_at = _utc_now()
        match.finished_by_id = admin_user_id
    else:
        # Keep original finished_at; note who last edited via finished_by
        match.finished_by_id = admin_user_id
    await session.commit()
    return await get_match(session, match_id)  # type: ignore[return-value]


async def admin_cancel_match(
    session: AsyncSession,
    *,
    match_id: int,
    admin_user_id: int,
) -> TennisMatch:
    match = await get_match(session, match_id)
    if match is None:
        raise TennisError("Матч не найден")
    if match.status != TennisMatchStatus.active:
        raise TennisError("Отменить можно только активный матч")
    match.status = TennisMatchStatus.cancelled
    match.cancelled_at = _utc_now()
    match.cancelled_by_id = admin_user_id
    await session.commit()
    return await get_match(session, match_id)  # type: ignore[return-value]


async def admin_delete_match(session: AsyncSession, *, match_id: int) -> None:
    match = await get_match(session, match_id)
    if match is None:
        raise TennisError("Матч не найден")
    await session.delete(match)
    await session.commit()


async def list_history(
    session: AsyncSession,
    *,
    limit: int = HISTORY_PAGE,
    offset: int = 0,
    include_cancelled: bool = False,
    crew_id: int | None = None,
) -> tuple[list[TennisMatch], int]:
    statuses = [TennisMatchStatus.finished]
    if include_cancelled:
        statuses.append(TennisMatchStatus.cancelled)

    count_q = select(TennisMatch.id).where(TennisMatch.status.in_(statuses))
    list_q = (
        select(TennisMatch)
        .where(TennisMatch.status.in_(statuses))
        .options(
            selectinload(TennisMatch.player_a),
            selectinload(TennisMatch.player_b),
            selectinload(TennisMatch.winner),
            selectinload(TennisMatch.finished_by),
            selectinload(TennisMatch.cancelled_by),
        )
        .order_by(TennisMatch.id.desc())
        .offset(offset)
        .limit(limit)
    )
    if crew_id is not None:
        count_q = count_q.where(TennisMatch.crew_id == crew_id)
        list_q = list_q.where(TennisMatch.crew_id == crew_id)
    total = len((await session.execute(count_q)).scalars().all())
    result = await session.execute(list_q)
    return list(result.scalars().all()), total


@dataclass
class PlayerStats:
    user_id: int
    code: str
    name: str
    matches: int = 0
    wins: int = 0
    losses: int = 0
    points_for: int = 0
    points_against: int = 0
    form: list[str] | None = None  # W/L newest last
    win_rate: float = 0.0
    recent_wr: float | None = None
    older_wr: float | None = None
    trend: str = "—"  # up | down | flat | —


async def stats_snapshot(
    session: AsyncSession, *, crew_id: int | None = None
) -> dict[str, Any]:
    """Aggregate finished matches for UI + future AI."""
    q = (
        select(TennisMatch)
        .where(TennisMatch.status == TennisMatchStatus.finished)
        .options(
            selectinload(TennisMatch.player_a),
            selectinload(TennisMatch.player_b),
            selectinload(TennisMatch.winner),
        )
        .order_by(TennisMatch.finished_at.asc(), TennisMatch.id.asc())
    )
    if crew_id is not None:
        q = q.where(TennisMatch.crew_id == crew_id)
    result = await session.execute(q)
    matches = list(result.scalars().all())
    by_id: dict[int, PlayerStats] = {}
    results_chrono: dict[int, list[str]] = {}

    def _ensure(u: User) -> PlayerStats:
        if u.id not in by_id:
            by_id[u.id] = PlayerStats(
                user_id=u.id, code=u.short_code, name=u.display_name
            )
            results_chrono[u.id] = []
        return by_id[u.id]

    for m in matches:
        a = _ensure(m.player_a)
        b = _ensure(m.player_b)
        a.matches += 1
        b.matches += 1
        a.points_for += int(m.score_a or 0)
        a.points_against += int(m.score_b or 0)
        b.points_for += int(m.score_b or 0)
        b.points_against += int(m.score_a or 0)
        if m.winner_id == m.player_a_id:
            a.wins += 1
            b.losses += 1
            results_chrono[a.user_id].append("W")
            results_chrono[b.user_id].append("L")
        elif m.winner_id == m.player_b_id:
            b.wins += 1
            a.losses += 1
            results_chrono[b.user_id].append("W")
            results_chrono[a.user_id].append("L")

    players: list[dict[str, Any]] = []
    for uid, st in by_id.items():
        chrono = results_chrono.get(uid) or []
        st.form = chrono[-FORM_N:]
        st.win_rate = round(100.0 * st.wins / st.matches, 1) if st.matches else 0.0
        recent = chrono[-TREND_WINDOW:]
        older = chrono[-2 * TREND_WINDOW : -TREND_WINDOW]
        if recent:
            st.recent_wr = round(100.0 * recent.count("W") / len(recent), 1)
        if older:
            st.older_wr = round(100.0 * older.count("W") / len(older), 1)
        if st.recent_wr is not None and st.older_wr is not None:
            if st.recent_wr > st.older_wr + 5:
                st.trend = "up"
            elif st.recent_wr < st.older_wr - 5:
                st.trend = "down"
            else:
                st.trend = "flat"
        elif st.recent_wr is not None:
            st.trend = "—"
        players.append(
            {
                "user_id": st.user_id,
                "code": st.code,
                "name": st.name,
                "matches": st.matches,
                "wins": st.wins,
                "losses": st.losses,
                "points_for": st.points_for,
                "points_against": st.points_against,
                "win_rate": st.win_rate,
                "form": "".join(st.form or []),
                "recent_wr": st.recent_wr,
                "older_wr": st.older_wr,
                "trend": st.trend,
            }
        )

    players.sort(key=lambda p: (-p["wins"], -p["win_rate"], p["code"]))
    return {
        "kind": "tennis_stats",
        "total_finished": len(matches),
        "players": players,
    }


def _code(u: User | None) -> str:
    return u.short_code if u else "?"


def format_match_line(match: TennisMatch) -> str:
    a = _code(match.player_a)
    b = _code(match.player_b)
    if match.status == TennisMatchStatus.active:
        return f"#{match.id} · {a} vs {b} · {match.score_a}:{match.score_b}"
    if match.status == TennisMatchStatus.cancelled:
        return f"#{match.id} · {a} vs {b} · отменён"
    w = _code(match.winner)
    return f"#{match.id} · {a} {match.score_a}:{match.score_b} {b} · поб. {w}"


def format_match_card(match: TennisMatch, *, viewer_id: int | None = None) -> str:
    a = match.player_a
    b = match.player_b
    lines = [
        ui.b(f"🎾 Матч #{match.id}"),
        "",
        f"{ui.esc(a.short_code)} ({ui.esc(a.display_name)})  vs  "
        f"{ui.esc(b.short_code)} ({ui.esc(b.display_name)})",
        f"Счёт: <b>{match.score_a}:{match.score_b}</b>",
    ]
    if match.status == TennisMatchStatus.active:
        lines.append("Статус: <b>идёт</b> (финальный счёт ещё не внесён)")
    elif match.status == TennisMatchStatus.finished:
        w = match.winner
        lines.append(
            f"Статус: <b>завершён</b> · победитель "
            f"<b>{ui.esc(w.short_code if w else '?')}</b>"
        )
        if match.finished_at:
            lines.append(f"Когда: {ui.format_user_datetime(match.finished_at)}")
        if match.finished_by:
            lines.append(f"Внёс счёт: {ui.esc(match.finished_by.short_code)}")
    else:
        lines.append("Статус: <b>отменён</b>")
        if match.cancelled_by:
            lines.append(f"Кто снял: {ui.esc(match.cancelled_by.short_code)}")
        if match.cancelled_at:
            lines.append(f"Когда: {ui.format_user_datetime(match.cancelled_at)}")
    if match.created_at:
        lines.append(f"Создан: {ui.format_user_datetime(match.created_at)}")
    if viewer_id is not None and viewer_id in (match.player_a_id, match.player_b_id):
        if match.status == TennisMatchStatus.active:
            lines.append("")
            lines.append("<i>Ты участник — можешь снять себя с матча.</i>")
    return "\n".join(lines)


def format_home(active: list[TennisMatch]) -> str:
    lines = [ui.b(ui.BTN_TENNIS), ""]
    if not active:
        lines.append("Активных матчей нет.")
        lines.append("Выбери двух игроков и создай игру — счёт стартует 0:0.")
    else:
        lines.append(ui.b(f"Активные ({len(active)}/{MAX_ACTIVE})"))
        for m in active:
            lines.append(f"· {ui.esc(format_match_line(m))}")
        lines.append("")
        lines.append("Тап по матчу — внести финальный счёт или открыть карточку.")
    return "\n".join(lines)


def format_history(
    matches: list[TennisMatch],
    *,
    page: int,
    total: int,
) -> str:
    lines = [ui.b("📜 История тенниса"), ""]
    if not matches:
        lines.append("<i>Пока пусто — завершённых матчей нет.</i>")
        return "\n".join(lines)
    start = page * HISTORY_PAGE + 1
    end = page * HISTORY_PAGE + len(matches)
    lines.append(f"Показано {start}–{end} из {total}")
    lines.append("")
    for m in matches:
        when = ui.format_user_datetime(m.finished_at or m.cancelled_at or m.created_at)
        lines.append(f"<code>{ui.esc(when)}</code> · {ui.esc(format_match_line(m))}")
    return "\n".join(lines)


def format_stats(snap: dict[str, Any]) -> str:
    lines = [
        ui.b("📊 Статистика тенниса"),
        f"Завершённых матчей: <b>{snap.get('total_finished', 0)}</b>",
        "",
    ]
    players = snap.get("players") or []
    if not players:
        lines.append("<i>Пока нечего считать.</i>")
        return "\n".join(lines)

    lines.append(ui.b("Таблица"))
    for i, p in enumerate(players, 1):
        trend = p.get("trend") or "—"
        trend_s = {"up": "↑", "down": "↓", "flat": "→"}.get(trend, "—")
        form = p.get("form") or "—"
        lines.append(
            f"{i}. <b>{ui.esc(p.get('code'))}</b> · "
            f"{p.get('wins', 0)}-{p.get('losses', 0)} · "
            f"очки {p.get('points_for', 0)}:{p.get('points_against', 0)} · "
            f"{p.get('win_rate', 0)}% · форма {ui.esc(form)} {trend_s}"
        )
    lines.append("")
    lines.append(
        "<i>Форма — последние матчи (W/L). Стрелка — тренд win% "
        f"за {TREND_WINDOW} vs предыдущие {TREND_WINDOW}.</i>"
    )
    return "\n".join(lines)


def is_participant(match: TennisMatch, user_id: int) -> bool:
    return user_id in (match.player_a_id, match.player_b_id)
