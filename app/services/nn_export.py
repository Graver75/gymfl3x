"""Full gymflex dump for external NN workout/program review."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import NnCoachMemory, User, UserExerciseWeekPlan
from app.services.athlete_features import build_athlete_snapshot
from app.services.backup import export_workout_log
from app.services.nn_memory import list_memories
from app.services.program_review import build_program_payload
from app.services.strength_levels import (
    collect_athlete_levels,
    list_standards,
    thresholds_for,
)
from app.services.users import effective_experience_months

logger = logging.getLogger("gymflex.nn_export")

DEFAULT_ATHLETE_DAYS = 400
WEEK_PLANS_LIMIT = 500

EVAL_BRIEF = """\
Ты — сторонний фитнес-методист. Ниже полный снимок зала gymflex.

Задача:
1) Оцени общую программу (program.schedule + program.templates): баланс мышц, суперсеты, объём, порядок, recovery.
2) По каждому атлету в athletes[]: прогресс, слабые места, адекватность рабочих весов, следование плану, заметки.
3) Сравни атлетов по levels / raw.session_sets где уместно.
4) Дай конкретные рекомендации на 2–4 недели (веса/reps/объём/техника), без меддиагнозов.

Ориентиры по JSON:
• program — общая программа зала + change_log
• raw — полная история: users, sessions, session_sets, notes, states, BW
• athletes[] — обогащённые снимки (сессии с сетами, adherence, plan, notes_timeline, exercise_state)
• strength_standards — шкала уровней; athlete_levels — текущие уровни атлетов
• memories — личные заметки атлетов для тренера
• week_plans — ИИ-планы на недели

Цифры бери только из JSON. Пиши по делу, структурированно.
"""


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, set):
        return sorted(obj)
    if hasattr(obj, "value"):
        return obj.value
    raise TypeError(f"Not serializable: {type(obj)!r}")


def serialize_nn_review_export(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        indent=2,
        default=_json_default,
    ).encode("utf-8")


def nn_review_filename(*, when: datetime | None = None) -> str:
    stamp = (when or datetime.now(timezone.utc)).strftime("%Y%m%d_%H%M%S")
    return f"gymflex_nn_review_{stamp}.json"


async def build_nn_review_export(
    session: AsyncSession,
    *,
    athlete_days: int = DEFAULT_ATHLETE_DAYS,
) -> dict[str, Any]:
    """Assemble a self-contained payload for an external coach model."""
    users = list(
        (await session.execute(select(User).order_by(User.id))).scalars().all()
    )
    program = await build_program_payload(session)
    raw, counts = await export_workout_log(session)

    users_profile = [
        {
            "id": u.id,
            "telegram_id": u.telegram_id,
            "display_name": u.display_name,
            "short_code": u.short_code,
            "age": u.age,
            "sex": u.sex,
            "body_weight": u.body_weight,
            "height_cm": u.height_cm,
            "experience_months_effective": effective_experience_months(u),
            "phase": u.phase.value if u.phase else None,
            "onboarding_done": bool(u.onboarding_done),
        }
        for u in users
    ]

    athletes: list[dict[str, Any]] = []
    for u in users:
        if not u.onboarding_done:
            continue
        snap = await build_athlete_snapshot(session, u.id, days=athlete_days)
        mem = await list_memories(session, u.id)
        athletes.append(
            {
                "user_id": u.id,
                "short_code": u.short_code,
                "display_name": u.display_name,
                "profile": {
                    "age": u.age,
                    "sex": u.sex,
                    "body_weight": u.body_weight,
                    "height_cm": u.height_cm,
                    "experience_months_effective": effective_experience_months(u),
                    "phase": u.phase.value if u.phase else None,
                },
                "memories": mem,
                "snapshot": snap,
            }
        )

    stds = await list_standards(session)
    strength_standards = [
        {
            "id": s.id,
            "key": s.name_key,
            "name": s.name,
            "mode": s.mode,
            "male": thresholds_for(s, "male"),
            "female": thresholds_for(s, "female"),
            "needs_review": bool(s.needs_review),
        }
        for s in stds
    ]

    levels_raw = await collect_athlete_levels(session)
    athlete_levels = [
        {
            "user_id": al.user_id,
            "code": al.code,
            "name": al.name,
            "sex": al.sex,
            "body_weight": al.body_weight,
            "by_exercise": [
                {
                    "exercise": name,
                    "level": lr.level_label,
                    "level_idx": lr.level_index,
                    "e1rm": lr.e1rm,
                    "mode": lr.mode,
                    "value": lr.value,
                    "next_label": lr.next_label,
                    "next_threshold": lr.next_threshold,
                }
                for name, lr in (al.by_exercise or {}).items()
            ],
            "abs_e1rm": al.abs_e1rm,
        }
        for al in levels_raw
    ]

    plans = list(
        (
            await session.execute(
                select(UserExerciseWeekPlan).order_by(
                    UserExerciseWeekPlan.week_start.desc(),
                    UserExerciseWeekPlan.id.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    week_plans = [
        {
            "id": p.id,
            "user_id": p.user_id,
            "exercise_id": p.exercise_id,
            "week_start": p.week_start,
            "advice": p.advice,
            "sets_json": p.sets_json,
            "created_at": p.created_at,
        }
        for p in plans[:WEEK_PLANS_LIMIT]
    ]

    mem_ids = list(
        (await session.execute(select(NnCoachMemory.id))).scalars().all()
    )

    return {
        "meta": {
            "export_for": "external_nn_workout_review",
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "athlete_days": athlete_days,
            "brief": EVAL_BRIEF,
            "counts": {
                **counts,
                "athletes_enriched": len(athletes),
                "strength_standards": len(strength_standards),
                "week_plans": len(week_plans),
                "memories_rows": len(mem_ids),
            },
        },
        "instruction": EVAL_BRIEF,
        "program": program,
        "users_profile": users_profile,
        "raw": raw,
        "athletes": athletes,
        "strength_standards": strength_standards,
        "athlete_levels": athlete_levels,
        "week_plans": week_plans,
    }
