"""Catalog of muscle groups for exercises (multi-select, first = primary).

Catalog is intentionally complete for gym programming — includes groups that
may have no exercises assigned yet.
"""

from __future__ import annotations

import json
from typing import Any, Sequence

# Stable keys + RU labels. Order within ZONE is display order.
MUSCLE_GROUPS: list[tuple[str, str]] = [
    # Chest
    ("chest", "Грудь"),
    ("upper_chest", "Верх груди"),
    ("mid_chest", "Середина груди"),
    ("lower_chest", "Низ груди"),
    ("inner_chest", "Внутренняя грудь"),
    # Back
    ("lats", "Широчайшие"),
    ("upper_back", "Верх спины / ромбовидные"),
    ("traps_upper", "Верх трапеций"),
    ("traps_mid", "Средние трапеции"),
    ("traps_lower", "Низ трапеций"),
    ("lower_back", "Разгибатели спины"),
    ("teres", "Круглая мышца спины"),
    # Shoulders
    ("front_delt", "Передняя дельта"),
    ("side_delt", "Средняя дельта"),
    ("rear_delt", "Задняя дельта"),
    ("rotator_cuff", "Вращательная манжета"),
    # Arms
    ("biceps", "Бицепс"),
    ("brachialis", "Брахиалис"),
    ("brachioradialis", "Брахиорадиалис"),
    ("triceps", "Трицепс"),
    ("forearms", "Предплечья"),
    ("wrist_flexors", "Сгибатели запястья"),
    ("wrist_extensors", "Разгибатели запястья"),
    ("grip", "Хват / кисти"),
    # Legs
    ("quads", "Квадрицепс"),
    ("hamstrings", "Бицепс бедра"),
    ("glutes", "Ягодицы"),
    ("glute_med", "Средняя ягодичная"),
    ("adductors", "Приводящие"),
    ("abductors", "Отводящие"),
    ("hip_external", "Наружные ротаторы бедра"),
    ("calves", "Икры (камбаловидная/икроножная)"),
    ("soleus", "Камбаловидная"),
    ("tibialis", "Передняя большеберцовая"),
    # Core / misc
    ("abs", "Прямая живота"),
    ("obliques", "Косые"),
    ("transverse_abs", "Поперечная живота"),
    ("hip_flexors", "Сгибатели бедра"),
    ("iliopsoas", "Подвздошно-поясничная"),
    ("serratus", "Передняя зубчатая"),
    ("neck", "Шея"),
    ("core", "Кор / стабилизаторы"),
    ("cardio", "Кардио / общая выносливость"),
]

MUSCLE_BY_KEY: dict[str, str] = {k: lab for k, lab in MUSCLE_GROUPS}
MUSCLE_KEYS: list[str] = [k for k, _ in MUSCLE_GROUPS]
MUSCLE_KEY_INDEX: dict[str, int] = {k: i for i, k in enumerate(MUSCLE_KEYS)}

# Zones for admin keyboard pagination
MUSCLE_ZONES: list[tuple[str, list[str]]] = [
    (
        "Грудь",
        ["chest", "upper_chest", "mid_chest", "lower_chest", "inner_chest"],
    ),
    (
        "Спина",
        [
            "lats",
            "upper_back",
            "traps_upper",
            "traps_mid",
            "traps_lower",
            "lower_back",
            "teres",
        ],
    ),
    (
        "Плечи",
        ["front_delt", "side_delt", "rear_delt", "rotator_cuff"],
    ),
    (
        "Руки",
        [
            "biceps",
            "brachialis",
            "brachioradialis",
            "triceps",
            "forearms",
            "wrist_flexors",
            "wrist_extensors",
            "grip",
        ],
    ),
    (
        "Ноги",
        [
            "quads",
            "hamstrings",
            "glutes",
            "glute_med",
            "adductors",
            "abductors",
            "hip_external",
            "calves",
            "soleus",
            "tibialis",
        ],
    ),
    (
        "Кор",
        [
            "abs",
            "obliques",
            "transverse_abs",
            "hip_flexors",
            "iliopsoas",
            "serratus",
            "neck",
            "core",
            "cardio",
        ],
    ),
]


def normalize_muscle_keys(keys: Sequence[str] | None) -> list[str]:
    """Keep valid unique keys; preserve first-seen order (first = primary)."""
    if not keys:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in keys:
        k = str(raw or "").strip().lower()
        if k not in MUSCLE_BY_KEY or k in seen:
            continue
        seen.add(k)
        out.append(k)
    return out


def parse_muscle_groups(raw: str | None) -> list[str]:
    if not raw or not str(raw).strip():
        return []
    text = str(raw).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = [p.strip() for p in text.split(",") if p.strip()]
    if not isinstance(data, list):
        return []
    return normalize_muscle_keys([str(x) for x in data])


def serialize_muscle_groups(keys: Sequence[str] | None) -> str | None:
    norm = normalize_muscle_keys(keys)
    if not norm:
        return None
    return json.dumps(norm, ensure_ascii=False)


def muscle_labels(keys: Sequence[str] | None) -> list[str]:
    return [MUSCLE_BY_KEY[k] for k in normalize_muscle_keys(keys) if k in MUSCLE_BY_KEY]


def format_muscles_ru(keys: Sequence[str] | None, *, empty: str = "—") -> str:
    labs = muscle_labels(keys)
    if not labs:
        return empty
    if len(labs) == 1:
        return labs[0]
    return labs[0] + " · " + ", ".join(labs[1:])


def muscles_payload(keys: Sequence[str] | None) -> list[dict[str, Any]]:
    """Compact AI-facing list: [{k, label}, ...] primary first."""
    return [{"k": k, "label": MUSCLE_BY_KEY[k]} for k in normalize_muscle_keys(keys)]


# Seed map: exercise display name → muscle keys (first = primary)
SEED_MUSCLES_BY_NAME: dict[str, list[str]] = {
    "Hammer Strength верхняя грудь": ["upper_chest", "front_delt", "triceps"],
    "Hammer Strength  плечи": ["front_delt", "side_delt", "triceps"],
    "Хаммер плечи": ["front_delt", "side_delt", "triceps"],
    "Бабочка": ["chest"],
    "Обабочка": ["rear_delt", "upper_back"],
    "Бицепс": ["biceps"],
    "Молоточки": ["brachialis", "biceps", "forearms"],
    "Трицепс канат": ["triceps"],
    "Трицепс палка": ["triceps"],
    "Верхняя тяга палка": ["lats", "upper_back", "biceps"],
    "Верхняя тяга узкий хват": ["lats", "upper_back", "biceps"],
    "Верхняя тяга рычажная": ["lats", "upper_back", "biceps"],
    "Тяга горизонтального блока": ["lats", "upper_back", "biceps"],
    "Хаммер пуловер": ["lats", "chest", "serratus"],
    "Крикры": ["calves"],
    "Махи": ["side_delt"],
    "Трапеции": ["traps_upper", "traps_mid"],
    "Предплечья обратный хват": ["forearms", "wrist_flexors"],
    "Предплечья прямой хват": ["forearms", "wrist_extensors"],
    "Жим ногами": ["quads", "glutes"],
    "Сгибания ног": ["hamstrings"],
    "Скручивания": ["abs"],
    "Подъём ног к корпусу": ["abs", "hip_flexors"],
}
