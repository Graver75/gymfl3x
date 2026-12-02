"""Build .xlsx workbooks and send them as Telegram documents."""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from app.services.clock import today_in_bot_tz
from typing import Any, Iterable

from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, PieChart, Reference
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.marker import Marker
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.drawing.line import LineProperties
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.data.muscle_groups import (
    MUSCLE_BY_KEY,
    MUSCLE_ZONES,
    SEED_MUSCLES_BY_NAME,
    parse_muscle_groups,
)
from app.db.models import (
    BodyWeightLog,
    ExerciseArchive,
    SessionStatus,
    TemplateExercise,
    User,
    WorkoutSession,
)
from app.services.archive import name_key
from app.services.strength_levels import epley_1rm

logger = logging.getLogger("gymflex.excel_export")

MAX_SHEETS = 10
MAX_COLS = 50
MAX_ROWS = 5000
MAX_FILENAME = 64

HISTORY_SET_HEADERS = [
    "Дата",
    "№ трен.",
    "Программа",
    "Упражнение",
    "Подход",
    "Вес, кг",
    "Повторы",
    "RPE",
    "Сложность",
    "Объём, кг",
    "План кг",
    "План повт.",
    "Секунды",
]

DIFFICULTY_RU = {
    "easy": "Легко",
    "normal": "Нормально",
    "hard": "Тяжело",
    "failure": "Отказ",
}

UNKNOWN_MUSCLE = "Не указано"
PROGRESS_TOP = 0  # 0 = все упражнения с ≥ min_sessions
PROGRESS_MIN_SESSIONS = 2
SUMMARY_TOP = 5
RECENT_WEEKS = 4

DATE_FMT = "DD.MM.YYYY"
MONTH_FMT = "MM.YYYY"
NUM_FMT = "0.0"
INT_FMT = "0"

# Chart palette
CLR_PRIMARY = "2F5597"
CLR_ACCENT = "C45911"
CLR_TEAL = "548235"
CLR_MUTED = "7F7F7F"
CLR_SOFT = "BDD7EE"

_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor=CLR_PRIMARY)
_TITLE_FONT = Font(bold=True, size=13, color=CLR_PRIMARY)
_ZONE_BY_KEY: dict[str, str] = {k: zone for zone, keys in MUSCLE_ZONES for k in keys}


def _safe_sheet_name(name: str, used: set[str]) -> str:
    raw = re.sub(r"[\\/*?:\[\]]", "_", (name or "Sheet").strip()) or "Sheet"
    raw = raw[:31]
    base = raw
    n = 2
    while raw in used:
        suffix = f"_{n}"
        raw = (base[: 31 - len(suffix)] + suffix)[:31]
        n += 1
    used.add(raw)
    return raw


def _cell(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool, date, datetime)):
        return value
    return str(value)


def normalize_filename(name: str | None) -> str:
    raw = (name or "export").strip() or "export"
    raw = re.sub(r"[^\w.\-]+", "_", raw, flags=re.UNICODE)
    if not raw.lower().endswith(".xlsx"):
        raw = f"{raw}.xlsx"
    return raw[:MAX_FILENAME]


def build_workbook(sheets: list[dict[str, Any]]) -> bytes:
    """sheets: [{name, headers: [str], rows: [[cell,...]]}] → xlsx bytes."""
    if not sheets:
        raise ValueError("Нужен хотя бы один лист.")
    if len(sheets) > MAX_SHEETS:
        raise ValueError(f"Слишком много листов (макс {MAX_SHEETS}).")

    wb = Workbook()
    # remove default sheet after first write
    default = wb.active
    used_names: set[str] = set()
    first = True
    for raw in sheets:
        if not isinstance(raw, dict):
            continue
        headers = list(raw.get("headers") or [])
        rows = list(raw.get("rows") or [])
        if len(headers) > MAX_COLS:
            headers = headers[:MAX_COLS]
        if len(rows) > MAX_ROWS:
            rows = rows[:MAX_ROWS]
        title = _safe_sheet_name(str(raw.get("name") or "Sheet"), used_names)
        if first:
            ws = default
            ws.title = title
            first = False
        else:
            ws = wb.create_sheet(title)
        if headers:
            ws.append([_cell(h) for h in headers])
        width = len(headers) if headers else MAX_COLS
        for row in rows:
            if not isinstance(row, (list, tuple)):
                continue
            cells = list(row)[:width]
            if headers and len(cells) < len(headers):
                cells.extend([None] * (len(headers) - len(cells)))
            ws.append([_cell(c) for c in cells])
    if first:
        # no valid sheets parsed
        raise ValueError("Пустые листы.")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def send_excel_document(
    bot: Any,
    chat_id: int,
    *,
    data: bytes,
    filename: str,
    caption: str | None = None,
) -> int:
    from aiogram.types import BufferedInputFile

    fname = normalize_filename(filename)
    doc = BufferedInputFile(data, filename=fname)
    msg = await bot.send_document(
        int(chat_id),
        doc,
        caption=(caption or "")[:1024] or None,
    )
    return int(msg.message_id)


# ---------------------------------------------------------------------------
# History data (plain rows, DB-independent aggregates)
# ---------------------------------------------------------------------------


@dataclass
class SetRow:
    exercise: str
    set_number: int
    weight: float
    reps: int
    volume: float
    rpe: int | None = None
    difficulty: str = ""
    planned_kg: float | None = None
    planned_reps: int | None = None
    muscle: str = UNKNOWN_MUSCLE
    duration_sec: int | None = None


@dataclass
class SessionRow:
    id: int
    day: date
    template: str = ""
    energy: int | None = None
    sleep: int | None = None
    pain: int | None = None
    notes: str = ""
    sets: list[SetRow] = field(default_factory=list)

    @property
    def tonnage(self) -> float:
        return sum(s.volume for s in self.sets)


@dataclass
class HistoryData:
    sessions: list[SessionRow]
    body_weight: list[tuple[date, float]] = field(default_factory=list)

    @property
    def n_sets(self) -> int:
        return sum(len(s.sets) for s in self.sessions)


@dataclass
class ProgressPoint:
    day: date
    max_weight: float
    best_e1rm: float
    volume: float
    max_reps: int
    sets: int
    total_reps: int


@dataclass
class ExerciseProgress:
    name: str
    points: list[ProgressPoint]
    bodyweight: bool
    timed: bool = False


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def progress_series(
    sessions: Iterable[SessionRow],
    *,
    top: int = PROGRESS_TOP,
    min_sessions: int = PROGRESS_MIN_SESSIONS,
) -> list[ExerciseProgress]:
    """Per-exercise per-session points. top=0 → all exercises with ≥ min_sessions."""
    by_ex: dict[str, dict[str, Any]] = {}
    for ses in sorted(sessions, key=lambda s: (s.day, s.id)):
        per_ses: dict[str, list[SetRow]] = {}
        for st in ses.sets:
            if not st.exercise:
                continue
            per_ses.setdefault(st.exercise, []).append(st)
        for name, sets in per_ses.items():
            slot = by_ex.setdefault(name, {"points": [], "has_weight": False, "timed": False})
            weights = [s.weight for s in sets]
            if any(w > 0 for w in weights):
                slot["has_weight"] = True
            durs = [int(s.duration_sec) for s in sets if s.duration_sec]
            if durs and not slot["has_weight"]:
                slot["timed"] = True
            slot["points"].append(
                ProgressPoint(
                    day=ses.day,
                    max_weight=round(max(weights), 2),
                    best_e1rm=round(max(epley_1rm(s.weight, s.reps) for s in sets), 1),
                    volume=round(sum(s.volume for s in sets), 1),
                    max_reps=max(durs) if durs and not slot["has_weight"] else max(int(s.reps) for s in sets),
                    sets=len(sets),
                    total_reps=sum(durs) if durs and not slot["has_weight"] else sum(int(s.reps) for s in sets),
                )
            )
    ranked = sorted(
        (
            (name, slot)
            for name, slot in by_ex.items()
            if len(slot["points"]) >= min_sessions
        ),
        key=lambda kv: (-len(kv[1]["points"]), kv[0]),
    )
    picked = ranked if top <= 0 else ranked[:top]
    return [
        ExerciseProgress(
            name=name,
            points=slot["points"],
            bodyweight=not slot["has_weight"],
            timed=bool(slot.get("timed")),
        )
        for name, slot in picked
    ]


def progress_singles(sessions: Iterable[SessionRow]) -> list[list[Any]]:
    """Exercises that appeared in exactly one finished session (no trend yet)."""
    by_ex: dict[str, tuple[date, float, float, int]] = {}
    for ses in sorted(sessions, key=lambda s: (s.day, s.id)):
        per_ses: dict[str, list[SetRow]] = {}
        for st in ses.sets:
            if st.exercise:
                per_ses.setdefault(st.exercise, []).append(st)
        for name, sets in per_ses.items():
            if name in by_ex:
                by_ex[name] = (ses.day, -1.0, -1.0, -1)  # mark multi
                continue
            kg = max(s.weight for s in sets)
            e1 = round(max(epley_1rm(s.weight, s.reps) for s in sets), 1)
            by_ex[name] = (ses.day, kg, e1, max(s.reps for s in sets))
    rows = []
    for name, (day, kg, e1, reps) in sorted(by_ex.items()):
        if kg < 0:
            continue
        rows.append([name, day, kg if kg > 0 else None, e1 if kg > 0 else None, reps])
    return rows


def weekly_attendance(sessions: Iterable[SessionRow]) -> list[tuple[date, int, int, float]]:
    """(week_monday, workouts, sets, tonnage) for every week in range, gaps = 0."""
    agg: dict[date, list[float]] = {}
    for ses in sessions:
        wk = week_start(ses.day)
        slot = agg.setdefault(wk, [0, 0, 0.0])
        slot[0] += 1
        slot[1] += len(ses.sets)
        slot[2] += ses.tonnage
    if not agg:
        return []
    out: list[tuple[date, int, int, float]] = []
    cur, last = min(agg), max(agg)
    while cur <= last:
        w, s, t = agg.get(cur, [0, 0, 0.0])
        out.append((cur, int(w), int(s), round(float(t), 1)))
        cur += timedelta(days=7)
    return out


def monthly_attendance(sessions: Iterable[SessionRow]) -> list[tuple[date, int, int, float]]:
    """(month_first_day, workouts, sets, tonnage), only months with data."""
    agg: dict[date, list[float]] = {}
    for ses in sessions:
        m = ses.day.replace(day=1)
        slot = agg.setdefault(m, [0, 0, 0.0])
        slot[0] += 1
        slot[1] += len(ses.sets)
        slot[2] += ses.tonnage
    return [
        (m, int(v[0]), int(v[1]), round(float(v[2]), 1)) for m, v in sorted(agg.items())
    ]


def muscle_split(
    sessions: Iterable[SessionRow],
    *,
    today: date | None = None,
    recent_weeks: int = RECENT_WEEKS,
) -> list[dict[str, Any]]:
    """Primary-muscle split: sets/tonnage recent window and all time, sorted by all-time sets."""
    today = today or today_in_bot_tz()
    since = today - timedelta(days=7 * recent_weeks)
    agg: dict[str, dict[str, float]] = {}
    total_sets = 0
    for ses in sessions:
        recent = ses.day > since
        for st in ses.sets:
            slot = agg.setdefault(
                st.muscle or UNKNOWN_MUSCLE,
                {"sets_recent": 0, "ton_recent": 0.0, "sets_all": 0, "ton_all": 0.0},
            )
            slot["sets_all"] += 1
            slot["ton_all"] += st.volume
            total_sets += 1
            if recent:
                slot["sets_recent"] += 1
                slot["ton_recent"] += st.volume
    rows = []
    for muscle, v in agg.items():
        rows.append(
            {
                "muscle": muscle,
                "sets_recent": int(v["sets_recent"]),
                "ton_recent": round(v["ton_recent"], 1),
                "sets_all": int(v["sets_all"]),
                "ton_all": round(v["ton_all"], 1),
                "share": round(100.0 * v["sets_all"] / total_sets, 1) if total_sets else 0.0,
            }
        )
    rows.sort(key=lambda r: (r["muscle"] == UNKNOWN_MUSCLE, -r["sets_all"], r["muscle"]))
    return rows


def sessions_rows(sessions: Iterable[SessionRow]) -> list[list[Any]]:
    out = []
    for ses in sorted(sessions, key=lambda s: (s.day, s.id), reverse=True):
        out.append(
            [
                ses.day,
                ses.template,
                len({s.exercise for s in ses.sets}),
                len(ses.sets),
                round(ses.tonnage, 1),
                ses.energy,
                ses.sleep,
                ses.pain,
                ses.notes,
            ]
        )
    return out


def set_rows(sessions: Iterable[SessionRow]) -> list[list[Any]]:
    out = []
    for ses in sorted(sessions, key=lambda s: (s.day, s.id), reverse=True):
        for st in ses.sets:
            out.append(
                [
                    ses.day,
                    ses.id,
                    ses.template,
                    st.exercise,
                    st.set_number,
                    st.weight,
                    st.reps,
                    st.rpe,
                    DIFFICULTY_RU.get(st.difficulty, st.difficulty),
                    st.volume,
                    st.planned_kg,
                    st.planned_reps,
                    st.duration_sec,
                ]
            )
    return out


def summary_top(progress: list[ExerciseProgress], limit: int = SUMMARY_TOP) -> list[list[Any]]:
    rows = []
    for ex in progress[:limit]:
        pts = ex.points
        if ex.bodyweight:
            best = max(p.max_reps for p in pts)
            first, last = pts[0].max_reps, pts[-1].max_reps
            metric = "повт."
        else:
            best = max(p.best_e1rm for p in pts)
            first, last = pts[0].best_e1rm, pts[-1].best_e1rm
            metric = "e1RM, кг"
        delta = round(100.0 * (last - first) / first, 1) if first else None
        rows.append([ex.name, len(pts), metric, best, first, last, delta])
    return rows


# ---------------------------------------------------------------------------
# DB loading
# ---------------------------------------------------------------------------


async def _muscle_resolver(session: AsyncSession):
    archive: dict[str, str] = {}
    for a in (
        await session.execute(
            select(ExerciseArchive).order_by(
                ExerciseArchive.owner_user_id.asc().nullsfirst(), ExerciseArchive.id
            )
        )
    ).scalars().all():
        if a.muscle_groups and a.name_key not in archive:
            archive[a.name_key] = a.muscle_groups
    te_by_id: dict[int, str] = {}
    te_by_name: dict[str, str] = {}
    for ex in (await session.execute(select(TemplateExercise))).scalars().all():
        if not ex.muscle_groups:
            continue
        te_by_id[int(ex.id)] = ex.muscle_groups
        te_by_name.setdefault(name_key(ex.name), ex.muscle_groups)
    seed = {name_key(k): v for k, v in SEED_MUSCLES_BY_NAME.items()}
    cache: dict[tuple[int | None, str], str] = {}

    def resolve(exercise_id: int | None, name: str) -> str:
        key = (exercise_id, name)
        if key in cache:
            return cache[key]
        nk = name_key(name or "")
        keys: list[str] = []
        if exercise_id is not None and exercise_id in te_by_id:
            keys = parse_muscle_groups(te_by_id[exercise_id])
        if not keys and nk in archive:
            keys = parse_muscle_groups(archive[nk])
        if not keys and nk in te_by_name:
            keys = parse_muscle_groups(te_by_name[nk])
        if not keys and nk in seed:
            keys = [k for k in seed[nk] if k in MUSCLE_BY_KEY]
        label = MUSCLE_BY_KEY.get(keys[0], UNKNOWN_MUSCLE) if keys else UNKNOWN_MUSCLE
        cache[key] = label
        return label

    return resolve


async def _finished_sessions(
    session: AsyncSession, user_id: int, limit_sessions: int
) -> list[WorkoutSession]:
    q = (
        select(WorkoutSession)
        .where(
            WorkoutSession.user_id == int(user_id),
            WorkoutSession.status == SessionStatus.finished,
        )
        .options(
            selectinload(WorkoutSession.sets),
            selectinload(WorkoutSession.template),
        )
        .order_by(WorkoutSession.session_date.desc(), WorkoutSession.id.desc())
        .limit(max(1, min(int(limit_sessions), 2000)))
    )
    return list((await session.execute(q)).scalars().all())


async def load_history_data(
    session: AsyncSession,
    user_id: int,
    *,
    limit_sessions: int = 2000,
) -> HistoryData:
    resolve = await _muscle_resolver(session)
    out: list[SessionRow] = []
    for ws in await _finished_sessions(session, user_id, limit_sessions):
        if ws.session_date is None:
            continue
        sets = sorted(ws.sets or [], key=lambda s: (int(s.set_number or 0), int(s.id or 0)))
        out.append(
            SessionRow(
                id=int(ws.id),
                day=ws.session_date,
                template=ws.template.name if ws.template else "",
                energy=ws.energy_1_5,
                sleep=ws.sleep_1_5,
                pain=ws.pain_1_5,
                notes=(ws.notes or "").strip(),
                sets=[
                    SetRow(
                        exercise=s.exercise_name or "",
                        set_number=int(s.set_number or 0),
                        weight=float(s.weight or 0),
                        reps=int(s.reps or 0),
                        volume=float(s.volume or 0),
                        rpe=s.rpe_1_10,
                        difficulty=s.difficulty.value if s.difficulty else "",
                        planned_kg=s.planned_kg,
                        planned_reps=s.planned_reps,
                        muscle=resolve(s.exercise_id, s.exercise_name or ""),
                        duration_sec=s.duration_sec,
                    )
                    for s in sets
                ],
            )
        )
    bw_q = (
        select(BodyWeightLog)
        .where(BodyWeightLog.user_id == int(user_id))
        .order_by(BodyWeightLog.recorded_at.asc(), BodyWeightLog.id.asc())
    )
    body_weight = [
        (b.recorded_at.date(), float(b.weight))
        for b in (await session.execute(bw_q)).scalars().all()
        if b.recorded_at is not None and b.weight
    ]
    return HistoryData(sessions=out, body_weight=body_weight)


async def history_sets_sheet(
    session: AsyncSession,
    user_id: int,
    *,
    limit_sessions: int = 500,
) -> dict[str, Any]:
    """Flat sets table for one user (agent reuse; dates as ISO strings)."""
    data = await load_history_data(session, user_id, limit_sessions=limit_sessions)
    rows = [[r[0].isoformat(), *r[1:]] for r in set_rows(data.sessions)]
    return {
        "name": "Подходы",
        "headers": list(HISTORY_SET_HEADERS),
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _style_header(ws: Worksheet, row: int, col: int, n: int) -> None:
    for c in range(col, col + n):
        cell = ws.cell(row=row, column=c)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def _write_block(
    ws: Worksheet,
    headers: list[str],
    rows: list[list[Any]],
    *,
    row: int = 1,
    col: int = 1,
    formats: dict[int, str] | None = None,
) -> int:
    """Write header+rows at (row, col). Returns last written row."""
    for j, h in enumerate(headers):
        ws.cell(row=row, column=col + j, value=h)
    _style_header(ws, row, col, len(headers))
    formats = formats or {}
    r = row
    for data in rows[:MAX_ROWS]:
        r += 1
        for j, v in enumerate(data[: len(headers)]):
            cell = ws.cell(row=r, column=col + j, value=_cell(v))
            fmt = formats.get(j)
            if fmt is None and isinstance(v, (date, datetime)):
                fmt = DATE_FMT
            if fmt:
                cell.number_format = fmt
    return r


def _write_table(
    ws: Worksheet,
    headers: list[str],
    rows: list[list[Any]],
    *,
    formats: dict[int, str] | None = None,
) -> None:
    last = _write_block(ws, headers, rows, formats=formats)
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{last}"
    _autosize(ws)


def _autosize(ws: Worksheet, *, min_w: int = 8, max_w: int = 45) -> None:
    widths: dict[int, int] = {}
    for row in ws.iter_rows():
        for cell in row:
            if cell.value is None:
                continue
            v = cell.value
            n = 10 if isinstance(v, (date, datetime)) else len(str(v))
            widths[cell.column] = max(widths.get(cell.column, 0), n)
    for c, w in widths.items():
        ws.column_dimensions[get_column_letter(c)].width = max(min_w, min(max_w, w + 2))


def _style_series(series: Any, color: str, *, marker: bool = True, width: float = 2.25) -> None:
    series.graphicalProperties = GraphicalProperties(
        ln=LineProperties(w=int(width * 12700), solidFill=color)
    )
    if marker:
        series.marker = Marker(symbol="circle", size=7)
        series.marker.graphicalProperties = GraphicalProperties(solidFill=color)
        series.marker.graphicalProperties.line = LineProperties(solidFill=color)
    series.smooth = False


def _fill_series(series: Any, color: str) -> None:
    series.graphicalProperties = GraphicalProperties(solidFill=color)


def _labels(show_val: bool = True, show_pct: bool = False, show_cat: bool = False) -> DataLabelList:
    lbl = DataLabelList()
    lbl.showVal = show_val
    lbl.showPercent = show_pct
    lbl.showCatName = show_cat
    lbl.showSerName = False
    return lbl


def _line_chart(
    title: str,
    y_title: str,
    *,
    height: float = 8.0,
    width: float = 15,
) -> LineChart:
    ch = LineChart()
    ch.title = title
    ch.y_axis.title = y_title
    ch.x_axis.title = None
    ch.x_axis.tickLblPos = "low"
    ch.height = height
    ch.width = width
    ch.legend.position = "b"
    ch.style = 10
    return ch


def _col_chart(title: str, y_title: str, *, height: float = 9, width: float = 16) -> BarChart:
    ch = BarChart()
    ch.type = "col"
    ch.grouping = "clustered"
    ch.title = title
    ch.y_axis.title = y_title
    ch.height = height
    ch.width = width
    ch.legend = None
    ch.style = 10
    return ch


def _bar_chart(title: str, *, height: float = 10, width: float = 14) -> BarChart:
    ch = BarChart()
    ch.type = "bar"
    ch.grouping = "clustered"
    ch.title = title
    ch.height = height
    ch.width = width
    ch.legend = None
    ch.style = 10
    return ch


def _fmt_day(d: date) -> str:
    return d.strftime("%d.%m")


def _fmt_month(d: date) -> str:
    return d.strftime("%m.%Y")


def _render_summary(ws: Worksheet, user: User, data: HistoryData, progress: list[ExerciseProgress]) -> None:
    days = [s.day for s in data.sessions]
    first, last = min(days), max(days)
    weeks = max(1, ((week_start(last) - week_start(first)).days // 7) + 1)
    ws["A1"] = f"GymFlex · история тренировок: {user.display_name or user.short_code or user.id}"
    ws["A1"].font = _TITLE_FONT
    facts: list[tuple[str, Any, str | None]] = [
        ("Первая тренировка", first, DATE_FMT),
        ("Последняя тренировка", last, DATE_FMT),
        ("Тренировок", len(data.sessions), INT_FMT),
        ("Подходов", data.n_sets, INT_FMT),
        ("Тоннаж всего, кг", round(sum(s.tonnage for s in data.sessions), 1), "#,##0"),
        ("Тренировок в неделю (в среднем)", round(len(data.sessions) / weeks, 2), "0.00"),
        ("Выгружено", today_in_bot_tz(), DATE_FMT),
    ]
    r = 3
    for label, value, fmt in facts:
        ws.cell(row=r, column=1, value=label).font = Font(bold=True)
        cell = ws.cell(row=r, column=2, value=value)
        if fmt:
            cell.number_format = fmt
        r += 1
    top = summary_top(progress)
    if top:
        r += 1
        ws.cell(row=r, column=1, value="Топ упражнений (по числу тренировок)").font = _TITLE_FONT
        _write_block(
            ws,
            ["Упражнение", "Тренировок", "Метрика", "Лучший", "Первый", "Последний", "Изменение, %"],
            top,
            row=r + 1,
            formats={3: NUM_FMT, 4: NUM_FMT, 5: NUM_FMT, 6: NUM_FMT},
        )
    _autosize(ws)
    ws.column_dimensions["A"].width = 36


def _render_progress(
    ws: Worksheet,
    progress: list[ExerciseProgress],
    *,
    singles: list[list[Any]] | None = None,
) -> None:
    if not progress and not singles:
        ws["A1"] = f"Нужно хотя бы {PROGRESS_MIN_SESSIONS} тренировки с одним упражнением."
        return
    block_min_rows = 16
    r = 1
    if progress:
        ws.cell(row=r, column=1, value=f"Прогресс по упражнениям · {len(progress)} шт.").font = _TITLE_FONT
        r = 3
    for ex in progress:
        first, last_pt = ex.points[0], ex.points[-1]
        if ex.timed:
            delta = last_pt.max_reps - first.max_reps
            tip = f"{ex.name}  ·  {len(ex.points)} трен.  ·  {first.max_reps}→{last_pt.max_reps} с ({delta:+d})"
        elif ex.bodyweight:
            delta = last_pt.max_reps - first.max_reps
            tip = f"{ex.name}  ·  {len(ex.points)} трен.  ·  {first.max_reps}→{last_pt.max_reps} повт. ({delta:+d})"
        else:
            delta = round(last_pt.best_e1rm - first.best_e1rm, 1)
            tip = (
                f"{ex.name}  ·  {len(ex.points)} трен.  ·  "
                f"e1RM {first.best_e1rm}→{last_pt.best_e1rm} кг ({delta:+.1f})"
            )
        ws.cell(row=r, column=1, value=tip).font = _TITLE_FONT
        if ex.timed or ex.bodyweight:
            unit = "Макс. секунды" if ex.timed else "Макс. повторы"
            total_h = "Секунд всего" if ex.timed else "Повторов всего"
            headers = ["Дата", "Подпись", unit, "Подходов", total_h]
            rows = [[p.day, _fmt_day(p.day), p.max_reps, p.sets, p.total_reps] for p in ex.points]
            formats = {2: INT_FMT, 3: INT_FMT, 4: INT_FMT}
            val_col, end_col = 3, 3
            y_title = "секунды" if ex.timed else "повторы"
            colors = [CLR_TEAL]
        else:
            headers = ["Дата", "Подпись", "Макс. вес, кг", "e1RM, кг", "Объём, кг"]
            rows = [
                [p.day, _fmt_day(p.day), p.max_weight, p.best_e1rm, p.volume] for p in ex.points
            ]
            formats = {2: NUM_FMT, 3: NUM_FMT, 4: NUM_FMT}
            val_col, end_col = 3, 4
            y_title = "кг"
            colors = [CLR_PRIMARY, CLR_ACCENT]
        hdr = r + 1
        last = _write_block(ws, headers, rows, row=hdr, formats=formats)
        # hide helper date/label cols used only for charts? keep both: date for filter, Подпись for axis
        ch = _line_chart(ex.name, y_title)
        ch.add_data(
            Reference(ws, min_col=val_col, max_col=end_col, min_row=hdr, max_row=last),
            titles_from_data=True,
        )
        ch.set_categories(Reference(ws, min_col=2, min_row=hdr + 1, max_row=last))
        for i, s in enumerate(ch.series):
            _style_series(s, colors[i % len(colors)])
        # labels on the last series (e1RM / reps) — less clutter than both
        if ch.series:
            ch.series[-1].dLbls = _labels(show_val=True)
        ws.add_chart(ch, f"G{r}")
        r = max(last, r + block_min_rows) + 2
    if singles:
        ws.cell(row=r, column=1, value="Упражнения с одной тренировкой (пока без графика)").font = _TITLE_FONT
        _write_block(
            ws,
            ["Упражнение", "Дата", "Макс. вес, кг", "e1RM, кг", "Макс. повторы"],
            singles,
            row=r + 1,
            formats={2: NUM_FMT, 3: NUM_FMT, 4: INT_FMT},
        )
    _autosize(ws)
    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 8


def _render_attendance(ws: Worksheet, data: HistoryData) -> None:
    weekly = weekly_attendance(data.sessions)
    monthly = monthly_attendance(data.sessions)
    # String labels in col A / F so Excel shows categories (date axis often blanks them out).
    week_rows = [[_fmt_day(w), n, sets, ton] for w, n, sets, ton in weekly]
    month_rows = [[_fmt_month(m), n, sets, ton] for m, n, sets, ton in monthly]
    last = _write_block(
        ws,
        ["Неделя с", "Тренировок", "Подходов", "Тоннаж, кг"],
        week_rows,
        formats={1: INT_FMT, 2: INT_FMT, 3: "#,##0"},
    )
    ws.freeze_panes = "A2"
    m_last = _write_block(
        ws,
        ["Месяц", "Тренировок", "Подходов", "Тоннаж, кг"],
        month_rows,
        col=6,
        formats={1: INT_FMT, 2: INT_FMT, 3: "#,##0"},
    )
    if weekly:
        ch = _col_chart("Тренировок в неделю", "тренировок")
        ch.y_axis.majorUnit = 1
        ch.add_data(Reference(ws, min_col=2, min_row=1, max_row=last), titles_from_data=True)
        ch.set_categories(Reference(ws, min_col=1, min_row=2, max_row=last))
        if ch.series:
            _fill_series(ch.series[0], CLR_PRIMARY)
            ch.series[0].dLbls = _labels(show_val=True)
        ws.add_chart(ch, "K2")
    if monthly:
        ch = _col_chart("Тоннаж по месяцам, кг", "кг")
        ch.add_data(Reference(ws, min_col=9, min_row=1, max_row=m_last), titles_from_data=True)
        ch.set_categories(Reference(ws, min_col=6, min_row=2, max_row=m_last))
        if ch.series:
            _fill_series(ch.series[0], CLR_ACCENT)
            ch.series[0].dLbls = _labels(show_val=True)
        ws.add_chart(ch, "K20")
    _autosize(ws)


def _render_muscles(ws: Worksheet, data: HistoryData) -> None:
    split = muscle_split(data.sessions)
    rows = [
        [
            r["muscle"],
            _ZONE_FROM_LABEL.get(r["muscle"], ""),
            r["sets_recent"],
            r["ton_recent"],
            r["sets_all"],
            r["ton_all"],
            r["share"],
        ]
        for r in split
    ]
    _write_table(
        ws,
        [
            "Группа мышц",
            "Зона",
            f"Подходов ({RECENT_WEEKS} нед.)",
            f"Тоннаж ({RECENT_WEEKS} нед.), кг",
            "Подходов (всё время)",
            "Тоннаж (всё время), кг",
            "Доля подходов, %",
        ],
        rows,
        formats={2: INT_FMT, 3: "#,##0", 4: INT_FMT, 5: "#,##0", 6: NUM_FMT},
    )
    if not rows:
        return
    last = len(rows) + 1
    pie = PieChart()
    pie.title = "Подходы по группам (всё время)"
    pie.height, pie.width = 11, 15
    pie.style = 10
    pie.add_data(Reference(ws, min_col=5, min_row=1, max_row=last), titles_from_data=True)
    pie.set_categories(Reference(ws, min_col=1, min_row=2, max_row=last))
    pie.dataLabels = _labels(show_val=False, show_pct=True, show_cat=True)
    ws.add_chart(pie, "I2")
    bar = _bar_chart(f"Подходы за {RECENT_WEEKS} нед.")
    bar.add_data(Reference(ws, min_col=3, min_row=1, max_row=last), titles_from_data=True)
    bar.set_categories(Reference(ws, min_col=1, min_row=2, max_row=last))
    if bar.series:
        _fill_series(bar.series[0], CLR_TEAL)
        bar.series[0].dLbls = _labels(show_val=True)
    ws.add_chart(bar, "I24")


def _render_body_weight(ws: Worksheet, data: HistoryData) -> None:
    rows = [[d, _fmt_day(d), w] for d, w in data.body_weight]
    _write_table(
        ws,
        ["Дата", "Подпись", "Вес, кг"],
        rows,
        formats={2: NUM_FMT},
    )
    last = len(rows) + 1
    ch = _line_chart("Вес тела", "кг", width=14)
    ch.add_data(Reference(ws, min_col=3, min_row=1, max_row=last), titles_from_data=True)
    ch.set_categories(Reference(ws, min_col=2, min_row=2, max_row=last))
    if ch.series:
        _style_series(ch.series[0], CLR_PRIMARY)
        ch.series[0].dLbls = _labels(show_val=True)
    ws.add_chart(ch, "E2")


_ZONE_FROM_LABEL: dict[str, str] = {
    MUSCLE_BY_KEY[k]: zone for k, zone in _ZONE_BY_KEY.items() if k in MUSCLE_BY_KEY
}


def build_history_workbook(user: User, data: HistoryData) -> bytes:
    if not data.sessions:
        raise ValueError("Нет завершённых тренировок для выгрузки.")
    progress = progress_series(data.sessions)
    singles = progress_singles(data.sessions)
    wb = Workbook()
    ws = wb.active
    ws.title = "Сводка"
    _render_summary(ws, user, data, progress)
    _render_progress(wb.create_sheet("Прогресс"), progress, singles=singles)
    _render_attendance(wb.create_sheet("Посещаемость"), data)
    _render_muscles(wb.create_sheet("Мышцы"), data)
    _write_table(
        wb.create_sheet("Тренировки"),
        ["Дата", "Программа", "Упражнений", "Подходов", "Тоннаж, кг", "Энергия", "Сон", "Боль", "Заметка"],
        sessions_rows(data.sessions),
        formats={4: "#,##0"},
    )
    _write_table(
        wb.create_sheet("Подходы"),
        list(HISTORY_SET_HEADERS),
        set_rows(data.sessions),
        formats={5: NUM_FMT, 9: "#,##0"},
    )
    if data.body_weight:
        _render_body_weight(wb.create_sheet("Вес тела"), data)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def export_user_history_xlsx(
    session: AsyncSession,
    user: User,
) -> tuple[bytes, str, int, int]:
    """Return (xlsx_bytes, filename, session_count, set_count). Raises ValueError if empty."""
    data = await load_history_data(session, int(user.id))
    payload = build_history_workbook(user, data)
    code = re.sub(r"[^\w\-]+", "_", (user.short_code or f"u{user.id}"))[:16]
    stamp = today_in_bot_tz().strftime("%Y%m%d")
    fname = f"gymflex_history_{code}_{stamp}.xlsx"
    return payload, fname, len(data.sessions), data.n_sets
