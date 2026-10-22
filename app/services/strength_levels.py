"""Strength level gamification: e1RM / BW (or reps) vs editable standards."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.data.strength_standards import (
    ALIAS_ONLY_KEYS,
    ALIASES,
    DEFAULT_ISOLATION_FEMALE,
    DEFAULT_ISOLATION_MALE,
    SEED,
    SETTING_STANDARDS_VERSION,
    STANDARDS_VERSION,
)
from app.db.models import (
    AppSetting,
    ExerciseArchive,
    ExerciseStrengthStandard,
    SessionStatus,
    TemplateExercise,
    User,
    WorkoutSession,
)
from app.services.archive import name_key
from app import ui_copy as ui

NUM_LEVELS = 10
EPLEY_MAX_REPS = 12
# 1 = humiliating floor … 10 = immortal ceiling (order readable from the word)
LEVEL_LABELS = (
    "Опарыш",
    "Планктон",
    "Салага",
    "Боец",
    "Ветеран",
    "Зверь",
    "Чемпион",
    "Титан",
    "Легенда",
    "Бессмертный",
)
BELOW_LABEL = "Слизь"
LEVEL_EMOJIS = (
    "🪱",  # Опарыш
    "🦠",  # Планктон
    "🦐",  # Салага
    "⚔️",  # Боец
    "🛡️",  # Ветеран
    "🐺",  # Зверь
    "🏆",  # Чемпион
    "⛰️",  # Титан
    "🔥",  # Легенда
    "👑",  # Бессмертный
)
BELOW_EMOJI = "🫧"
_MALE_ATTRS = tuple(f"male_t{i}" for i in range(1, NUM_LEVELS + 1))
_FEMALE_ATTRS = tuple(f"female_t{i}" for i in range(1, NUM_LEVELS + 1))


@dataclass
class LevelResult:
    exercise_name: str
    level_index: int | None  # 0..9 or None if below level 1
    level_label: str
    mode: str
    value: float  # ratio or reps
    e1rm: float | None
    body_weight: float | None
    next_label: str | None
    next_threshold: float | None
    next_e1rm_kg: float | None
    next_work_weight: float | None
    target_reps: int
    missing_standard: bool = False
    missing_bw: bool = False
    needs_review: bool = False


def epley_1rm(weight: float, reps: int) -> float:
    if weight <= 0:
        return 0.0
    r = max(min(int(reps), EPLEY_MAX_REPS), 1)
    if r == 1:
        return float(weight)
    return float(weight) * (1.0 + r / 30.0)


def work_weight_for_reps(e1rm: float, reps: int) -> float:
    """Inverse Epley: weight that yields ~e1rm at given reps."""
    r = max(min(int(reps), EPLEY_MAX_REPS), 1)
    if r == 1:
        return e1rm
    return e1rm / (1.0 + r / 30.0)


def effective_reps(
    reps: int,
    *,
    weight: float = 0.0,
    body_weight: float | None = None,
) -> float:
    """Reps-mode score: bare reps, or reps boosted by added load / BW."""
    r = max(float(reps), 0.0)
    if weight > 0 and body_weight and body_weight > 0:
        return r * (1.0 + float(weight) / float(body_weight))
    return r


def best_set_from_parts(parts: Sequence[dict]) -> tuple[float, int, float]:
    """Return (weight, reps, e1rm) for the strongest logged set."""
    best_w, best_r, best_e = 0.0, 0, 0.0
    for p in parts:
        w = float(p.get("weight") or 0)
        r = int(p.get("reps") or 0)
        if w <= 0 and r <= 0:
            continue
        e = epley_1rm(w, r) if w > 0 else float(r)
        if e > best_e or (abs(e - best_e) < 1e-6 and w > best_w):
            best_w, best_r, best_e = w, r, e
    return best_w, best_r, best_e


def resolve_key(raw_name: str) -> str:
    key = name_key(raw_name)
    return ALIASES.get(key, key)


def thresholds_for(std: ExerciseStrengthStandard, sex: str) -> list[float]:
    attrs = _FEMALE_ATTRS if sex == "female" else _MALE_ATTRS
    return [float(getattr(std, a) or 0) for a in attrs]


def set_thresholds(std: ExerciseStrengthStandard, sex: str, values: Sequence[float]) -> None:
    v = [float(x) for x in values]
    if len(v) != NUM_LEVELS:
        raise ValueError("need_10")
    if any(v[i] >= v[i + 1] for i in range(NUM_LEVELS - 1)):
        raise ValueError("not_increasing")
    attrs = _FEMALE_ATTRS if sex == "female" else _MALE_ATTRS
    for attr, val in zip(attrs, v, strict=True):
        setattr(std, attr, val)
    std.needs_review = False


def level_index_for(value: float, thresholds: Sequence[float]) -> int | None:
    idx: int | None = None
    for i, t in enumerate(thresholds):
        if value + 1e-9 >= float(t):
            idx = i
        else:
            break
    return idx


def _apply_pair(std: ExerciseStrengthStandard, male: Sequence[float], female: Sequence[float]) -> None:
    for attr, val in zip(_MALE_ATTRS, male, strict=True):
        setattr(std, attr, float(val))
    for attr, val in zip(_FEMALE_ATTRS, female, strict=True):
        setattr(std, attr, float(val))


def _row_from_seed(key: str, payload: dict[str, Any]) -> ExerciseStrengthStandard:
    male = tuple(payload["male"])
    female = tuple(payload["female"])
    row = ExerciseStrengthStandard(
        name=str(payload.get("name") or key)[:128],
        name_key=key,
        mode=str(payload.get("mode") or "ratio"),
        needs_review=bool(payload.get("needs_review", False)),
    )
    _apply_pair(row, male, female)
    return row


def _default_isolation_row(name: str, key: str) -> ExerciseStrengthStandard:
    row = ExerciseStrengthStandard(
        name=name.strip()[:128],
        name_key=key,
        mode="ratio",
        needs_review=True,
    )
    _apply_pair(row, DEFAULT_ISOLATION_MALE, DEFAULT_ISOLATION_FEMALE)
    return row


async def ensure_standards(session: AsyncSession) -> int:
    """Insert seed rows for missing keys only. Returns number inserted."""
    existing = {
        r.name_key
        for r in (await session.execute(select(ExerciseStrengthStandard))).scalars().all()
    }
    added = 0
    for key, payload in SEED.items():
        if key in existing or key in ALIAS_ONLY_KEYS:
            continue
        session.add(_row_from_seed(key, payload))
        existing.add(key)
        added += 1
    if added:
        await session.commit()
    return added


async def upgrade_standards_to_v10(session: AsyncSession) -> int:
    """Fill t6..t10 / reseed from SL-based 10-level seeds when migrating from 5 levels."""
    rows = list((await session.execute(select(ExerciseStrengthStandard))).scalars().all())
    if not rows:
        return 0
    needs = any(getattr(r, "male_t10", None) is None for r in rows)
    if not needs:
        # Also upgrade if still looking like old 5-level seed (t6 equals default NULL filled as 0)
        # After ALTER, SQLite leaves new cols NULL → needs=True. If already filled, skip.
        return 0

    updated = 0
    for std in rows:
        payload = SEED.get(std.name_key)
        if payload:
            fresh = _row_from_seed(std.name_key, payload)
            std.name = fresh.name
            std.mode = fresh.mode
            _apply_pair(std, [getattr(fresh, a) for a in _MALE_ATTRS], [getattr(fresh, a) for a in _FEMALE_ATTRS])
            std.needs_review = fresh.needs_review
        else:
            # Expand old t1..t5 into 10 steps, or fall back to isolation defaults
            old_m = [float(getattr(std, f"male_t{i}") or 0) for i in range(1, 6)]
            old_f = [float(getattr(std, f"female_t{i}") or 0) for i in range(1, 6)]
            if all(x > 0 for x in old_m) and all(x > 0 for x in old_f):
                male = _expand_five_to_ten(old_m)
                female = _expand_five_to_ten(old_f)
                _apply_pair(std, male, female)
            else:
                _apply_pair(std, DEFAULT_ISOLATION_MALE, DEFAULT_ISOLATION_FEMALE)
                std.needs_review = True
        updated += 1
    if updated:
        await session.commit()
    return updated


async def reseed_standards(session: AsyncSession) -> int:
    """Overwrite seed rows when STANDARDS_VERSION bumps; drop alias-only duplicates."""
    row = await session.get(AppSetting, SETTING_STANDARDS_VERSION)
    current = int(row.value) if row and str(row.value).isdigit() else 0
    if current >= STANDARDS_VERSION:
        return 0

    updated = 0
    existing = {
        r.name_key: r
        for r in (await session.execute(select(ExerciseStrengthStandard))).scalars().all()
    }

    for key in list(ALIAS_ONLY_KEYS):
        alias_row = existing.pop(key, None)
        if alias_row is not None:
            await session.delete(alias_row)
            updated += 1

    for key, payload in SEED.items():
        if key in ALIAS_ONLY_KEYS:
            continue
        fresh = _row_from_seed(key, payload)
        std = existing.get(key)
        if std is None:
            session.add(fresh)
            existing[key] = fresh
        else:
            std.name = fresh.name
            std.mode = fresh.mode
            _apply_pair(
                std,
                [getattr(fresh, a) for a in _MALE_ATTRS],
                [getattr(fresh, a) for a in _FEMALE_ATTRS],
            )
            std.needs_review = fresh.needs_review
        updated += 1

    if row is None:
        session.add(AppSetting(key=SETTING_STANDARDS_VERSION, value=str(STANDARDS_VERSION)))
    else:
        row.value = str(STANDARDS_VERSION)
    await session.commit()
    return updated


def _expand_five_to_ten(five: Sequence[float]) -> list[float]:
    beg, nov, mid, adv, elite = (float(x) for x in five)
    vals = [
        round(beg * 0.55, 3),
        round(beg, 3),
        round((beg + nov) / 2, 3),
        round(nov, 3),
        round((nov + mid) / 2, 3),
        round(mid, 3),
        round((mid + adv) / 2, 3),
        round(adv, 3),
        round((adv + elite) / 2, 3),
        round(elite * 1.18, 3),
    ]
    out = [vals[0]]
    for v in vals[1:]:
        out.append(max(v, out[-1] + 0.01))
    return [round(x, 3) for x in out]


async def sync_standards_from_catalog(session: AsyncSession) -> int:
    """Create missing standards for archive + template names. Does not overwrite."""
    await ensure_standards(session)
    existing = {
        r.name_key: r
        for r in (await session.execute(select(ExerciseStrengthStandard))).scalars().all()
    }
    names: set[str] = set()
    for n in (await session.execute(select(ExerciseArchive.name))).scalars().all():
        if n:
            names.add(n)
    for n in (await session.execute(select(TemplateExercise.name))).scalars().all():
        if n:
            names.add(n)

    added = 0
    for raw in names:
        key = resolve_key(raw)
        if key in existing or key in ALIAS_ONLY_KEYS:
            continue
        if key in SEED:
            row = _row_from_seed(key, SEED[key])
        else:
            row = _default_isolation_row(raw, key)
        session.add(row)
        existing[key] = row
        added += 1
    if added:
        await session.commit()
    return added


async def reset_standard_to_seed(session: AsyncSession, std_id: int) -> ExerciseStrengthStandard | None:
    std = await session.get(ExerciseStrengthStandard, std_id)
    if not std:
        return None
    payload = SEED.get(std.name_key)
    if not payload:
        return None
    fresh = _row_from_seed(std.name_key, payload)
    std.name = fresh.name
    std.mode = fresh.mode
    _apply_pair(
        std,
        [getattr(fresh, a) for a in _MALE_ATTRS],
        [getattr(fresh, a) for a in _FEMALE_ATTRS],
    )
    std.needs_review = fresh.needs_review
    await session.commit()
    return std


async def get_standard(session: AsyncSession, exercise_name: str) -> ExerciseStrengthStandard | None:
    key = resolve_key(exercise_name)
    result = await session.execute(
        select(ExerciseStrengthStandard).where(ExerciseStrengthStandard.name_key == key)
    )
    return result.scalar_one_or_none()


def evaluate_level(
    *,
    exercise_name: str,
    std: ExerciseStrengthStandard | None,
    parts: Sequence[dict],
    body_weight: float | None,
    sex: str | None,
    target_reps: int = 10,
) -> LevelResult:
    sex_key = "female" if sex == "female" else "male"
    weight, reps, e1rm = best_set_from_parts(parts)
    if not std:
        return LevelResult(
            exercise_name=exercise_name,
            level_index=None,
            level_label="нет шкалы",
            mode="ratio",
            value=0.0,
            e1rm=e1rm if weight > 0 else None,
            body_weight=body_weight,
            next_label=None,
            next_threshold=None,
            next_e1rm_kg=None,
            next_work_weight=None,
            target_reps=target_reps,
            missing_standard=True,
        )

    if std.mode == "reps":
        value = effective_reps(reps, weight=weight, body_weight=body_weight)
        if value <= 0:
            value = float(e1rm) if e1rm else 0.0
        thresholds = thresholds_for(std, sex_key)
        idx = level_index_for(value, thresholds)
        label = LEVEL_LABELS[idx] if idx is not None else BELOW_LABEL
        next_label = None
        next_th = None
        if idx is None:
            next_label, next_th = LEVEL_LABELS[0], thresholds[0]
        elif idx < NUM_LEVELS - 1:
            next_label, next_th = LEVEL_LABELS[idx + 1], thresholds[idx + 1]
        return LevelResult(
            exercise_name=exercise_name,
            level_index=idx,
            level_label=label,
            mode="reps",
            value=value,
            e1rm=None,
            body_weight=body_weight,
            next_label=next_label,
            next_threshold=next_th,
            next_e1rm_kg=None,
            next_work_weight=None,
            target_reps=target_reps,
            needs_review=bool(std.needs_review),
        )

    if not body_weight or body_weight <= 0:
        return LevelResult(
            exercise_name=exercise_name,
            level_index=None,
            level_label="нет веса тела",
            mode="ratio",
            value=0.0,
            e1rm=e1rm if weight > 0 else None,
            body_weight=None,
            next_label=None,
            next_threshold=None,
            next_e1rm_kg=None,
            next_work_weight=None,
            target_reps=target_reps,
            missing_bw=True,
            needs_review=bool(std.needs_review),
        )

    ratio = e1rm / float(body_weight) if e1rm > 0 else 0.0
    thresholds = thresholds_for(std, sex_key)
    idx = level_index_for(ratio, thresholds)
    label = LEVEL_LABELS[idx] if idx is not None else BELOW_LABEL
    next_label = None
    next_th = None
    next_e1rm = None
    next_work = None
    if idx is None:
        next_label, next_th = LEVEL_LABELS[0], thresholds[0]
    elif idx < NUM_LEVELS - 1:
        next_label, next_th = LEVEL_LABELS[idx + 1], thresholds[idx + 1]
    if next_th is not None:
        next_e1rm = float(next_th) * float(body_weight)
        next_work = work_weight_for_reps(next_e1rm, target_reps)
    return LevelResult(
        exercise_name=exercise_name,
        level_index=idx,
        level_label=label,
        mode="ratio",
        value=ratio,
        e1rm=e1rm,
        body_weight=float(body_weight),
        next_label=next_label,
        next_threshold=next_th,
        next_e1rm_kg=next_e1rm,
        next_work_weight=next_work,
        target_reps=target_reps,
        needs_review=bool(std.needs_review),
    )


def level_emoji(level_index: int | None, *, label: str | None = None) -> str:
    if level_index is not None and 0 <= level_index < NUM_LEVELS:
        return LEVEL_EMOJIS[level_index]
    if label == BELOW_LABEL or level_index is None:
        return BELOW_EMOJI
    return "❔"


def progress_bar(fraction: float, *, width: int = 10) -> str:
    """Unicode bar for Telegram (no real colors)."""
    f = max(0.0, min(1.0, float(fraction)))
    filled = int(round(f * width))
    filled = max(0, min(width, filled))
    return "▓" * filled + "░" * (width - filled)


def progress_to_next(
    value: float,
    level_index: int | None,
    thresholds: Sequence[float],
) -> float:
    if not thresholds:
        return 0.0
    if level_index is None:
        lo, hi = 0.0, float(thresholds[0])
    elif level_index >= NUM_LEVELS - 1:
        return 1.0
    else:
        lo = float(thresholds[level_index])
        hi = float(thresholds[level_index + 1])
    if hi <= lo:
        return 1.0
    return max(0.0, min(1.0, (float(value) - lo) / (hi - lo)))


def format_level_badge(level_index: int | None, label: str) -> str:
    return f"{level_emoji(level_index, label=label)} <b>{ui.esc(label)}</b>"


def format_level_feedback(result: LevelResult) -> str:
    if result.missing_bw:
        return "Уровень силы: укажи вес тела (/weight), тогда посчитаю."
    if result.missing_standard:
        return (
            "Уровень силы: шкалы для этого упражнения пока нет. "
            "Админ может добавить в «Уровни силы»."
        )
    badge = format_level_badge(result.level_index, result.level_label)
    lines = [f"Уровень: {badge}"]
    if result.mode == "reps":
        lines.append(f"Лучший подход: <code>{result.value:g}</code> эфф. повт.")
    else:
        e1 = f"{result.e1rm:g}" if result.e1rm else "?"
        lines.append(f"e1RM ~<code>{e1}</code> кг · <code>{result.value:.2f}</code>×BW")
    if result.next_label and result.next_threshold is not None:
        nxt = format_level_badge(
            (result.level_index + 1) if result.level_index is not None else 0,
            result.next_label,
        )
        if result.mode == "reps":
            lines.append(f"Следующий ({nxt}): от <code>{result.next_threshold:g}</code> повт.")
        else:
            e1 = f"{result.next_e1rm_kg:g}" if result.next_e1rm_kg else "?"
            ww = f"{result.next_work_weight:g}" if result.next_work_weight else "?"
            lines.append(
                f"Следующий ({nxt}): e1RM ~<code>{e1}</code> кг "
                f"≈ <code>{ww}</code> кг × {result.target_reps}"
            )
    elif result.level_index == NUM_LEVELS - 1:
        lines.append(f"Ты на вершине шкалы — {format_level_badge(9, LEVEL_LABELS[-1])}.")
    if result.needs_review:
        lines.append("<i>Шкала помечена «нужен review» в админке.</i>")
    return "\n".join(lines)


DELTA_MARKERS = {
    "up": "🟢",
    "down": "🔴",
    "same": "🔵",
    "debut": "🔵",
}


def _level_frac(
    result: LevelResult,
    std: ExerciseStrengthStandard | None,
    sex: str | None,
) -> float:
    if not std or result.missing_standard or result.missing_bw:
        return 0.0
    sex_key = "female" if sex == "female" else "male"
    return progress_to_next(result.value, result.level_index, thresholds_for(std, sex_key))


def delta_marker(
    before: LevelResult | None,
    after: LevelResult,
    *,
    before_frac: float,
    after_frac: float,
) -> str:
    if (
        before is None
        or before.missing_standard
        or before.missing_bw
        or (before.value <= 0 and (before.level_index is None))
    ):
        return "debut"
    bi = before.level_index if before.level_index is not None else -1
    ai = after.level_index if after.level_index is not None else -1
    if ai > bi or after_frac > before_frac + 0.005:
        return "up"
    if ai < bi or after_frac < before_frac - 0.005:
        return "down"
    return "same"


def _delta_pct_label(marker: str, before_frac: float, after_frac: float) -> str:
    if marker == "debut":
        return "дебют"
    diff = int(round((after_frac - before_frac) * 100))
    if marker == "same" or diff == 0:
        return "оптимально"
    if diff > 0:
        return f"+{diff}%"
    return f"{diff}%"


async def best_parts_before_session(
    session: AsyncSession,
    user_id: int,
    exercise_name: str,
    *,
    exclude_session_id: int,
) -> list[dict]:
    """Best historical sets for exercise from finished sessions except current."""
    from app.db.models import SessionSet

    key = resolve_key(exercise_name)
    result = await session.execute(
        select(SessionSet, WorkoutSession)
        .join(WorkoutSession, WorkoutSession.id == SessionSet.session_id)
        .where(
            WorkoutSession.user_id == user_id,
            WorkoutSession.status == SessionStatus.finished,
            WorkoutSession.id != exclude_session_id,
        )
        .order_by(WorkoutSession.session_date.desc(), SessionSet.id.desc())
        .limit(400)
    )
    parts: list[dict] = []
    for sset, _ws in result.all():
        if resolve_key(sset.exercise_name or "") != key:
            continue
        parts.append(
            {
                "weight": sset.weight,
                "reps": sset.reps,
                "set_number": sset.set_number,
            }
        )
        if len(parts) >= 24:
            break
    return parts


def format_level_delta_block(
    before: LevelResult | None,
    after: LevelResult,
    *,
    std: ExerciseStrengthStandard | None,
    sex: str | None,
) -> str:
    """Full level feedback + was/became delta for post-log prefix."""
    if after.missing_bw or after.missing_standard:
        return format_level_feedback(after)

    after_frac = _level_frac(after, std, sex)
    before_frac = _level_frac(before, std, sex) if before else 0.0
    marker = delta_marker(
        before, after, before_frac=before_frac, after_frac=after_frac
    )
    emoji = DELTA_MARKERS[marker]
    pct_now = int(round(after_frac * 100))
    bar = progress_bar(after_frac)
    delta_lbl = _delta_pct_label(marker, before_frac, after_frac)

    lines = [format_level_feedback(after)]
    lines.append(f"<code>{bar}</code> {pct_now}%")

    if marker == "debut":
        lines.append(f"{emoji} <i>дебют на шкале</i>")
    else:
        assert before is not None
        rank_change = ""
        bi = before.level_index
        ai = after.level_index
        if bi != ai and before.level_label != after.level_label:
            rank_change = (
                f" · {level_emoji(bi, label=before.level_label)}{ui.esc(before.level_label)}"
                f" → {level_emoji(ai, label=after.level_label)}{ui.esc(after.level_label)}"
            )
        was_pct = int(round(before_frac * 100))
        lines.append(
            f"{emoji} было <code>{was_pct}%</code> → "
            f"<b>{ui.esc(delta_lbl)}</b>{rank_change}"
        )
    return "\n".join(lines)


def format_level_strip(
    before: LevelResult | None,
    after: LevelResult,
    *,
    name: str,
    exercise_id: int | None,
    std: ExerciseStrengthStandard | None,
    sex: str | None,
) -> dict[str, Any]:
    """Compact one-liner strip for session map."""
    if after.missing_bw or after.missing_standard:
        return {
            "exercise_id": exercise_id,
            "name": name,
            "marker": "same",
            "html": (
                f"❔ <b>{ui.esc(name)}</b> · "
                f"<i>{ui.esc(after.level_label)}</i>"
            ),
        }

    after_frac = _level_frac(after, std, sex)
    before_frac = _level_frac(before, std, sex) if before else 0.0
    marker = delta_marker(
        before, after, before_frac=before_frac, after_frac=after_frac
    )
    emoji = DELTA_MARKERS[marker]
    pct = int(round(after_frac * 100))
    bar = progress_bar(after_frac, width=8)
    delta_lbl = _delta_pct_label(marker, before_frac, after_frac)
    short = name if len(name) <= 28 else name[:27] + "…"
    html = (
        f"{emoji} <b>{ui.esc(short)}</b> · "
        f"{level_emoji(after.level_index, label=after.level_label)}"
        f"{ui.esc(after.level_label)}  "
        f"<code>{bar}</code> {pct}%  <i>{ui.esc(delta_lbl)}</i>"
    )
    return {
        "exercise_id": exercise_id,
        "name": name,
        "marker": marker,
        "html": html,
    }


async def build_session_level_strips(
    session: AsyncSession,
    user: User,
    ws: WorkoutSession,
    *,
    exercises: Sequence[Any] | None = None,
) -> list[str]:
    """Rebuild compact level strips from DB sets (survives leave/reenter)."""
    from collections import defaultdict

    by_key: dict[tuple[int | None, str], list[dict]] = defaultdict(list)
    order: list[tuple[int | None, str]] = []
    for s in ws.sets:
        eid = s.exercise_id
        name = s.exercise_name or "?"
        key = (eid, name)
        if key not in by_key:
            order.append(key)
        by_key[key].append(
            {"weight": s.weight, "reps": s.reps, "set_number": s.set_number}
        )

    # Prefer template exercise order when available
    if exercises:
        preferred: list[tuple[int | None, str]] = []
        seen: set[tuple[int | None, str]] = set()
        for ex in exercises:
            eid = getattr(ex, "id", None)
            name = getattr(ex, "name", None) or "?"
            # match by id first
            matched = None
            for k in order:
                if eid is not None and k[0] == eid:
                    matched = k
                    break
            if matched is None:
                for k in order:
                    if resolve_key(k[1]) == resolve_key(name):
                        matched = k
                        break
            if matched and matched not in seen:
                preferred.append(matched)
                seen.add(matched)
        for k in order:
            if k not in seen:
                preferred.append(k)
        order = preferred

    strips: list[str] = []
    for eid, name in order:
        parts = by_key[(eid, name)]
        if not parts:
            continue
        target_reps = 10
        if exercises:
            for ex in exercises:
                if eid is not None and getattr(ex, "id", None) == eid:
                    target_reps = int(getattr(ex, "target_reps_min", None) or 10)
                    break
        std = await get_standard(session, name)
        after = evaluate_level(
            exercise_name=name,
            std=std,
            parts=parts,
            body_weight=user.body_weight,
            sex=user.sex,
            target_reps=target_reps,
        )
        before_parts = await best_parts_before_session(
            session, user.id, name, exclude_session_id=ws.id
        )
        before = None
        if before_parts:
            before = evaluate_level(
                exercise_name=name,
                std=std,
                parts=before_parts,
                body_weight=user.body_weight,
                sex=user.sex,
                target_reps=target_reps,
            )
        strip = format_level_strip(
            before,
            after,
            name=name,
            exercise_id=eid,
            std=std,
            sex=user.sex,
        )
        if strip.get("html"):
            strips.append(str(strip["html"]))
    return strips



async def evaluate_logged_exercise(
    session: AsyncSession,
    user: User,
    *,
    exercise_name: str,
    parts: Sequence[dict],
    target_reps: int = 10,
) -> LevelResult:
    std = await get_standard(session, exercise_name)
    return evaluate_level(
        exercise_name=exercise_name,
        std=std,
        parts=parts,
        body_weight=user.body_weight,
        sex=user.sex,
        target_reps=target_reps,
    )


async def list_standards(session: AsyncSession) -> list[ExerciseStrengthStandard]:
    result = await session.execute(
        select(ExerciseStrengthStandard).order_by(ExerciseStrengthStandard.name.asc())
    )
    return list(result.scalars().all())


async def profile_progress_lines(session: AsyncSession, user: User) -> str:
    """Build readable progress from latest finished sets per exercise name."""
    result = await session.execute(
        select(WorkoutSession)
        .where(
            WorkoutSession.user_id == user.id,
            WorkoutSession.status == SessionStatus.finished,
        )
        .options(selectinload(WorkoutSession.sets))
        .order_by(WorkoutSession.session_date.desc(), WorkoutSession.id.desc())
        .limit(40)
    )
    sessions = list(result.scalars().all())

    by_name: dict[str, list[dict]] = {}
    for ws in sessions:
        for s in ws.sets:
            key = s.exercise_name or "?"
            if key in by_name and len(by_name[key]) >= 12:
                continue
            by_name.setdefault(key, []).append(
                {"weight": s.weight, "reps": s.reps, "set_number": s.set_number}
            )

    if not by_name:
        return (
            "Пока нет завершённых тренировок — прогресс появится после "
            "«Закончить тренировку»."
        )

    streak_header = ""
    try:
        from app.services.streaks import (
            attendance_streak,
            streak_line,
            week_attendance_count,
        )

        streak = await attendance_streak(
            session, user_id=user.id, crew_id=user.active_crew_id
        )
        logged_w, expected_w = await week_attendance_count(
            session, user_id=user.id, crew_id=user.active_crew_id
        )
        s_line = streak_line(streak)
        bits = []
        if s_line:
            bits.append(s_line)
        if expected_w:
            bits.append(f"Неделя: {logged_w}/{expected_w} по графику")
        if bits:
            streak_header = " · ".join(bits)
    except Exception:
        pass

    counts = {label: 0 for label in LEVEL_LABELS}
    counts[BELOW_LABEL] = 0
    counts["нет шкалы"] = 0
    # (level_rank, progress_pct, section, name_key, block_lines)
    cards: list[tuple[int, int, str, str, list[str]]] = []
    sex = user.sex or "male"
    sex_key = "female" if sex == "female" else "male"

    for name in sorted(by_name.keys(), key=lambda s: s.lower()):
        parts = by_name[name]
        std = await get_standard(session, name)
        res = evaluate_level(
            exercise_name=name,
            std=std,
            parts=parts,
            body_weight=user.body_weight,
            sex=sex,
            target_reps=10,
        )
        if res.missing_standard:
            counts["нет шкалы"] += 1
            cards.append(
                (
                    -2,
                    0,
                    "нет шкалы",
                    name.lower(),
                    [f"❔ <b>{ui.esc(name)}</b>\n<code>нет шкалы</code>"],
                )
            )
            continue
        if res.missing_bw:
            cards.append(
                (
                    -1,
                    0,
                    "нет BW",
                    name.lower(),
                    [f"⚖️ <b>{ui.esc(name)}</b>\n<code>укажи вес тела</code>"],
                )
            )
            continue

        key = res.level_label if res.level_label in counts else BELOW_LABEL
        counts[key] = counts.get(key, 0) + 1
        rank = res.level_index if res.level_index is not None else -1
        badge = format_level_badge(res.level_index, res.level_label)

        if res.mode == "reps":
            detail = f"<code>{res.value:g}</code> эфф. повт."
        else:
            detail = f"<code>{res.value:.2f}</code>×BW"

        block = [f"{level_emoji(res.level_index, label=res.level_label)} <b>{ui.esc(name)}</b>"]
        block.append(f"{badge} · {detail}")

        thresholds = thresholds_for(std, sex_key) if std else []
        frac = progress_to_next(res.value, res.level_index, thresholds)
        pct = int(round(frac * 100))
        bar = progress_bar(frac)

        if res.next_label and res.next_threshold is not None:
            nxt_emoji = level_emoji(
                (res.level_index + 1) if res.level_index is not None else 0,
                label=res.next_label,
            )
            if res.mode == "reps":
                goal = f"от {res.next_threshold:g}"
            else:
                ww = f"{res.next_work_weight:g}" if res.next_work_weight else "?"
                goal = f"≈{ww} кг×10"
            block.append(
                f"<code>{bar}</code> {pct}% → {nxt_emoji} {ui.esc(res.next_label)} {goal}"
            )
        elif res.level_index == NUM_LEVELS - 1:
            block.append(f"<code>{progress_bar(1.0)}</code> вершина шкалы")
            pct = 100

        cards.append((rank, pct, res.level_label, name.lower(), block))

    # Coolest first: higher level, then closer to next rank
    cards.sort(key=lambda c: (-c[0], -c[1], c[3]))

    summary_parts = []
    for i in range(NUM_LEVELS - 1, -1, -1):
        lab = LEVEL_LABELS[i]
        n = counts.get(lab, 0)
        if n:
            summary_parts.append(f"{LEVEL_EMOJIS[i]}{lab} ×{n}")
    if counts.get(BELOW_LABEL):
        summary_parts.append(f"{BELOW_EMOJI}{BELOW_LABEL} ×{counts[BELOW_LABEL]}")
    if counts.get("нет шкалы"):
        summary_parts.append(f"❔нет шкалы ×{counts['нет шкалы']}")
    summary = "  ·  ".join(summary_parts) if summary_parts else "нет данных"

    header = [
        "⚔️ <b>Прогресс по силе</b>",
        f"Пол шкалы: <b>{'Ж' if sex == 'female' else 'М'}</b> · упражнений: <b>{len(by_name)}</b>",
    ]
    if streak_header:
        header.append(streak_header)
    header.extend(
        [
            "",
            "📈 <b>Лестница</b> <i>(снизу вверх по крутости)</i>",
            " → ".join(f"{LEVEL_EMOJIS[i]}{lab}" for i, lab in enumerate(LEVEL_LABELS)),
            "",
            f"📊 {summary}",
            "",
        ]
    )

    body: list[str] = []
    last_section: str | None = None
    for rank, _pct, section, _name, block in cards:
        if section != last_section:
            if body:
                body.append("")
            em = level_emoji(rank if rank >= 0 else None, label=section)
            body.append(f"{em} <b>{ui.esc(section)}</b>")
            last_section = section
        body.extend(block)
        body.append("")

    while body and body[-1] == "":
        body.pop()
    return "\n".join(header + body)


# --- Group ranks (leaderboard) ---

RANKS_EX_PAGE = 6
RANKS_TITLES_PAGE = 5
BOETS_INDEX = 3  # Боец


@dataclass
class AthleteLevels:
    user_id: int
    code: str
    name: str
    sex: str
    body_weight: float
    by_exercise: dict[str, LevelResult]  # exercise display name -> result
    abs_e1rm: dict[str, float]  # exercise -> e1RM kg (0 if bodyweight-only)


def _sets_by_exercise(sessions: list[WorkoutSession]) -> dict[str, list[dict]]:
    by_name: dict[str, list[dict]] = {}
    for ws in sessions:
        for s in ws.sets:
            key = s.exercise_name or "?"
            if key in by_name and len(by_name[key]) >= 12:
                continue
            by_name.setdefault(key, []).append(
                {"weight": s.weight, "reps": s.reps, "set_number": s.set_number}
            )
    return by_name


async def collect_athlete_levels(
    session: AsyncSession,
    *,
    crew_id: int | None = None,
    user_ids: set[int] | None = None,
) -> list[AthleteLevels]:
    """Onboarded users with BW + finished sets → per-exercise LevelResult.

    If crew_id given, only crew members. If user_ids given, intersect.
    """
    from app.services.crew import crew_member_user_ids

    q = select(User).where(
        User.onboarding_done.is_(True),
        User.body_weight.is_not(None),
        User.body_weight > 0,
    )
    users = list((await session.execute(q)).scalars().all())
    if crew_id is not None:
        allowed = await crew_member_user_ids(session, crew_id)
        users = [u for u in users if u.id in allowed]
    if user_ids is not None:
        users = [u for u in users if u.id in user_ids]
    out: list[AthleteLevels] = []
    for u in users:
        result = await session.execute(
            select(WorkoutSession)
            .where(
                WorkoutSession.user_id == u.id,
                WorkoutSession.status == SessionStatus.finished,
            )
            .options(selectinload(WorkoutSession.sets))
            .order_by(WorkoutSession.session_date.desc(), WorkoutSession.id.desc())
            .limit(40)
        )
        sessions = list(result.scalars().all())
        by_name = _sets_by_exercise(sessions)
        if not by_name:
            continue
        sex = u.sex or "male"
        levels: dict[str, LevelResult] = {}
        abs_map: dict[str, float] = {}
        for name, parts in by_name.items():
            std = await get_standard(session, name)
            res = evaluate_level(
                exercise_name=name,
                std=std,
                parts=parts,
                body_weight=u.body_weight,
                sex=sex,
                target_reps=10,
            )
            if res.missing_standard or res.missing_bw:
                continue
            levels[name] = res
            _w, _r, e1 = best_set_from_parts(parts)
            if e1 > 0 and _w > 0:
                abs_map[name] = float(e1)
        if not levels:
            continue
        out.append(
            AthleteLevels(
                user_id=u.id,
                code=u.short_code,
                name=u.display_name,
                sex=sex,
                body_weight=float(u.body_weight or 0),
                by_exercise=levels,
                abs_e1rm=abs_map,
            )
        )
    return out


def _score_athlete(athlete: AthleteLevels, std_by_key: dict[str, ExerciseStrengthStandard]) -> float:
    total = 0.0
    sex_key = "female" if athlete.sex == "female" else "male"
    for name, res in athlete.by_exercise.items():
        if res.level_index is None:
            continue
        std = std_by_key.get(resolve_key(name))
        frac = 0.0
        if std:
            th = thresholds_for(std, sex_key)
            frac = progress_to_next(res.value, res.level_index, th)
        total += float(res.level_index + 1) + frac
    return total


def _abs_total(athlete: AthleteLevels) -> float:
    return float(sum(athlete.abs_e1rm.values()))


async def load_std_map(session: AsyncSession) -> dict[str, ExerciseStrengthStandard]:
    rows = await list_standards(session)
    return {r.name_key: r for r in rows}


def format_ranks_overall(
    athletes: list[AthleteLevels],
    *,
    viewer_id: int,
    std_map: dict[str, ExerciseStrengthStandard],
) -> str:
    if not athletes:
        return "⚔️ <b>Рейтинг · ×BW</b>\n\nПока некого сравнивать — нужны логи и вес тела."

    scored = [
        (a, _score_athlete(a, std_map))
        for a in athletes
    ]
    scored.sort(key=lambda t: (-t[1], t[0].code))

    fighter_plus = 0
    for a, _ in scored:
        for res in a.by_exercise.values():
            if res.level_index is not None and res.level_index >= BOETS_INDEX:
                fighter_plus += 1

    # Kings: max level per exercise (ties share)
    kings: dict[int, int] = {a.user_id: 0 for a, _ in scored}
    all_ex = sorted({n for a, _ in scored for n in a.by_exercise}, key=str.lower)
    for ex in all_ex:
        best_idx = -1
        holders: list[int] = []
        for a, _ in scored:
            res = a.by_exercise.get(ex)
            if not res or res.level_index is None:
                continue
            if res.level_index > best_idx:
                best_idx = res.level_index
                holders = [a.user_id]
            elif res.level_index == best_idx:
                holders.append(a.user_id)
        for uid in holders:
            kings[uid] = kings.get(uid, 0) + 1

    kings_sorted = sorted(
        ((uid, n) for uid, n in kings.items() if n > 0),
        key=lambda t: (-t[1], t[0]),
    )
    name_by_id = {a.user_id: (a.name or a.code) for a, _ in scored}
    kings_line = " · ".join(
        f"<b>{ui.esc(name_by_id.get(uid, '?'))}</b> ×{n}" for uid, n in kings_sorted[:8]
    )

    # Dominant badge per athlete (highest level they hold)
    def _top_badge(a: AthleteLevels) -> str:
        best = max(
            (r.level_index for r in a.by_exercise.values() if r.level_index is not None),
            default=None,
        )
        if best is None:
            return BELOW_EMOJI
        return LEVEL_EMOJIS[best]

    lines = [
        "⚔️ <b>Рейтинг · ×BW</b>",
        f"Участников: <b>{len(scored)}</b> · званий Боец+: <b>{fighter_plus}</b>",
        "",
        "🏆 <b>Общий топ</b>",
    ]
    for i, (a, pts) in enumerate(scored, 1):
        you = "  <i>«ты»</i>" if a.user_id == viewer_id else ""
        lines.append(
            f"{i}. {_top_badge(a)} <b>{ui.esc(a.name or a.code)}</b> — "
            f"<code>{pts:.1f}</code> оч.{you}"
        )

    lines.append("")
    lines.append("👑 <b>Короли</b> <i>(сколько раз №1 по уровню)</i>")
    lines.append(kings_line or "—")
    lines.append("")
    lines.append(
        "<i>Очки — сумма уровней по упражнениям. "
        "Сила относительно своего веса.</i>"
    )
    return "\n".join(lines)


def format_ranks_absolute(
    athletes: list[AthleteLevels],
    *,
    viewer_id: int,
) -> str:
    """Absolute e1RM ranking — same layout as ×BW overall (top + kings, no pages)."""
    if not athletes:
        return "🏋️ <b>Рейтинг · абсолют</b>\n\nПока некого сравнивать."

    scored = [(a, _abs_total(a)) for a in athletes]
    scored.sort(key=lambda t: (-t[1], t[0].code))

    # Absolute kings: max e1RM per exercise
    kings: dict[int, int] = {a.user_id: 0 for a, _ in scored}
    all_ex = sorted(
        {n for a, _ in scored for n in a.abs_e1rm},
        key=str.lower,
    )
    for ex in all_ex:
        best_v = -1.0
        holders: list[int] = []
        for a, _ in scored:
            v = a.abs_e1rm.get(ex)
            if v is None:
                continue
            if v > best_v + 1e-9:
                best_v = v
                holders = [a.user_id]
            elif abs(v - best_v) <= 1e-9:
                holders.append(a.user_id)
        for uid in holders:
            kings[uid] = kings.get(uid, 0) + 1

    kings_sorted = sorted(
        ((uid, n) for uid, n in kings.items() if n > 0),
        key=lambda t: (-t[1], t[0]),
    )
    name_by_id = {a.user_id: (a.name or a.code) for a, _ in scored}
    kings_line = " · ".join(
        f"<b>{ui.esc(name_by_id.get(uid, '?'))}</b> ×{n}" for uid, n in kings_sorted[:8]
    )

    def _top_badge(a: AthleteLevels) -> str:
        best = max(
            (r.level_index for r in a.by_exercise.values() if r.level_index is not None),
            default=None,
        )
        if best is None:
            return BELOW_EMOJI
        return LEVEL_EMOJIS[best]

    lines = [
        "🏋️ <b>Рейтинг · абсолют</b>",
        f"Участников: <b>{len(scored)}</b> · сила в кг",
        "",
        "🏆 <b>Общий топ</b>",
    ]
    for i, (a, total) in enumerate(scored, 1):
        you = "  <i>«ты»</i>" if a.user_id == viewer_id else ""
        lines.append(
            f"{i}. {_top_badge(a)} <b>{ui.esc(a.name or a.code)}</b> — "
            f"<code>{total:.0f}</code> кг{you}"
        )

    lines.append("")
    lines.append("👑 <b>Короли</b> <i>(сколько раз №1 по кг)</i>")
    lines.append(kings_line or "—")
    lines.append("")
    lines.append(
        "<i>Сумма расчётных максимумов по упражнениям с весом. "
        "Без деления на вес тела.</i>"
    )
    return "\n".join(lines)


def format_ranks_by_exercise(
    athletes: list[AthleteLevels],
    *,
    viewer_id: int,
    page: int = 0,
    per_page: int = RANKS_EX_PAGE,
) -> tuple[str, int]:
    """Returns (html, total_pages)."""
    # Score exercises by max level among group (coolest first), then name
    all_ex = list({n for a in athletes for n in a.by_exercise})

    def ex_cool(name: str) -> tuple[int, float, str]:
        best_i = -1
        best_v = 0.0
        for a in athletes:
            res = a.by_exercise.get(name)
            if not res or res.level_index is None:
                continue
            if res.level_index > best_i or (
                res.level_index == best_i and res.value > best_v
            ):
                best_i = res.level_index
                best_v = res.value
        return (best_i, best_v, name.lower())

    all_ex.sort(key=lambda n: (-ex_cool(n)[0], -ex_cool(n)[1], n.lower()))
    total = len(all_ex)
    pages = max(1, (total + per_page - 1) // per_page) if total else 1
    page = max(0, min(page, pages - 1))
    chunk = all_ex[page * per_page : (page + 1) * per_page]

    lines = [
        "⚔️ <b>Рейтинг · по упражнениям</b>",
        f"Стр. <b>{page + 1}</b>/{pages}",
        "",
    ]
    if not chunk:
        lines.append("<i>Нет данных.</i>")
        return "\n".join(lines), pages

    for ex in chunk:
        rows: list[tuple[int, float, AthleteLevels, LevelResult]] = []
        for a in athletes:
            res = a.by_exercise.get(ex)
            if not res or res.level_index is None:
                # include below scale with -1
                if res and not res.missing_standard:
                    rows.append((-1, res.value, a, res))
                continue
            rows.append((res.level_index, res.value, a, res))
        rows.sort(key=lambda t: (-t[0], -t[1], t[2].code))

        lines.append(f"📌 <b>{ui.esc(ex)}</b>")
        show = rows[:4]
        viewer_place = next(
            (i for i, t in enumerate(rows, 1) if t[2].user_id == viewer_id), None
        )
        for place, (idx, _v, a, res) in enumerate(show, 1):
            you = " <i>«ты»</i>" if a.user_id == viewer_id else ""
            if res.mode == "reps":
                detail = f"{res.value:g} повт."
            else:
                detail = f"{res.value:.2f}×BW"
            lines.append(
                f"{place}. {level_emoji(res.level_index, label=res.level_label)} "
                f"<b>{ui.esc(a.name or a.code)}</b> {ui.esc(res.level_label)} "
                f"<code>{detail}</code>{you}"
            )
        if viewer_place and viewer_place > 4:
            t = rows[viewer_place - 1]
            res = t[3]
            detail = (
                f"{res.value:g} повт."
                if res.mode == "reps"
                else f"{res.value:.2f}×BW"
            )
            lines.append(
                f"… {viewer_place}. {level_emoji(res.level_index, label=res.level_label)} "
                f"<b>{ui.esc(t[2].name or t[2].code)}</b> <code>{detail}</code> <i>«ты»</i>"
            )
        lines.append("")

    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines), pages


def format_ranks_titles(
    athletes: list[AthleteLevels],
    *,
    viewer_id: int,
    page: int = 0,
    per_page: int = RANKS_TITLES_PAGE,
) -> tuple[str, int]:
    all_ex = list({n for a in athletes for n in a.by_exercise})

    def cool(name: str) -> tuple[int, int, str]:
        best = -1
        fighters = 0
        for a in athletes:
            res = a.by_exercise.get(name)
            if not res or res.level_index is None:
                continue
            best = max(best, res.level_index)
            if res.level_index >= BOETS_INDEX:
                fighters += 1
        return (fighters, best, name.lower())

    # Exercises with Боец+ first, then by max level
    all_ex.sort(key=lambda n: (-cool(n)[0], -cool(n)[1], n.lower()))
    total = len(all_ex)
    pages = max(1, (total + per_page - 1) // per_page) if total else 1
    page = max(0, min(page, pages - 1))
    chunk = all_ex[page * per_page : (page + 1) * per_page]

    lines = [
        "⚔️ <b>Рейтинг · звания</b>",
        f"Стр. <b>{page + 1}</b>/{pages}",
        "",
    ]
    if not chunk:
        lines.append("<i>Нет данных.</i>")
        return "\n".join(lines), pages

    for ex in chunk:
        rows: list[tuple[int, float, AthleteLevels, LevelResult]] = []
        for a in athletes:
            res = a.by_exercise.get(ex)
            if not res:
                continue
            idx = res.level_index if res.level_index is not None else -1
            rows.append((idx, res.value, a, res))
        rows.sort(key=lambda t: (-t[0], -t[1], t[2].code))

        lines.append(f"📌 <b>{ui.esc(ex)}</b>")
        bits: list[str] = []
        for idx, _v, a, res in rows:
            you = "*" if a.user_id == viewer_id else ""
            bits.append(
                f"{level_emoji(res.level_index, label=res.level_label)}"
                f"<b>{ui.esc(a.name or a.code)}</b>{you} {ui.esc(res.level_label)}"
            )
        lines.append(" · ".join(bits) if bits else "—")
        lines.append("")

    while lines and lines[-1] == "":
        lines.pop()
    lines.append("")
    lines.append("<i>* — ты</i>")
    return "\n".join(lines), pages

