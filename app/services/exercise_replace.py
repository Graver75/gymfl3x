"""One-shot exercise substitution ranked by muscle-group overlap."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app import ui_copy as ui
from app.data.muscle_groups import MUSCLE_BY_KEY, parse_muscle_groups
from app.db.models import ExerciseArchive, TemplateExercise, WorkoutSession
from app.services.archive import list_archive, list_archive_visible, name_key


@dataclass(frozen=True)
class MuscleDiff:
    shared: list[str]
    missing: list[str]  # in source, not in candidate
    extra: list[str]  # in candidate, not in source


@dataclass
class ReplaceCandidate:
    archive: ExerciseArchive
    source_muscles: list[str]
    cand_muscles: list[str]
    shared: list[str]
    missing: list[str]
    extra: list[str]
    primary_match: bool
    shared_count: int
    jaccard: float
    has_muscles: bool
    is_mine: bool = False

    @property
    def score_key(self) -> tuple:
        """Ascending sort key (lower = better): negate the 'more is better' fields."""
        return (
            0 if (self.has_muscles or self.is_mine) else 1,
            0 if self.primary_match else 1,
            -self.shared_count,
            -self.jaccard,
            len(self.missing),
            0 if self.is_mine else 1,
            (self.archive.name or "").lower(),
        )


def muscle_diff(source: Sequence[str], candidate: Sequence[str]) -> MuscleDiff:
    src = list(source)
    cand = list(candidate)
    src_set = set(src)
    cand_set = set(cand)
    shared = [k for k in src if k in cand_set]
    missing = [k for k in src if k not in cand_set]
    extra = [k for k in cand if k not in src_set]
    return MuscleDiff(shared=shared, missing=missing, extra=extra)


def format_muscle_diff_ru(diff: MuscleDiff) -> str:
    """Telegram HTML: shared muscles first, then gaps and extras."""
    lines: list[str] = []
    shared = [MUSCLE_BY_KEY[k] for k in diff.shared if k in MUSCLE_BY_KEY]
    for i, lab in enumerate(shared):
        shown = ui.b(lab) if i == 0 else ui.esc(lab)
        lines.append(f"✓ {shown}")
    missing = [MUSCLE_BY_KEY[k] for k in diff.missing if k in MUSCLE_BY_KEY]
    if missing:
        lines.append(f"<i>− нет в замене: {ui.esc(', '.join(missing))}</i>")
    extra = [MUSCLE_BY_KEY[k] for k in diff.extra if k in MUSCLE_BY_KEY]
    if extra:
        lines.append(f"<i>+ ещё: {ui.esc(', '.join(extra))}</i>")
    if not lines:
        lines.append("<i>Мышцы не размечены — совпадение неизвестно</i>")
    return "\n".join(lines)


def overlap_score_tuple(
    source: Sequence[str], candidate: Sequence[str]
) -> tuple[bool, int, float, int, bool]:
    """primary_match, shared_count, jaccard, -missing_count, has_muscles."""
    src = list(source)
    cand = list(candidate)
    has = bool(cand)
    if not src and not cand:
        return False, 0, 0.0, 0, False
    diff = muscle_diff(src, cand)
    primary = bool(src and cand and src[0] == cand[0])
    union = len(set(src) | set(cand))
    jaccard = (len(diff.shared) / union) if union else 0.0
    return primary, len(diff.shared), jaccard, -len(diff.missing), has


def parse_replacements(raw: str | None) -> dict[str, dict[str, Any]]:
    if not raw or not str(raw).strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in data.items():
        if isinstance(v, dict) and v.get("name"):
            out[str(k)] = v
    return out


def serialize_replacements(data: dict[str, dict[str, Any]]) -> str | None:
    if not data:
        return None
    return json.dumps(data, ensure_ascii=False)


def get_session_replacements(ws: WorkoutSession) -> dict[str, dict[str, Any]]:
    return parse_replacements(getattr(ws, "replacements_json", None))


def set_session_replacement(
    ws: WorkoutSession,
    *,
    original_exercise_id: int,
    name: str,
    archive_id: int | None = None,
) -> None:
    data = get_session_replacements(ws)
    entry: dict[str, Any] = {"name": name[:128]}
    if archive_id is not None:
        entry["archive_id"] = int(archive_id)
    data[str(int(original_exercise_id))] = entry
    ws.replacements_json = serialize_replacements(data)


def replacement_done_ids(ws: WorkoutSession) -> set[int]:
    out: set[int] = set()
    for key in get_session_replacements(ws):
        try:
            out.add(int(key))
        except (TypeError, ValueError):
            continue
    return out


def source_muscles_for_exercise(exercise: TemplateExercise | None) -> list[str]:
    if exercise is None:
        return []
    return parse_muscle_groups(getattr(exercise, "muscle_groups", None))


async def list_replace_candidates(
    session: AsyncSession,
    *,
    source: TemplateExercise,
    template_exercises: Sequence[TemplateExercise] | None = None,
    viewer_user_id: int | None = None,
    crew_id: int | None = None,
) -> list[ReplaceCandidate]:
    """Archive candidates ranked by muscle overlap with source."""
    src_muscles = source_muscles_for_exercise(source)
    src_key = name_key(source.name)
    exclude_keys = {src_key}
    if template_exercises:
        for ex in template_exercises:
            if ex.id == source.id:
                continue
            exclude_keys.add(name_key(ex.name))

    if viewer_user_id is not None:
        items = await list_archive_visible(
            session,
            viewer_user_id=viewer_user_id,
            crew_id=crew_id,
            prefer_personal=True,
        )
    else:
        items = await list_archive(session)
    ranked: list[ReplaceCandidate] = []
    for item in items:
        if name_key(item.name) in exclude_keys:
            continue
        cand_muscles = parse_muscle_groups(item.muscle_groups)
        diff = muscle_diff(src_muscles, cand_muscles)
        primary = bool(src_muscles and cand_muscles and src_muscles[0] == cand_muscles[0])
        union = len(set(src_muscles) | set(cand_muscles))
        jaccard = (len(diff.shared) / union) if union else 0.0
        ranked.append(
            ReplaceCandidate(
                archive=item,
                source_muscles=src_muscles,
                cand_muscles=cand_muscles,
                shared=diff.shared,
                missing=diff.missing,
                extra=diff.extra,
                primary_match=primary,
                shared_count=len(diff.shared),
                jaccard=jaccard,
                has_muscles=bool(cand_muscles),
                is_mine=(
                    viewer_user_id is not None
                    and item.owner_user_id == viewer_user_id
                ),
            )
        )
    ranked.sort(key=lambda c: c.score_key)
    return ranked


def build_candidate(
    source: TemplateExercise, item: ExerciseArchive, *, viewer_user_id: int | None = None
) -> ReplaceCandidate:
    src_m = source_muscles_for_exercise(source)
    cand_m = parse_muscle_groups(item.muscle_groups)
    diff = muscle_diff(src_m, cand_m)
    union = len(set(src_m) | set(cand_m))
    return ReplaceCandidate(
        archive=item,
        source_muscles=src_m,
        cand_muscles=cand_m,
        shared=diff.shared,
        missing=diff.missing,
        extra=diff.extra,
        primary_match=bool(src_m and cand_m and src_m[0] == cand_m[0]),
        shared_count=len(diff.shared),
        jaccard=(len(diff.shared) / union) if union else 0.0,
        has_muscles=bool(cand_m),
        is_mine=viewer_user_id is not None and item.owner_user_id == viewer_user_id,
    )


def candidate_button_label(c: ReplaceCandidate, *, max_len: int = 56) -> str:
    n = c.shared_count
    total = len(c.source_muscles) or max(len(c.cand_muscles), 1)
    badge = f"{n}/{total}" if c.source_muscles else "?"
    if c.is_mine:
        badge = f"{badge} · моё"
    name = c.archive.name or "?"
    text = f"{name} · {badge}"
    if len(text) > max_len:
        room = max_len - len(badge) - 3
        text = f"{name[:room]}… · {badge}"
    return text


def preview_text(
    *,
    source_name: str,
    candidate: ReplaceCandidate,
) -> str:
    item = candidate.archive
    machine = (item.machine_name or "").strip() or "—"
    target = f"{item.target_sets}×{item.target_reps_min}-{item.target_reps_max}"
    diff = MuscleDiff(
        shared=candidate.shared,
        missing=candidate.missing,
        extra=candidate.extra,
    )
    name = item.name or "—"
    if getattr(item, "bodyweight", False):
        name = f"{name} · свой вес"
    card = (
        "<blockquote>"
        f"<i>Было</i>\n<s>{ui.esc(source_name)}</s>\n"
        "↓\n"
        f"<i>Станет</i>\n{ui.b(name)}\n"
        f"<code>{ui.esc(machine)}</code>\n"
        f"{ui.ICO_TARGET} Цель: {ui.b(target)}"
        "</blockquote>"
    )
    return (
        f"🔄 {ui.b('Замена на эту тренировку')}\n\n"
        f"{card}\n\n"
        f"💪 {ui.b('Мышцы')}\n"
        f"{format_muscle_diff_ru(diff)}"
    )
