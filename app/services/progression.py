from __future__ import annotations

from app.db.models import Difficulty, TemplateExercise, TrainingPhase, UserExerciseState


DIFFICULTY_LABELS = {
    Difficulty.easy: "легко",
    Difficulty.normal: "норм",
    Difficulty.hard: "тяжело",
    Difficulty.failure: "отказ",
}

PHASE_LABELS = {
    TrainingPhase.honeymoon: "медовый месяц",
    TrainingPhase.intermediate: "средний уровень",
    TrainingPhase.plateau: "плато",
}


def phase_from_experience(months: int) -> TrainingPhase:
    """Honeymoon ≈ first 6 months — weights climb fast, then slow down."""
    if months < 6:
        return TrainingPhase.honeymoon
    if months <= 18:
        return TrainingPhase.intermediate
    return TrainingPhase.plateau


def suggest_next_weight(
    *,
    phase: TrainingPhase,
    exercise: TemplateExercise,
    weight: float,
    reps: int,
    sets_count: int,
    difficulty: Difficulty,
    state: UserExerciseState | None,
) -> tuple[float, str]:
    """Return (suggested_weight, explanation)."""
    if is_timed(exercise):
        return 0.0, "на время — прогресс по секундам"
    if is_bodyweight(exercise):
        return 0.0, "свой вес — прогресс по повторам"

    step = exercise.weight_step or 2.5
    target_sets = exercise.target_sets
    reps_min = exercise.target_reps_min
    reps_max = exercise.target_reps_max
    plan_hit = sets_count >= target_sets and reps >= reps_min

    if difficulty in (Difficulty.hard, Difficulty.failure):
        streak = ((state.hard_streak or 0) + 1) if state else 1
        note = "вес оставляем"
        if streak >= 2:
            note = "два раза тяжело подряд — застрял, вес не трогаем"
        return weight, note

    if phase == TrainingPhase.honeymoon:
        if plan_hit and difficulty in (Difficulty.easy, Difficulty.normal):
            bump = step * 2 if difficulty == Difficulty.easy and reps >= reps_max else step
            return weight + bump, f"медовый месяц -> +{bump:g} кг"
        return weight, "план не добрали — вес тот же"

    if phase == TrainingPhase.plateau:
        if difficulty == Difficulty.easy and reps >= reps_max and sets_count >= target_sets:
            return weight + step, f"плато: верх повторов -> +{step:g} кг"
        if plan_hit and difficulty == Difficulty.easy:
            return weight, "плато: держим вес, цель — больше повторов"
        return weight, "плато: вес без изменений"

    # intermediate
    if plan_hit and difficulty == Difficulty.easy and reps >= reps_max:
        return weight + step, f"+{step:g} кг на следующий раз"
    if plan_hit and difficulty == Difficulty.normal:
        return weight, "норм — вес тот же, можно добавить повторы"
    return weight, "вес без изменений"


def is_timed(exercise) -> bool:
    return bool(getattr(exercise, "timed", False))


def is_bodyweight(exercise) -> bool:
    if is_timed(exercise):
        return False
    return bool(getattr(exercise, "bodyweight", False))


def format_clock(seconds: int) -> str:
    """Running clock: 0:05, 1:30, 1:02:03."""
    seconds = max(0, int(seconds))
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{sec:02d}"
    return f"{minutes}:{sec:02d}"


def format_duration(seconds: int) -> str:
    """Logged hold: «45 с» up to a minute, then «1:30»."""
    seconds = max(0, int(seconds))
    if seconds <= 60:
        return f"{seconds} с"
    return format_clock(seconds)


def duration_of(obj) -> int | None:
    """Positive duration_sec from a SessionSet or a logged-part dict."""
    if obj is None:
        return None
    raw = obj.get("duration_sec") if isinstance(obj, dict) else getattr(obj, "duration_sec", None)
    if raw is None:
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def suggest_next_duration(
    *,
    exercise,
    last_duration: int | None,
    difficulty: Difficulty | None,
    sets_count: int = 0,
) -> tuple[int, str]:
    """Next hold in seconds. Targets on the exercise are seconds, not reps."""
    lo = int(getattr(exercise, "target_reps_min", None) or 30)
    hi = int(getattr(exercise, "target_reps_max", None) or max(lo, 60))
    target_sets = int(getattr(exercise, "target_sets", None) or 3)
    base = int(last_duration) if last_duration and int(last_duration) > 0 else lo
    plan_hit = sets_count >= target_sets and base >= lo
    if difficulty in (Difficulty.hard, Difficulty.failure):
        return base, "тяжело — ту же длительность"
    if difficulty == Difficulty.easy and plan_hit and base >= hi:
        nxt = base + 5
        return nxt, f"легко на верхней границе → {format_duration(nxt)}"
    if base < lo:
        return lo, f"ниже цели — {format_duration(lo)}"
    return base, "та же длительность"


def format_block(
    reps: int,
    weight: float,
    sets_count: int,
    *,
    duration_sec: int | None = None,
) -> str:
    if duration_sec is not None and int(duration_sec) > 0:
        label = format_duration(int(duration_sec))
        if sets_count > 1:
            return f"{label}×{sets_count}"
        return label
    if weight <= 0:
        if reps <= 0:
            return f"отказ×{sets_count}"
        return f"{reps}×{sets_count}"
    return f"{weight:g}×{reps}×{sets_count}"


def format_segment(reps: int, weight: float, *, duration_sec: int | None = None) -> str:
    if duration_sec is not None and int(duration_sec) > 0:
        return format_duration(int(duration_sec))
    if reps <= 0:
        return f"{weight:g}×отказ" if weight > 0 else "отказ"
    if weight <= 0:
        return f"{reps}"
    return f"{weight:g}×{reps}"


def _segment_from(obj) -> str:
    if isinstance(obj, dict):
        return format_segment(
            int(obj.get("reps") or 0),
            float(obj.get("weight") or 0),
            duration_sec=duration_of(obj),
        )
    return format_segment(
        int(getattr(obj, "reps", 0) or 0),
        float(getattr(obj, "weight", 0) or 0),
        duration_sec=duration_of(obj),
    )


def format_logged_parts(parts: list[dict]) -> str:
    from collections import defaultdict

    by_set: dict[int, list[str]] = defaultdict(list)
    for part in sorted(parts, key=lambda p: (int(p["set_number"]), int(p["drop_index"]))):
        by_set[int(part["set_number"])].append(_segment_from(part))
    return ", ".join("+".join(segs) for _, segs in sorted(by_set.items()))


def format_session_exercise(sets: list) -> str:
    """One exercise worth of SessionSet rows -> recap string."""
    if not sets:
        return ""
    numbered = [s for s in sets if (getattr(s, "set_number", 0) or 0) > 0]
    if not numbered:
        if len(sets) == 1:
            s = sets[0]
            return format_block(
                int(getattr(s, "reps", 0) or 0),
                float(getattr(s, "weight", 0) or 0),
                int(getattr(s, "sets_count", 1) or 1),
                duration_sec=duration_of(s),
            )
        return ", ".join(_segment_from(s) for s in sets)

    from collections import defaultdict

    by_set: dict[int, list] = defaultdict(list)
    for s in numbered:
        by_set[s.set_number].append(s)
    chunks = []
    for num in sorted(by_set):
        segs = sorted(by_set[num], key=lambda x: getattr(x, "drop_index", 0) or 0)
        chunks.append("+".join(_segment_from(s) for s in segs))
    return ", ".join(chunks)
