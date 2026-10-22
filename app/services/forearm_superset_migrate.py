"""One-shot: split «Суперсет предплечья» into reverse + straight grip exercises."""

from __future__ import annotations

import json
import logging
from collections import defaultdict

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    AppSetting,
    ExerciseArchive,
    SessionSet,
    TemplateExercise,
    UserExerciseState,
    UserExerciseWeekPlan,
    WorkoutSession,
    WorkoutTemplate,
)
from app.services.archive import name_key, upsert_archive
from app.services.exercise_state import rebuild_user_exercise_states

logger = logging.getLogger("gymflex.forearm")

SETTING_FLAG = "forearm_superset_split_v1"

OLD_NAME = "Суперсет предплечья"
REVERSE_NAME = "Предплечья обратный хват"
STRAIGHT_NAME = "Предплечья прямой хват"

REVERSE_MACHINE = "сгибание штанги запястьям на скамейке — обратный хват"
STRAIGHT_MACHINE = "сгибание штанги запястьям на скамейке — прямой хват"

# Pattern B fixed grip weights
REVERSE_KG_B = 15.0
STRAIGHT_KG = 10.0

FOREARM_PAIR_HINT = "суперсет: подход → сразу партнёр → отдых"
FOREARM_PAIR_KEY = "forearm_grip"
PAIR_KEY_FLAG = "forearm_pair_key_v1"

FOREARM_PAIR_NAMES = (REVERSE_NAME, STRAIGHT_NAME)


def is_reverse_forearm(name: str) -> bool:
    return name_key(name) == name_key(REVERSE_NAME)


def is_straight_forearm(name: str) -> bool:
    return name_key(name) == name_key(STRAIGHT_NAME)


def _classify(rows: list[SessionSet]) -> str:
    """A = alternating reverse/straight (straight @ 10kg); B = combine; C = reverse-only."""
    if not rows:
        return "C"
    weights = [float(r.weight) for r in rows]
    reps = [int(r.reps) for r in rows]
    if len(set(weights)) == 1 and max(reps) >= 50:
        return "B"
    i = 0
    pairs = 0
    while i < len(rows):
        if i + 1 >= len(rows):
            break
        a, b = rows[i], rows[i + 1]
        if float(b.weight) == STRAIGHT_KG and float(a.weight) != STRAIGHT_KG:
            pairs += 1
            i += 2
            continue
        return "C"
    return "A" if pairs >= 1 else "C"


def _recalc_volume(row: SessionSet) -> None:
    row.volume = float(row.reps) * float(row.weight) * int(row.sets_count or 1)


def _assign_ex(row: SessionSet, ex: TemplateExercise, set_number: int) -> None:
    row.exercise_id = ex.id
    row.exercise_name = ex.name
    row.set_number = set_number
    _recalc_volume(row)


def _split_reps(n: int) -> tuple[int, int]:
    half = int(n) // 2
    return half, int(n) - half


def _clone_set(src: SessionSet, **overrides) -> SessionSet:
    data = {
        "session_id": src.session_id,
        "exercise_id": src.exercise_id,
        "exercise_name": src.exercise_name,
        "reps": src.reps,
        "weight": src.weight,
        "sets_count": src.sets_count,
        "difficulty": src.difficulty,
        "volume": src.volume,
        "set_number": src.set_number,
        "drop_index": src.drop_index,
        "rpe_1_10": src.rpe_1_10,
        "planned_kg": src.planned_kg,
        "planned_reps": src.planned_reps,
        "planned_rpe": src.planned_rpe,
        "plan_source": src.plan_source,
    }
    data.update(overrides)
    return SessionSet(**data)


def _straight_sets_json(raw: str) -> str:
    try:
        items = json.loads(raw or "[]")
    except json.JSONDecodeError:
        items = []
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        row = dict(it)
        row["kg"] = STRAIGHT_KG
        out.append(row)
    return json.dumps(out, ensure_ascii=False)


async def _replace_template_exercise(
    session: AsyncSession,
    old: TemplateExercise,
) -> tuple[TemplateExercise, TemplateExercise]:
    siblings = list(
        (
            await session.execute(
                select(TemplateExercise)
                .where(TemplateExercise.template_id == old.template_id)
                .order_by(TemplateExercise.position, TemplateExercise.id)
            )
        )
        .scalars()
        .all()
    )
    for sib in siblings:
        if sib.id != old.id and sib.position > old.position:
            sib.position += 1

    reverse = TemplateExercise(
        template_id=old.template_id,
        name=REVERSE_NAME,
        machine_name=REVERSE_MACHINE,
        superset_pair_key=FOREARM_PAIR_KEY,
        position=old.position,
        target_sets=old.target_sets,
        target_reps_min=old.target_reps_min,
        target_reps_max=old.target_reps_max,
        weight_step=old.weight_step,
    )
    straight = TemplateExercise(
        template_id=old.template_id,
        name=STRAIGHT_NAME,
        machine_name=STRAIGHT_MACHINE,
        superset_pair_key=FOREARM_PAIR_KEY,
        position=old.position + 1,
        target_sets=old.target_sets,
        target_reps_min=old.target_reps_min,
        target_reps_max=old.target_reps_max,
        weight_step=old.weight_step,
    )
    session.add(reverse)
    session.add(straight)
    await session.flush()

    plans = list(
        (
            await session.execute(
                select(UserExerciseWeekPlan).where(
                    UserExerciseWeekPlan.exercise_id == old.id
                )
            )
        )
        .scalars()
        .all()
    )
    for plan in plans:
        old_ex_id = plan.exercise_id
        plan.exercise_id = reverse.id
        session.add(
            UserExerciseWeekPlan(
                user_id=plan.user_id,
                exercise_id=straight.id,
                week_start=plan.week_start,
                advice=plan.advice,
                sets_json=_straight_sets_json(plan.sets_json),
                usage_log_id=plan.usage_log_id,
            )
        )
        logger.info(
            "Week plan #%s: exercise %s → reverse #%s + straight #%s",
            plan.id,
            old_ex_id,
            reverse.id,
            straight.id,
        )

    return reverse, straight


def _apply_pattern_a(
    rows: list[SessionSet],
    reverse: TemplateExercise,
    straight: TemplateExercise,
) -> list[str]:
    log: list[str] = []
    rev_n = 0
    st_n = 0
    i = 0
    while i < len(rows):
        if (
            i + 1 < len(rows)
            and float(rows[i + 1].weight) == STRAIGHT_KG
            and float(rows[i].weight) != STRAIGHT_KG
        ):
            a, b = rows[i], rows[i + 1]
            rev_n += 1
            st_n += 1
            _assign_ex(a, reverse, rev_n)
            _assign_ex(b, straight, st_n)
            log.append(
                f"A pair: rev#{rev_n} {a.weight}×{a.reps} + st#{st_n} {b.weight}×{b.reps}"
            )
            i += 2
            continue
        rev_n += 1
        a = rows[i]
        _assign_ex(a, reverse, rev_n)
        log.append(f"A tail: rev#{rev_n} {a.weight}×{a.reps}")
        i += 1
    return log


def _apply_pattern_b(
    session: AsyncSession,
    rows: list[SessionSet],
    reverse: TemplateExercise,
    straight: TemplateExercise,
) -> list[str]:
    log: list[str] = []
    for idx, row in enumerate(rows, start=1):
        rev_reps, st_reps = _split_reps(int(row.reps))
        row.weight = REVERSE_KG_B
        row.reps = rev_reps
        _assign_ex(row, reverse, idx)
        st = _clone_set(
            row,
            exercise_id=straight.id,
            exercise_name=straight.name,
            weight=STRAIGHT_KG,
            reps=st_reps,
            set_number=idx,
            drop_index=0,
        )
        _recalc_volume(st)
        session.add(st)
        log.append(
            f"B split → rev#{idx} {REVERSE_KG_B}×{rev_reps} + st#{idx} {STRAIGHT_KG}×{st_reps}"
        )
    return log


def _apply_pattern_c(
    rows: list[SessionSet],
    reverse: TemplateExercise,
) -> list[str]:
    log: list[str] = []
    for idx, row in enumerate(rows, start=1):
        _assign_ex(row, reverse, idx)
        log.append(f"C reverse-only #{idx} {row.weight}×{row.reps}")
    return log


async def migrate_forearm_superset_split(session: AsyncSession) -> int:
    """Replace old forearm superset template rows and rewrite historical sets.

    Returns number of SessionSet rows touched (updates + inserts).
    """
    row = await session.get(AppSetting, SETTING_FLAG)
    if row is not None:
        return 0

    old_exs = list(
        (
            await session.execute(
                select(TemplateExercise).where(
                    TemplateExercise.name == OLD_NAME
                )
            )
        )
        .scalars()
        .all()
    )
    # Also match by normalized name in case of whitespace drift
    if not old_exs:
        all_ex = list((await session.execute(select(TemplateExercise))).scalars().all())
        old_exs = [e for e in all_ex if name_key(e.name) == name_key(OLD_NAME)]

    pairs_by_template: dict[int, tuple[TemplateExercise, TemplateExercise]] = {}
    old_ids: list[int] = []

    # Prefer creating pairs starting from «День спины»
    def _tpl_sort_key(ex: TemplateExercise) -> tuple[int, int]:
        return (0 if ex.template_id == 2 else 1, ex.template_id)

    for old in sorted(old_exs, key=_tpl_sort_key):
        old_ids.append(old.id)
        reverse, straight = await _replace_template_exercise(session, old)
        pairs_by_template[old.template_id] = (reverse, straight)
        logger.info(
            "Template %s: %s (#%s) → %s (#%s) + %s (#%s)",
            old.template_id,
            OLD_NAME,
            old.id,
            REVERSE_NAME,
            reverse.id,
            STRAIGHT_NAME,
            straight.id,
        )

    if not pairs_by_template:
        # Still create pair on День спины if somehow missing but sets exist
        back = (
            await session.execute(
                select(WorkoutTemplate).where(WorkoutTemplate.name == "День спины")
            )
        ).scalar_one_or_none()
        if back is not None:
            last = (
                await session.execute(
                    select(TemplateExercise)
                    .where(TemplateExercise.template_id == back.id)
                    .order_by(TemplateExercise.position.desc())
                )
            ).scalars().first()
            pos = (last.position + 1) if last else 0
            reverse = TemplateExercise(
                template_id=back.id,
                name=REVERSE_NAME,
                machine_name=REVERSE_MACHINE,
                superset_pair_key=FOREARM_PAIR_KEY,
                position=pos,
                target_sets=3,
                target_reps_min=15,
                target_reps_max=50,
                weight_step=2.5,
            )
            straight = TemplateExercise(
                template_id=back.id,
                name=STRAIGHT_NAME,
                machine_name=STRAIGHT_MACHINE,
                superset_pair_key=FOREARM_PAIR_KEY,
                position=pos + 1,
                target_sets=3,
                target_reps_min=15,
                target_reps_max=50,
                weight_step=2.5,
            )
            session.add(reverse)
            session.add(straight)
            await session.flush()
            pairs_by_template[back.id] = (reverse, straight)

    await upsert_archive(
        session,
        REVERSE_NAME,
        target_sets=3,
        target_reps_min=15,
        target_reps_max=50,
        weight_step=2.5,
        machine_name=REVERSE_MACHINE,
        superset_pair_key=FOREARM_PAIR_KEY,
        overwrite_targets=True,
        overwrite_machine=True,
        overwrite_pair_key=True,
    )
    await upsert_archive(
        session,
        STRAIGHT_NAME,
        target_sets=3,
        target_reps_min=15,
        target_reps_max=50,
        weight_step=2.5,
        machine_name=STRAIGHT_MACHINE,
        superset_pair_key=FOREARM_PAIR_KEY,
        overwrite_targets=True,
        overwrite_machine=True,
        overwrite_pair_key=True,
    )
    # Keep legacy archive name for history lookups
    await upsert_archive(session, OLD_NAME, overwrite_targets=False)

    canonical = pairs_by_template.get(2) or next(iter(pairs_by_template.values()), None)
    if canonical is None:
        session.add(AppSetting(key=SETTING_FLAG, value="1"))
        await session.commit()
        logger.info("Forearm split: no template pair created; flag set")
        return 0

    set_q = select(SessionSet).options(selectinload(SessionSet.session))
    if old_ids:
        set_q = set_q.where(
            or_(
                SessionSet.exercise_id.in_(old_ids),
                SessionSet.exercise_name == OLD_NAME,
            )
        )
    else:
        set_q = set_q.where(SessionSet.exercise_name == OLD_NAME)

    all_sets = list((await session.execute(set_q)).scalars().all())
    by_session: dict[int, list[SessionSet]] = defaultdict(list)
    for s in all_sets:
        by_session[int(s.session_id)].append(s)
    for sid in by_session:
        by_session[sid].sort(key=lambda r: (r.set_number, r.id))

    touched = 0
    users_to_rebuild: set[int] = set()

    for sid, rows in sorted(by_session.items()):
        ws = rows[0].session if rows else await session.get(WorkoutSession, sid)
        tpl_id = int(ws.template_id) if ws and ws.template_id else 2
        reverse, straight = pairs_by_template.get(tpl_id) or canonical
        pattern = _classify(rows)
        if pattern == "A":
            lines = _apply_pattern_a(rows, reverse, straight)
            touched += len(rows)
        elif pattern == "B":
            lines = _apply_pattern_b(session, rows, reverse, straight)
            touched += len(rows) * 2  # update + insert each
        else:
            lines = _apply_pattern_c(rows, reverse)
            touched += len(rows)
        if ws is not None:
            users_to_rebuild.add(int(ws.user_id))
        logger.info(
            "Session #%s pattern %s (%s sets): %s",
            sid,
            pattern,
            len(rows),
            "; ".join(lines),
        )

    await session.flush()

    if old_ids:
        # SQLite/ORM would try SET NULL on non-nullable user_exercise_state.exercise_id
        await session.execute(
            delete(UserExerciseState).where(UserExerciseState.exercise_id.in_(old_ids))
        )
        await session.flush()

    for old in list(old_exs):
        await session.delete(old)
    await session.flush()

    rebuild_ids = {ex.id for pair in pairs_by_template.values() for ex in pair}
    for user_id in users_to_rebuild:
        await rebuild_user_exercise_states(session, user_id, rebuild_ids)

    session.add(AppSetting(key=SETTING_FLAG, value="1"))
    await session.commit()
    logger.info(
        "Forearm superset split done: touched≈%s sets, templates=%s",
        touched,
        sorted(pairs_by_template),
    )
    return touched


def norm_pair_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = " ".join(str(raw).strip().split()).lower()
    return cleaned[:64] or None


async def seed_forearm_pair_keys(session: AsyncSession) -> int:
    """Set superset_pair_key=forearm_grip on existing reverse/straight rows."""
    row = await session.get(AppSetting, PAIR_KEY_FLAG)
    if row is not None:
        return 0

    want = {name_key(n) for n in FOREARM_PAIR_NAMES}
    touched = 0
    for ex in (await session.execute(select(TemplateExercise))).scalars().all():
        if name_key(ex.name) in want and ex.superset_pair_key != FOREARM_PAIR_KEY:
            ex.superset_pair_key = FOREARM_PAIR_KEY
            touched += 1
    for arch in (await session.execute(select(ExerciseArchive))).scalars().all():
        if arch.name_key in want and arch.superset_pair_key != FOREARM_PAIR_KEY:
            arch.superset_pair_key = FOREARM_PAIR_KEY
            touched += 1

    for nm in FOREARM_PAIR_NAMES:
        await upsert_archive(
            session,
            nm,
            superset_pair_key=FOREARM_PAIR_KEY,
            overwrite_pair_key=True,
        )

    session.add(AppSetting(key=PAIR_KEY_FLAG, value="1"))
    await session.commit()
    logger.info("Forearm pair key seed: touched≈%s rows", touched)
    return touched


async def find_superset_partner(
    session: AsyncSession,
    exercise: TemplateExercise,
) -> TemplateExercise | None:
    """Next exercise in the same template sharing superset_pair_key (circular)."""
    key = norm_pair_key(getattr(exercise, "superset_pair_key", None))
    if not key:
        return None
    siblings = list(
        (
            await session.execute(
                select(TemplateExercise)
                .where(TemplateExercise.template_id == exercise.template_id)
                .order_by(TemplateExercise.position, TemplateExercise.id)
            )
        )
        .scalars()
        .all()
    )
    group = [
        sib
        for sib in siblings
        if norm_pair_key(sib.superset_pair_key) == key
    ]
    if len(group) < 2:
        return None
    ids = [int(g.id) for g in group]
    try:
        i = ids.index(int(exercise.id))
    except ValueError:
        return None
    return group[(i + 1) % len(group)]
