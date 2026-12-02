"""Recognize gym machine photo → exercise archive card draft + soft dedupe."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.data.muscle_groups import (
    MUSCLE_KEYS,
    format_muscles_ru,
    normalize_muscle_keys,
    parse_muscle_groups,
    serialize_muscle_groups,
)
from app.db.models import AppSetting, ExerciseArchive, MachinePhotoSighting
from app.db.session import SessionLocal
from app.services.archive import list_archive_visible, name_key
from app.services.coach_usage import is_quota_exhausted, record_usage
from app.services.llm_providers import (
    generate_with_provider,
    get_active_provider_id,
    get_provider_spec,
    is_coach_enabled,
    provider_configured,
)
from app.services.nn_client import invalidate_status_cache
from app.services.week_plan import extract_json_object

logger = logging.getLogger("gymflex.machine_card")

KIND = "machine_card"
SIGHTING_WINDOW = timedelta(minutes=20)
SIGHTING_EXPIRE = timedelta(hours=2)

_STOP = frozenset(
    {
        "тренажер",
        "тренажёр",
        "машина",
        "machine",
        "на",
        "в",
        "с",
        "и",
        "для",
        "из",
        "по",
        "к",
        "the",
        "a",
        "of",
    }
)

# Stems that mark the same movement class across wording variants
_MOVEMENT_STEMS = frozenset(
    {
        "жим",
        "тяга",
        "разведен",
        "разведения",
        "сведен",
        "сведения",
        "сгибани",
        "разгибани",
        "присед",
        "выпад",
        "шраги",
        "махи",
        "пуловер",
        "гиперэкстенз",
        "подтягиван",
        "отжимани",
        "скручиван",
        "планка",
        "гакк",
        "hack",
        "press",
        "row",
        "pulldown",
        "curl",
        "extension",
        "fly",
        "raise",
    }
)

# Body / plane hints in the name — help collapse “жим грудь A” vs “жим грудь B”
_REGION_STEMS = frozenset(
    {
        "груд",
        "спин",
        "широк",
        "квадр",
        "бицепс",
        "трицепс",
        "плеч",
        "дельт",
        "ягодиц",
        "икр",
        "пресс",
        "ног",
        "бедр",
        "задн",
        "передн",
        "горизонт",
        "вертикал",
        "наклон",
        "chest",
        "back",
        "lat",
        "leg",
        "shoulder",
    }
)

_SYSTEM = """Ты помощник зала Gymflex. По фото тренажёра / оборудования верни JSON-карточку упражнения.

Ответь ТОЛЬКО одним JSON-объектом (без markdown), схема:
{
  "name": "краткое русское название упражнения",
  "machine_name": "бренд/модель или тип (Hammer Strength, блок, свободный вес…) или null",
  "muscle_groups": ["primary_key", "secondary_key", …],
  "bodyweight": false,
  "target_sets": 3,
  "target_reps_min": 8,
  "target_reps_max": 12,
  "weight_step": 2.5,
  "confidence": 0.0,
  "notes": "опционально 1 короткая фраза"
}

Допустимые ключи muscle_groups (только из списка, first = primary):
""" + ", ".join(MUSCLE_KEYS) + """

Правила:
- name на русском, без лишних слов (не «фото», не «тренажёр неизвестен»).
- Если в списке известных упражнений зала есть ТО ЖЕ ДВИЖЕНИЕ (тот же смысл: жим / тяга / разведение…),
  верни ЕГО точное name — даже если на фото другая стойка/другой экземпляр того же типа.
- Не создавай «Жим штанги 2» / «Жим другая стойка» — одно движение = одно имя из списка.
- Если не уверен — всё равно предложи лучшую догадку, снизь confidence.
- bodyweight=true только для своего веса (подтягивания, отжимания). Планка — на время, не свой вес.
- weight_step обычно 2.5 или 5; для блоков часто 2.5.
- Не выдумывай ключи мышц вне списка.
"""


@dataclass
class MachineCardDraft:
    name: str
    machine_name: str | None
    muscle_groups: list[str]
    bodyweight: bool
    target_sets: int
    target_reps_min: int
    target_reps_max: int
    weight_step: float
    timed: bool = False
    confidence: float | None = None
    notes: str | None = None

    def muscle_groups_json(self) -> str | None:
        return serialize_muscle_groups(self.muscle_groups)

    def to_fsm(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_fsm(cls, data: dict[str, Any] | None) -> MachineCardDraft | None:
        if not data or not isinstance(data, dict):
            return None
        name = str(data.get("name") or "").strip()
        if not name:
            return None
        try:
            return cls(
                name=name[:128],
                machine_name=_norm_machine(data.get("machine_name")),
                muscle_groups=normalize_muscle_keys(data.get("muscle_groups") or []),
                bodyweight=bool(data.get("bodyweight")) and not bool(data.get("timed")),
                timed=bool(data.get("timed")),
                target_sets=int(data.get("target_sets") or 3),
                target_reps_min=int(data.get("target_reps_min") or 8),
                target_reps_max=int(data.get("target_reps_max") or 12),
                weight_step=float(data.get("weight_step") or 2.5),
                confidence=_opt_float(data.get("confidence")),
                notes=_opt_str(data.get("notes")),
            )
        except (TypeError, ValueError):
            return None


def _norm_machine(raw: Any) -> str | None:
    if raw is None:
        return None
    cleaned = " ".join(str(raw).strip().split())
    return cleaned[:128] or None


def _opt_str(raw: Any) -> str | None:
    if raw is None:
        return None
    s = " ".join(str(raw).strip().split())
    return s[:200] or None


def _opt_float(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _clamp_int(raw: Any, default: int, lo: int, hi: int) -> int:
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _clamp_float(raw: Any, default: float, lo: float, hi: float) -> float:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def normalize_draft(raw: dict[str, Any]) -> MachineCardDraft | None:
    name = " ".join(str(raw.get("name") or "").strip().split())
    if len(name) < 2:
        return None
    muscles = normalize_muscle_keys(raw.get("muscle_groups") or [])
    sets = _clamp_int(raw.get("target_sets"), 3, 1, 10)
    rmin = _clamp_int(raw.get("target_reps_min"), 8, 1, 50)
    rmax = _clamp_int(raw.get("target_reps_max"), 12, 1, 50)
    if rmax < rmin:
        rmin, rmax = rmax, rmin
    step = _clamp_float(raw.get("weight_step"), 2.5, 0.5, 50.0)
    conf = _opt_float(raw.get("confidence"))
    if conf is not None:
        conf = max(0.0, min(1.0, conf))
    from app.services.timed_migrate import name_looks_timed

    if "timed" in raw:
        timed = bool(raw.get("timed"))
    else:
        timed = name_looks_timed(name)
    bodyweight = bool(raw.get("bodyweight")) and not timed
    return MachineCardDraft(
        name=name[:128],
        machine_name=_norm_machine(raw.get("machine_name")),
        muscle_groups=muscles,
        bodyweight=bodyweight,
        timed=timed,
        target_sets=sets,
        target_reps_min=rmin,
        target_reps_max=rmax,
        weight_step=step,
        confidence=conf,
        notes=_opt_str(raw.get("notes")),
    )


def format_draft_preview(draft: MachineCardDraft) -> str:
    if draft.timed:
        load = "на время"
    elif draft.bodyweight:
        load = "свой вес"
    else:
        load = "внешний вес"
    muscles = format_muscles_ru(draft.muscle_groups)
    lines = [
        f"<b>{draft.name}</b>",
        f"Тренажёр: {draft.machine_name or '—'}",
        f"Мышцы: {muscles}",
        f"Нагрузка: {load}",
        f"Цель: {draft.target_sets}×{draft.target_reps_min}-{draft.target_reps_max}, "
        f"шаг {draft.weight_step:g} кг",
    ]
    if draft.confidence is not None:
        lines.append(f"Уверенность ИИ: {draft.confidence:.0%}")
    if draft.notes:
        lines.append(f"Заметка: {draft.notes}")
    if not draft.muscle_groups:
        lines.append("⚠ Мышцы не распознаны — после сохранения открой карточку и укажи.")
    return "\n".join(lines)


def machine_key(machine_name: str | None) -> str | None:
    if not machine_name:
        return None
    cleaned = " ".join(str(machine_name).strip().split()).lower()
    return cleaned or None


def _tokens(text: str | None) -> set[str]:
    if not text:
        return set()
    parts = re.findall(r"[a-zа-яё0-9]+", str(text).lower().replace("ё", "е"))
    return {p for p in parts if len(p) > 1 and p not in _STOP}


def _stems_in(tokens: set[str], stems: frozenset[str]) -> set[str]:
    """Which stems appear in tokens (prefix match either way)."""
    hit: set[str] = set()
    for t in tokens:
        for stem in stems:
            if t.startswith(stem) or (stem.startswith(t) and len(t) >= 4):
                hit.add(stem)
                break
    return hit


def _has_movement_stem(tokens: set[str]) -> set[str]:
    return _stems_in(tokens, _MOVEMENT_STEMS)


def _has_region_stem(tokens: set[str]) -> set[str]:
    return _stems_in(tokens, _REGION_STEMS)


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


def _containment(a: set[str], b: set[str]) -> float:
    """Fraction of the smaller set covered by the larger."""
    if not a or not b:
        return 0.0
    smaller, larger = (a, b) if len(a) <= len(b) else (b, a)
    return len(smaller & larger) / len(smaller)


@dataclass
class SoftHit:
    archive: ExerciseArchive | None = None
    sighting: MachinePhotoSighting | None = None
    score: float = 0.0
    reason: str = ""  # name | machine | sighting

    @property
    def archive_id(self) -> int | None:
        if self.archive is not None:
            return self.archive.id
        if self.sighting is not None and self.sighting.archive_id:
            return int(self.sighting.archive_id)
        return None

    @property
    def label_name(self) -> str:
        if self.archive is not None:
            return self.archive.name
        if self.sighting is not None:
            return self.sighting.name
        return "?"


@dataclass
class CardDuplicates:
    by_name: list[ExerciseArchive] = field(default_factory=list)
    by_machine: list[ExerciseArchive] = field(default_factory=list)
    # Soft / concurrent hits (may include sightings without archive yet)
    soft_hits: list[SoftHit] = field(default_factory=list)

    def take_existing_candidates(self) -> list[tuple[int, str]]:
        """(archive_id, label) for UI — prefer strong name, then soft hits with archive_id."""
        out: list[tuple[int, str]] = []
        seen: set[int] = set()
        for item in self.by_name:
            if item.id in seen:
                continue
            seen.add(item.id)
            pool = "архив" if item.owner_user_id is None else "личное"
            out.append((item.id, f"{item.name} · {pool}"))
        for hit in self.soft_hits:
            aid = hit.archive_id
            if aid is None or aid in seen:
                continue
            seen.add(aid)
            out.append((aid, f"{hit.label_name} · похоже"))
        for item in self.by_machine:
            if item.id in seen:
                continue
            seen.add(item.id)
            out.append((item.id, f"{item.name} · тот же тренажёр"))
        return out[:6]


def score_card_match(
    *,
    name: str,
    machine_name: str | None,
    muscles: Sequence[str] | None,
    other_name: str,
    other_machine: str | None,
    other_muscles: Sequence[str] | None,
) -> tuple[float, str]:
    """Return (score 0..1, reason). Match by exercise *meaning*, not rack identity.

    Same press / pull on another station (other brand, other physical rack) must
    still collide — machine_name differences must not create a duplicate card.
    """
    nk = name_key(name)
    ok = name_key(other_name)
    if nk and nk == ok:
        return 1.0, "name"
    name_tok = _tokens(name)
    other_tok = _tokens(other_name)
    name_score = max(_jaccard(name_tok, other_tok), _containment(name_tok, other_tok))
    move_a = _has_movement_stem(name_tok)
    move_b = _has_movement_stem(other_tok)
    shared_move = move_a & move_b
    stem_hit = bool(shared_move)
    region_hit = bool(_has_region_stem(name_tok) & _has_region_stem(other_tok))
    mk = _tokens(machine_name)
    omk = _tokens(other_machine)
    mach_score = max(_jaccard(mk, omk), _containment(mk, omk)) if mk and omk else 0.0
    mus_a = list(muscles or [])
    mus_b = list(other_muscles or [])
    same_primary = bool(mus_a and mus_b and mus_a[0] == mus_b[0])
    muscle_boost = 0.12 if same_primary else 0.0
    if stem_hit:
        muscle_boost += 0.1
    # Same movement class + same target (muscle or body region in name) =
    # same meaning even if the physical rack / brand differs completely.
    if stem_hit and (same_primary or region_hit):
        return min(1.0, max(0.78, name_score + 0.35) + muscle_boost), "name"
    # Shared movement alone with some name overlap (e.g. «жим» in both)
    if name_score >= 0.55 or (stem_hit and name_score >= 0.28):
        return min(1.0, max(name_score, 0.72 if stem_hit else name_score) + muscle_boost), "name"
    # Machine identity is only a hint — never the sole reason without meaning
    if mach_score >= 0.55 and (name_score >= 0.30 or stem_hit or same_primary):
        return min(1.0, 0.45 * mach_score + 0.45 * name_score + muscle_boost), "machine"
    if mach_score >= 0.8 and (same_primary or stem_hit):
        return min(1.0, mach_score * 0.55 + name_score * 0.25 + muscle_boost), "machine"
    combined = 0.7 * name_score + 0.15 * mach_score + muscle_boost
    if combined >= 0.55:
        return combined, "name" if name_score >= mach_score else "machine"
    return combined, ""


async def find_card_duplicates(
    session: AsyncSession,
    *,
    name: str,
    machine_name: str | None,
    viewer_user_id: int,
    crew_id: int | None,
    muscles: Sequence[str] | None = None,
) -> CardDuplicates:
    """Soft match over visible archive + recent crew sightings."""
    visible = await list_archive_visible(
        session,
        viewer_user_id=viewer_user_id,
        crew_id=crew_id,
        prefer_personal=True,
    )
    nk = name_key(name)
    mk = machine_key(machine_name)
    mus = list(muscles or [])
    by_name: list[ExerciseArchive] = []
    by_machine: list[ExerciseArchive] = []
    soft_hits: list[SoftHit] = []
    for item in visible:
        if item.name_key == nk:
            by_name.append(item)
            soft_hits.append(SoftHit(archive=item, score=1.0, reason="name"))
            continue
        if mk and machine_key(item.machine_name) == mk:
            by_machine.append(item)
        score, reason = score_card_match(
            name=name,
            machine_name=machine_name,
            muscles=mus,
            other_name=item.name,
            other_machine=item.machine_name,
            other_muscles=parse_muscle_groups(item.muscle_groups),
        )
        if score >= 0.55 and reason:
            soft_hits.append(SoftHit(archive=item, score=score, reason=reason))
            if reason == "name" and item not in by_name:
                by_name.append(item)
            elif reason == "machine" and item not in by_machine and item not in by_name:
                by_machine.append(item)

    sightings = await list_recent_sightings(session, crew_id=crew_id, user_id=viewer_user_id)
    for s in sightings:
        score, reason = score_card_match(
            name=name,
            machine_name=machine_name,
            muscles=mus,
            other_name=s.name,
            other_machine=s.machine_name,
            other_muscles=[s.muscle_primary] if s.muscle_primary else [],
        )
        if score < 0.55 or not reason:
            continue
        soft_hits.append(SoftHit(sighting=s, score=score, reason="sighting"))

    soft_hits.sort(key=lambda h: -h.score)
    # Dedupe soft hits by archive_id / sighting id
    seen_a: set[int] = set()
    seen_s: set[int] = set()
    uniq: list[SoftHit] = []
    for h in soft_hits:
        if h.archive is not None:
            if h.archive.id in seen_a:
                continue
            seen_a.add(h.archive.id)
        elif h.sighting is not None:
            if h.sighting.id in seen_s:
                continue
            seen_s.add(h.sighting.id)
        uniq.append(h)
    return CardDuplicates(by_name=by_name, by_machine=by_machine, soft_hits=uniq)


def format_duplicate_warning(dups: CardDuplicates) -> str:
    lines: list[str] = []
    cands = dups.take_existing_candidates()
    if dups.by_name or any(h.reason in {"name", "sighting"} for h in dups.soft_hits):
        lines.append("⚠ Похожее упражнение уже есть (или только что узнали в зале):")
        for _aid, label in cands[:5]:
            lines.append(f"· {label}")
        lines.append("Лучше взять существующее — одно движение = одна карточка (даже другая стойка).")
    elif dups.by_machine or any(h.reason == "machine" for h in dups.soft_hits):
        lines.append("ℹ На похожем <b>типе тренажёра</b> уже есть упражнения:")
        for item in dups.by_machine[:5]:
            lines.append(f"· {item.name}")
        for h in dups.soft_hits:
            if h.reason == "machine" and h.archive is None:
                lines.append(f"· {h.label_name} (сейчас узнают)")
        lines.append("Если это то же движение — возьми существующее.")
    return "\n".join(lines).strip()


SETTING_AI_PHOTO_MAX_SIDE = "ai_photo_max_side"
AI_PHOTO_PRESETS: tuple[int, ...] = (512, 800, 1280)
DEFAULT_AI_PHOTO_MAX_SIDE = 800
# Back-compat alias used by older imports / verify scripts.
AI_PHOTO_MAX_SIDE = DEFAULT_AI_PHOTO_MAX_SIDE

AI_PHOTO_LABELS: dict[int, str] = {
    512: "Эконом",
    800: "Баланс",
    1280: "Макс",
}


def clamp_ai_photo_max_side(n: int) -> int:
    try:
        v = int(n)
    except (TypeError, ValueError):
        return DEFAULT_AI_PHOTO_MAX_SIDE
    if v in AI_PHOTO_PRESETS:
        return v
    # Snap to nearest preset (admin/typo safety).
    return min(AI_PHOTO_PRESETS, key=lambda p: abs(p - v))


def ai_photo_label(max_side: int) -> str:
    side = clamp_ai_photo_max_side(max_side)
    return f"{AI_PHOTO_LABELS.get(side, 'Фото')} · {side}"


async def get_ai_photo_max_side(session: AsyncSession) -> int:
    row = await session.get(AppSetting, SETTING_AI_PHOTO_MAX_SIDE)
    if row and str(row.value or "").strip().isdigit():
        return clamp_ai_photo_max_side(int(row.value))
    return DEFAULT_AI_PHOTO_MAX_SIDE


async def set_ai_photo_max_side(session: AsyncSession, n: int) -> int:
    n = clamp_ai_photo_max_side(n)
    row = await session.get(AppSetting, SETTING_AI_PHOTO_MAX_SIDE)
    if row is None:
        session.add(AppSetting(key=SETTING_AI_PHOTO_MAX_SIDE, value=str(n)))
    else:
        row.value = str(n)
    await session.commit()
    return n


def pick_ai_photo(
    sizes: Sequence[Any],
    *,
    max_side: int | None = None,
) -> Any:
    """Telegram PhotoSize for vision.

    Tokenn bills images far above text; full 1280px was ~10× a text call.
    ``max_side`` caps the long edge (admin-tunable: 512 / 800 / 1280).
    """
    limit = clamp_ai_photo_max_side(
        max_side if max_side is not None else DEFAULT_AI_PHOTO_MAX_SIDE
    )
    fitting = [p for p in sizes if max(p.width, p.height) <= limit]
    if fitting:
        return max(fitting, key=lambda p: p.width * p.height)
    return min(sizes, key=lambda p: p.width * p.height)


def known_cards_prompt_block(cards: Sequence[dict[str, str | None]]) -> str:
    if not cards:
        return ""
    lines = [
        "Известные упражнения этого зала — если на фото ТО ЖЕ ДВИЖЕНИЕ / смысл "
        "(тот же жим/тяга/…, даже другая стойка, другой бренд, другой угол камеры), "
        "верни точное name из списка — не создавай дубликат:"
    ]
    for c in list(cards)[:40]:
        n = (c.get("name") or "").strip()
        if not n:
            continue
        m = (c.get("machine_name") or "").strip()
        lines.append(f"- {n}" + (f" · {m}" if m else ""))
    return "\n".join(lines)


async def list_recent_sightings(
    session: AsyncSession,
    *,
    crew_id: int | None,
    user_id: int,
) -> list[MachinePhotoSighting]:
    since = datetime.now(timezone.utc) - SIGHTING_WINDOW
    q = select(MachinePhotoSighting).where(MachinePhotoSighting.created_at >= since)
    if crew_id is not None:
        q = q.where(
            or_(
                MachinePhotoSighting.crew_id == crew_id,
                MachinePhotoSighting.user_id == user_id,
            )
        )
    else:
        q = q.where(MachinePhotoSighting.user_id == user_id)
    q = q.order_by(MachinePhotoSighting.created_at.desc()).limit(40)
    return list((await session.execute(q)).scalars().all())


async def register_sighting(
    session: AsyncSession,
    *,
    draft: MachineCardDraft,
    user_id: int,
    crew_id: int | None,
    archive_id: int | None = None,
) -> MachinePhotoSighting:
    await expire_old_sightings(session)
    primary = draft.muscle_groups[0] if draft.muscle_groups else None
    row = MachinePhotoSighting(
        crew_id=crew_id,
        user_id=user_id,
        name=draft.name[:128],
        name_key=name_key(draft.name)[:128],
        machine_name=(draft.machine_name or None),
        muscle_primary=primary,
        draft_json=json.dumps(draft.to_fsm(), ensure_ascii=False),
        archive_id=archive_id,
    )
    session.add(row)
    await session.flush()
    return row


async def bind_sighting_archive(
    session: AsyncSession,
    *,
    user_id: int,
    name: str,
    archive_id: int,
    crew_id: int | None = None,
) -> None:
    key = name_key(name)
    since = datetime.now(timezone.utc) - SIGHTING_WINDOW
    q = select(MachinePhotoSighting).where(
        MachinePhotoSighting.created_at >= since,
        MachinePhotoSighting.name_key == key,
        MachinePhotoSighting.user_id == user_id,
    )
    if crew_id is not None:
        q = q.where(
            or_(
                MachinePhotoSighting.crew_id == crew_id,
                MachinePhotoSighting.user_id == user_id,
            )
        )
    for row in (await session.execute(q)).scalars().all():
        row.archive_id = archive_id


async def expire_old_sightings(session: AsyncSession) -> int:
    cutoff = datetime.now(timezone.utc) - SIGHTING_EXPIRE
    res = await session.execute(
        delete(MachinePhotoSighting).where(MachinePhotoSighting.created_at < cutoff)
    )
    return int(res.rowcount or 0)


async def resolve_existing_on_save(
    session: AsyncSession,
    *,
    draft: MachineCardDraft,
    viewer_user_id: int,
    crew_id: int | None,
) -> int | None:
    """If someone already saved a matching card, return its archive id."""
    dups = await find_card_duplicates(
        session,
        name=draft.name,
        machine_name=draft.machine_name,
        viewer_user_id=viewer_user_id,
        crew_id=crew_id,
        muscles=draft.muscle_groups,
    )
    for hit in dups.soft_hits:
        if hit.score >= 0.55 and hit.archive_id is not None:
            return hit.archive_id
    for item in dups.by_name:
        return item.id
    return None


async def recognize_machine_photo(
    *,
    image_bytes: bytes,
    image_mime: str = "image/jpeg",
    user_id: int | None = None,
    user_label: str | None = None,
    known_cards: Sequence[dict[str, str | None]] | None = None,
) -> tuple[MachineCardDraft | None, str]:
    """Returns (draft, error_message). error empty on success."""
    settings = get_settings()
    if not settings.nn_enabled:
        return None, "ИИ выключен (NN_ENABLED)."
    try:
        if not await is_coach_enabled():
            return None, "ИИ выключен в настройках."
    except Exception:
        return None, "ИИ недоступен."

    pid = await get_active_provider_id()
    spec = get_provider_spec(pid)
    if spec is None or not provider_configured(spec):
        return None, "Провайдер ИИ не настроен."

    try:
        async with SessionLocal() as session:
            exhausted, reason = await is_quota_exhausted(session)
            if exhausted:
                await record_usage(
                    session,
                    status="error",
                    kind=KIND,
                    provider=pid,
                    user_id=user_id,
                    user_label=user_label,
                    error=f"soft_block:{reason}",
                    quota_id="soft_block",
                    quota_value=reason,
                )
                invalidate_status_cache()
                return None, "Лимит запросов к ИИ на сегодня. Попробуй позже."
    except Exception:
        logger.debug("machine_card quota check failed", exc_info=True)

    user_text = (
        "Определи тренажёр на фото и заполни JSON-карточку упражнения для программы зала."
    )
    known_block = known_cards_prompt_block(known_cards or [])
    if known_block:
        user_text = user_text + "\n\n" + known_block

    used_pid, result = await generate_with_provider(
        system=_SYSTEM,
        user_text=user_text,
        max_tokens=800,
        image_bytes=image_bytes,
        image_mime=image_mime,
    )

    status = result.status
    err = result.error
    try:
        async with SessionLocal() as session:
            quota_cost = 0
            if used_pid == "tokenn" and status == "ok":
                try:
                    from app.services.coach_usage import measure_tokenn_quota_cost

                    quota_cost, _ = await measure_tokenn_quota_cost(session)
                except Exception:
                    logger.debug("machine_card quota measure failed", exc_info=True)
            await record_usage(
                session,
                status="ok" if status == "ok" else status,
                kind=KIND,
                provider=used_pid,
                user_id=user_id,
                user_label=user_label,
                prompt_tokens=result.prompt_tokens,
                output_tokens=result.output_tokens,
                duration_sec=result.duration_sec,
                quota_cost=quota_cost,
                error=err,
                quota_id=result.quota_id,
                quota_value=result.quota_value,
            )
    except Exception:
        logger.debug("machine_card usage log failed", exc_info=True)

    if status == "429":
        invalidate_status_cache()
        return None, "ИИ перегружен (лимит). Пришли фото чуть позже."
    if status != "ok" or not result.text:
        return None, "Не удалось разобрать фото. Пришли другое или создай вручную."

    parsed = extract_json_object(result.text)
    if not parsed:
        return None, "ИИ ответил без JSON. Пришли другое фото или создай вручную."
    draft = normalize_draft(parsed)
    if not draft:
        return None, "Карточка пустая/битая. Пришли другое фото или создай вручную."
    return draft, ""
