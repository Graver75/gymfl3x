"""AI text search → several exercise card variants (no photos)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.data.muscle_groups import (
    MUSCLE_KEYS,
    format_muscles_ru,
    parse_muscle_groups,
)
from app.db.session import SessionLocal
from app.services.archive import list_archive_visible, name_key
from app.services.coach_prompts import NO_FABRICATION
from app.services.coach_usage import is_quota_exhausted, record_usage
from app.services.llm_providers import (
    generate_with_provider,
    get_active_provider_id,
    get_provider_spec,
    is_coach_enabled,
    provider_configured,
)
from app.services.machine_card import (
    MachineCardDraft,
    find_card_duplicates,
    known_cards_prompt_block,
    normalize_draft,
)
from app.services.nn_client import invalidate_status_cache
from app.services.week_plan import extract_json_object

logger = logging.getLogger("gymflex.exercise_search")

KIND = "exercise_search"

_SYSTEM = f"""{NO_FABRICATION}

Ты помощник зала Gymflex. По текстовому запросу пользователя предложи реальные
разновидности упражнения как JSON-карточки для программы.

Ответь ТОЛЬКО одним JSON-объектом (без markdown), схема:
{{
  "variants": [
    {{
      "name": "краткое русское название",
      "machine_name": "оборудование или null",
      "muscle_groups": ["primary_key", "secondary_key"],
      "bodyweight": false,
      "target_sets": 3,
      "target_reps_min": 8,
      "target_reps_max": 12,
      "weight_step": 2.5,
      "cue": "одно отличие техники / угла / хвата / оборудования"
    }}
  ]
}}

Допустимые ключи muscle_groups (только из списка, first = primary):
{", ".join(MUSCLE_KEYS)}

Правила:
- 3–6 вариантов. Если не уверен — верни меньше, не выдумывай экзотику.
- Варианты должны быть реальными разновидностями запроса
  (угол скамьи, хват, односторонний, Арнольд, машина vs свободный вес…).
- name на русском, коротко, без «вариант 1».
- Если в известных упражнениях зала есть ТО ЖЕ ДВИЖЕНИЕ — используй ЕГО точное name.
- cue — одна короткая фраза отличия; без цифр кг/повторов, которых нет в запросе.
- bodyweight=true только для своего веса.
- weight_step обычно 2.5 или 5.
- Не выдумывай ключи мышц вне списка.
"""


@dataclass
class SearchVariant:
    draft: MachineCardDraft
    cue: str | None = None
    matched_archive_id: int | None = None
    matched_label: str | None = None  # «Мои» | «Архив» | «похоже»

    def to_fsm(self) -> dict[str, Any]:
        data = self.draft.to_fsm()
        data["cue"] = self.cue
        data["matched_archive_id"] = self.matched_archive_id
        data["matched_label"] = self.matched_label
        return data

    @classmethod
    def from_fsm(cls, data: dict[str, Any] | None) -> SearchVariant | None:
        if not data or not isinstance(data, dict):
            return None
        draft = MachineCardDraft.from_fsm(data)
        if draft is None:
            return None
        mid = data.get("matched_archive_id")
        try:
            mid_i = int(mid) if mid is not None else None
        except (TypeError, ValueError):
            mid_i = None
        cue = data.get("cue")
        cue_s = " ".join(str(cue).strip().split())[:160] if cue else None
        label = data.get("matched_label")
        label_s = str(label).strip()[:32] if label else None
        return cls(
            draft=draft,
            cue=cue_s or None,
            matched_archive_id=mid_i,
            matched_label=label_s or None,
        )


def format_variant_card(variant: SearchVariant, *, index: int, total: int) -> str:
    from app import ui_copy as ui

    d = variant.draft
    load = "свой вес" if d.bodyweight else "внешний вес"
    muscles = format_muscles_ru(d.muscle_groups) or "—"
    machine = (d.machine_name or "").strip() or "—"
    target = (
        f"{d.target_sets}×{d.target_reps_min}-{d.target_reps_max}"
        f" · шаг {d.weight_step:g} кг"
    )
    body = (
        f"{ui.b(d.name)}\n"
        f"<code>{ui.esc(machine)}</code>\n"
        f"💪 {ui.esc(muscles)}\n"
        f"⚖️ {ui.esc(load)} · {ui.ICO_TARGET} {ui.b(target)}"
    )
    if variant.cue:
        body += f"\n💡 {ui.esc(variant.cue)}"
    if variant.matched_label and variant.matched_archive_id:
        body += f"\n📦 Уже есть в {ui.esc(variant.matched_label)}"
    return (
        f"🔎 {ui.b('Вариант')} {index + 1}/{total}\n\n"
        f"{ui.card(body)}"
    )


def format_results_list(query: str, variants: Sequence[SearchVariant]) -> str:
    from app import ui_copy as ui

    lines = [
        f"🔎 {ui.b('Поиск упражнения')}",
        f"<i>«{ui.esc(query)}»</i>",
        "",
    ]
    if not variants:
        lines.append("Ничего не нашёл. Попробуй другую формулировку.")
        return "\n".join(lines)
    lines.append("Выбери карточку:")
    for i, v in enumerate(variants, start=1):
        mark = "📦 " if v.matched_archive_id else ""
        cue = f" — {v.cue}" if v.cue else ""
        lines.append(f"{i}. {mark}{ui.esc(v.draft.name)}{ui.esc(cue)}")
    return "\n".join(lines)


async def _match_existing(
    session: AsyncSession,
    *,
    draft: MachineCardDraft,
    viewer_user_id: int,
    crew_id: int | None,
) -> tuple[int | None, str | None]:
    dups = await find_card_duplicates(
        session,
        name=draft.name,
        machine_name=draft.machine_name,
        viewer_user_id=viewer_user_id,
        crew_id=crew_id,
        muscles=draft.muscle_groups,
    )
    if dups.by_name:
        item = dups.by_name[0]
        label = "Мои" if item.owner_user_id == viewer_user_id else (
            "Архив" if item.owner_user_id is None else "тусовка"
        )
        return item.id, label
    for hit in dups.soft_hits:
        if hit.score >= 0.55 and hit.archive_id is not None and hit.archive is not None:
            item = hit.archive
            label = "Мои" if item.owner_user_id == viewer_user_id else (
                "Архив" if item.owner_user_id is None else "тусовка"
            )
            return item.id, f"{label} · похоже"
    return None, None


async def local_query_matches(
    session: AsyncSession,
    *,
    query: str,
    viewer_user_id: int,
    crew_id: int | None,
    limit: int = 4,
) -> list[SearchVariant]:
    """Cheap local hits from visible archive by name tokens."""
    q = " ".join(query.strip().split()).lower()
    if len(q) < 2:
        return []
    q_key = name_key(query)
    tokens = [t for t in q.replace("-", " ").split() if len(t) >= 2]
    visible = await list_archive_visible(
        session,
        viewer_user_id=viewer_user_id,
        crew_id=crew_id,
        prefer_personal=True,
    )
    scored: list[tuple[float, Any]] = []
    for item in visible:
        name_l = (item.name or "").lower()
        score = 0.0
        if item.name_key == q_key or name_l == q:
            score = 1.0
        elif q in name_l or name_l in q:
            score = 0.85
        elif tokens:
            hits = sum(1 for t in tokens if t in name_l)
            if hits:
                score = 0.4 + 0.4 * (hits / len(tokens))
        if score < 0.4:
            continue
        scored.append((score, item))
    scored.sort(key=lambda x: (-x[0], (x[1].name or "").lower()))
    out: list[SearchVariant] = []
    seen: set[str] = set()
    for _, item in scored[:limit]:
        if item.name_key in seen:
            continue
        seen.add(item.name_key)
        draft = MachineCardDraft(
            name=item.name,
            machine_name=item.machine_name,
            muscle_groups=parse_muscle_groups(item.muscle_groups),
            bodyweight=bool(item.bodyweight) and not bool(getattr(item, "timed", False)),
            timed=bool(getattr(item, "timed", False)),
            target_sets=int(item.target_sets or 3),
            target_reps_min=int(item.target_reps_min or 8),
            target_reps_max=int(item.target_reps_max or 12),
            weight_step=float(item.weight_step or 2.5),
        )
        label = "Мои" if item.owner_user_id == viewer_user_id else (
            "Архив" if item.owner_user_id is None else "тусовка"
        )
        out.append(
            SearchVariant(
                draft=draft,
                cue="уже в каталоге",
                matched_archive_id=item.id,
                matched_label=label,
            )
        )
    return out


async def search_exercises(
    query: str,
    *,
    user_id: int | None = None,
    user_label: str | None = None,
    viewer_user_id: int | None = None,
    crew_id: int | None = None,
    known_cards: Sequence[dict[str, str | None]] | None = None,
) -> tuple[list[SearchVariant], str]:
    """Returns (variants, error). error empty on success (may still be empty list)."""
    q = " ".join((query or "").strip().split())
    if len(q) < 2:
        return [], "Напиши название упражнения, например «Жим гантелей сидя»."

    settings = get_settings()
    if not settings.nn_enabled:
        return [], "ИИ выключен (NN_ENABLED)."
    try:
        if not await is_coach_enabled():
            return [], "ИИ выключен в настройках."
    except Exception:
        return [], "ИИ недоступен."

    pid = await get_active_provider_id()
    spec = get_provider_spec(pid)
    if spec is None or not provider_configured(spec):
        return [], "Провайдер ИИ не настроен."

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
                return [], "Лимит запросов к ИИ на сегодня. Попробуй позже."
    except Exception:
        logger.debug("exercise_search quota check failed", exc_info=True)

    local: list[SearchVariant] = []
    if viewer_user_id is not None:
        try:
            async with SessionLocal() as session:
                local = await local_query_matches(
                    session,
                    query=q,
                    viewer_user_id=viewer_user_id,
                    crew_id=crew_id,
                )
        except Exception:
            logger.debug("exercise_search local match failed", exc_info=True)

    user_text = f"Запрос атлета: «{q}»\nПредложи разновидности этого упражнения."
    known_block = known_cards_prompt_block(known_cards or [])
    if known_block:
        user_text = user_text + "\n\n" + known_block

    used_pid, result = await generate_with_provider(
        system=_SYSTEM,
        user_text=user_text,
        max_tokens=1200,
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
                    logger.debug("exercise_search quota measure failed", exc_info=True)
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
        logger.debug("exercise_search usage log failed", exc_info=True)

    if status == "429":
        invalidate_status_cache()
        if local:
            return local, ""
        return [], "ИИ перегружен (лимит). Попробуй чуть позже."
    if status != "ok" or not result.text:
        if local:
            return local, ""
        return [], "Не удалось найти варианты. Попробуй другую формулировку."

    parsed = extract_json_object(result.text)
    if not parsed:
        if local:
            return local, ""
        return [], "ИИ ответил без JSON. Попробуй ещё раз."

    raw_variants = parsed.get("variants")
    if not isinstance(raw_variants, list):
        raw_variants = [parsed] if parsed.get("name") else []

    ai_variants: list[SearchVariant] = []
    seen_keys: set[str] = {name_key(v.draft.name) for v in local}
    for raw in raw_variants[:8]:
        if not isinstance(raw, dict):
            continue
        draft = normalize_draft(raw)
        if draft is None:
            continue
        key = name_key(draft.name)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        cue_raw = raw.get("cue") or raw.get("notes")
        cue = " ".join(str(cue_raw).strip().split())[:160] if cue_raw else None
        matched_id = None
        matched_label = None
        if viewer_user_id is not None:
            try:
                async with SessionLocal() as session:
                    matched_id, matched_label = await _match_existing(
                        session,
                        draft=draft,
                        viewer_user_id=viewer_user_id,
                        crew_id=crew_id,
                    )
            except Exception:
                logger.debug("exercise_search match failed", exc_info=True)
        ai_variants.append(
            SearchVariant(
                draft=draft,
                cue=cue or None,
                matched_archive_id=matched_id,
                matched_label=matched_label,
            )
        )
        if len(ai_variants) >= 6:
            break

    # Prefer local catalog hits first, then AI variants
    combined = list(local) + ai_variants
    return combined[:8], ""
