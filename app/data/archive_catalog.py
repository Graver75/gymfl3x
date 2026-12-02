"""Extended exercise archive catalog (seed into exercise_archive only).

Existing program templates are not modified by the seed service except when
filling machine/muscles on names that already exist in templates (by name).
"""

from __future__ import annotations

from typing import Any, Iterator

# Force-correct existing rows (overwrite machine and/or muscles even if set).
ARCHIVE_FIXES: list[dict[str, Any]] = [
    {
        "name": "Бицепс",
        "machine_name": "Скамья Скотта",
        "muscles": ["biceps"],
        "force_machine": True,
        "force_muscles": False,  # already biceps
    },
    {
        "name": "Жим ногами",
        "machine_name": "Жим ногами 45°",
        "muscles": ["quads", "glutes"],
        "force_machine": True,
        "force_muscles": False,
    },
    {
        "name": "Крикры",
        "machine_name": "Икры стоя (тренажёр)",
        "muscles": ["calves"],
        "force_machine": True,
        "force_muscles": True,  # was wrongly side_delt
    },
    {
        "name": "Махи",
        "machine_name": "Гантели стоя · вес на одну руку",
        "muscles": ["side_delt"],
        "force_machine": True,
        "force_muscles": True,
    },
    {
        "name": "Суперсет предплечья",
        "machine_name": "сгибание штанги запястьям на скамейке — обратный + прямой хват",
        "muscles": ["forearms", "wrist_flexors", "wrist_extensors"],
        "force_machine": False,  # fill if empty
        "force_muscles": True,
    },
    {
        "name": "Хаммер пуловер",
        "machine_name": "Hammer Strength pullover",
        "muscles": ["lats", "serratus"],
        "force_machine": True,  # fix Strangth typo
        "force_muscles": False,
    },
]


def _ex(
    name: str,
    *,
    machine: str | None,
    muscles: list[str],
    sets: int = 3,
    reps_min: int = 8,
    reps_max: int = 12,
    step: float = 2.5,
    bodyweight: bool = False,
    timed: bool = False,
) -> dict[str, Any]:
    if timed:
        bodyweight = False
    return {
        "name": name,
        "machine_name": machine,
        "muscles": muscles,
        "target_sets": sets,
        "target_reps_min": reps_min,
        "target_reps_max": reps_max,
        "weight_step": step,
        "bodyweight": bodyweight,
        "timed": timed,
    }


# New archive entries (skip if name_key already exists).
ARCHIVE_NEW: list[dict[str, Any]] = [
    # --- Chest ---
    _ex("Жим штанги лёжа", machine="Скамья горизонтальная · штанга", muscles=["chest", "front_delt", "triceps"], sets=4, reps_min=6, reps_max=10),
    _ex("Жим штанги наклон", machine="Скамья наклонная 30–45° · штанга", muscles=["upper_chest", "front_delt", "triceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Жим штанги вниз", machine="Скамья decline · штанга", muscles=["lower_chest", "triceps", "front_delt"], sets=3, reps_min=8, reps_max=12),
    _ex("Жим гантелей лёжа", machine="Скамья горизонтальная · гантели · вес на одну руку", muscles=["chest", "front_delt", "triceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Жим гантелей наклон", machine="Скамья наклонная · гантели · вес на одну руку", muscles=["upper_chest", "front_delt", "triceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Разведения гантелей", machine="Скамья горизонтальная · гантели · вес на одну руку", muscles=["chest"], sets=3, reps_min=10, reps_max=15),
    _ex("Разведения гантелей наклон", machine="Скамья наклонная · гантели · вес на одну руку", muscles=["upper_chest"], sets=3, reps_min=10, reps_max=15),
    _ex("Кроссовер", machine="Crossover / блочная рама", muscles=["chest", "inner_chest"], sets=3, reps_min=12, reps_max=15),
    _ex("Отжимания на брусьях", machine="Брусья", muscles=["chest", "triceps", "front_delt"], sets=3, reps_min=8, reps_max=15, bodyweight=True),
    _ex("Жим в тренажёре сидя", machine="Chest Press machine", muscles=["chest", "front_delt", "triceps"], sets=3, reps_min=8, reps_max=12),
    # --- Back ---
    _ex("Тяга штанги в наклоне", machine="Штанга · хват сверху", muscles=["lats", "upper_back", "biceps"], sets=4, reps_min=6, reps_max=10),
    _ex("Тяга гантели в наклоне", machine="Гантель · вес на одну руку", muscles=["lats", "upper_back", "biceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Тяга Т-грифа", machine="T-bar row", muscles=["lats", "upper_back", "biceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Тяга верхнего блока широким", machine="Тяга верхнего блока · широкая рукоять", muscles=["lats", "upper_back", "biceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Пуловер на блоке", machine="Верхний блок · прямая рукоять", muscles=["lats", "serratus"], sets=3, reps_min=10, reps_max=15),
    _ex("Гиперэкстензия", machine="Roman chair / hyperextension", muscles=["lower_back", "glutes", "hamstrings"], sets=3, reps_min=12, reps_max=20, bodyweight=True),
    _ex("Good morning", machine="Штанга на плечах", muscles=["lower_back", "hamstrings", "glutes"], sets=3, reps_min=8, reps_max=12),
    _ex("Тяга вниз узким нейтральным", machine="Тяга верхнего блока · V-рукоять", muscles=["lats", "biceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Верхняя тяга рычажная", machine="Рычажная вертикальная тяга · независимые рычаги · вес на одну руку", muscles=["lats", "upper_back", "biceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Шраги со штангой", machine="Штанга", muscles=["traps_upper"], sets=3, reps_min=10, reps_max=15),
    _ex("Шраги с гантелями", machine="Гантели · вес на одну руку", muscles=["traps_upper"], sets=3, reps_min=10, reps_max=15),
    # --- Shoulders ---
    _ex("Армейский жим штанги", machine="Стоя или сидя · штанга", muscles=["front_delt", "side_delt", "triceps"], sets=4, reps_min=6, reps_max=10),
    _ex("Армейский жим гантелей", machine="Сидя · гантели · вес на одну руку", muscles=["front_delt", "side_delt", "triceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Махи в наклоне", machine="Гантели в наклоне · вес на одну руку", muscles=["rear_delt", "upper_back"], sets=3, reps_min=12, reps_max=20),
    _ex("Подъёмы вперёд", machine="Гантели · вес на одну руку", muscles=["front_delt"], sets=3, reps_min=10, reps_max=15),
    _ex("Жим Арнольда", machine="Сидя · гантели · вес на одну руку", muscles=["front_delt", "side_delt", "triceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Face pull", machine="Канат на верхнем блоке", muscles=["rear_delt", "rotator_cuff", "upper_back"], sets=3, reps_min=12, reps_max=20),
    # --- Arms ---
    _ex("Сгибания штанги", machine="Штанга / EZ-гриф стоя", muscles=["biceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Сгибания гантелей", machine="Гантели стоя · вес на одну руку", muscles=["biceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Концентрированные сгибания", machine="Гантель сидя · вес на одну руку", muscles=["biceps"], sets=3, reps_min=10, reps_max=15),
    _ex("Французский жим", machine="EZ-гриф лёжа или сидя", muscles=["triceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Разгибания одной рукой на блоке", machine="Верхний блок · вес на одну руку", muscles=["triceps"], sets=3, reps_min=10, reps_max=15),
    _ex("Отжимания от скамьи на трицепс", machine="Скамья", muscles=["triceps", "chest"], sets=3, reps_min=10, reps_max=20, bodyweight=True),
    _ex("Обратные сгибания", machine="Штанга хват сверху", muscles=["brachioradialis", "forearms", "biceps"], sets=3, reps_min=10, reps_max=15),
    # --- Legs ---
    _ex("Приседания со штангой", machine="Стойка / штанга на спине", muscles=["quads", "glutes", "core"], sets=4, reps_min=6, reps_max=10),
    _ex("Фронтальные приседания", machine="Штанга на груди", muscles=["quads", "core", "glutes"], sets=3, reps_min=6, reps_max=10),
    _ex("Гоблет-приседания", machine="Гантель / гиря у груди", muscles=["quads", "glutes", "core"], sets=3, reps_min=10, reps_max=15),
    _ex("Гакк-приседания", machine="Hack squat machine", muscles=["quads", "glutes"], sets=3, reps_min=8, reps_max=12),
    _ex("Разгибания ног", machine="Leg extension", muscles=["quads"], sets=3, reps_min=10, reps_max=15),
    _ex("Румынская тяга", machine="Штанга или гантели", muscles=["hamstrings", "glutes", "lower_back"], sets=3, reps_min=8, reps_max=12),
    _ex("Становая тяга", machine="Штанга", muscles=["hamstrings", "glutes", "lower_back", "traps_upper"], sets=3, reps_min=3, reps_max=6, step=5.0),
    _ex("Тяга сумо", machine="Штанга · широкая стойка", muscles=["glutes", "quads", "adductors", "hamstrings"], sets=3, reps_min=5, reps_max=8, step=5.0),
    _ex("Выпады", machine="Гантели · вес на одну руку или штанга", muscles=["quads", "glutes"], sets=3, reps_min=8, reps_max=12),
    _ex("Болгарские выпады", machine="Задняя нога на скамье · гантели", muscles=["quads", "glutes"], sets=3, reps_min=8, reps_max=12),
    _ex("Ягодичный мост", machine="Скамья · штанга или вес тела", muscles=["glutes", "hamstrings"], sets=3, reps_min=10, reps_max=15),
    _ex("Hip thrust", machine="Скамья · штанга на бёдрах", muscles=["glutes", "hamstrings"], sets=3, reps_min=8, reps_max=12),
    _ex("Сведение ног", machine="Hip adduction machine", muscles=["adductors"], sets=3, reps_min=12, reps_max=20),
    _ex("Разведение ног", machine="Hip abduction machine", muscles=["abductors", "glute_med"], sets=3, reps_min=12, reps_max=20),
    _ex("Икры сидя", machine="Seated calf raise", muscles=["soleus", "calves"], sets=3, reps_min=12, reps_max=20),
    _ex("Икры в жиме ногами", machine="Жим ногами 45° · носки", muscles=["calves"], sets=3, reps_min=12, reps_max=20),
    _ex("Приседания в Смите", machine="Машина Смита", muscles=["quads", "glutes"], sets=3, reps_min=8, reps_max=12),
    # --- Core ---
    _ex("Планка", machine="Пол", muscles=["core", "abs", "transverse_abs"], sets=3, reps_min=30, reps_max=60, timed=True, step=0),
    _ex("Скручивания на полу", machine="Пол / мат", muscles=["abs"], sets=3, reps_min=15, reps_max=25, bodyweight=True, step=0),
    _ex("Bicycle crunch", machine="Пол / мат", muscles=["abs", "obliques"], sets=3, reps_min=15, reps_max=25, bodyweight=True, step=0),
    _ex("Russian twist", machine="Пол · диск или медбол", muscles=["obliques", "abs"], sets=3, reps_min=12, reps_max=20),
    _ex("Колесо", machine="Ab wheel", muscles=["abs", "core", "lats"], sets=3, reps_min=8, reps_max=15, bodyweight=True, step=0),
    _ex("Подъём коленей в висе", machine="Турник / captain chair", muscles=["abs", "hip_flexors"], sets=3, reps_min=10, reps_max=20, bodyweight=True, step=0),
    _ex("Боковая планка", machine="Пол", muscles=["obliques", "core"], sets=3, reps_min=20, reps_max=45, timed=True, step=0),
    # --- Misc ---
    _ex("Прогулка фермера", machine="Гантели / гири · вес на одну руку", muscles=["forearms", "grip", "traps_upper", "core"], sets=3, reps_min=20, reps_max=40),
    _ex("Band pull-apart", machine="Резиновая лента", muscles=["rear_delt", "upper_back"], sets=3, reps_min=15, reps_max=25, bodyweight=True, step=0),
    _ex("Жим ногами горизонтальный", machine="Horizontal / seated leg press", muscles=["quads", "glutes"], sets=3, reps_min=10, reps_max=15),
    _ex("Тяга нижнего блока к поясу", machine="Горизонтальный блок · узкая рукоять", muscles=["lats", "upper_back", "biceps"], sets=3, reps_min=8, reps_max=12),
    _ex("Отведения на заднюю дельту в тренажёре", machine="Rear delt machine / pec deck reverse", muscles=["rear_delt"], sets=3, reps_min=12, reps_max=20),
]


def iter_fixes() -> Iterator[dict[str, Any]]:
    yield from ARCHIVE_FIXES


def iter_new_catalog() -> Iterator[dict[str, Any]]:
    yield from ARCHIVE_NEW


def iter_catalog() -> Iterator[dict[str, Any]]:
    """All seed rows: fixes first, then new catalog entries."""
    yield from ARCHIVE_FIXES
    yield from ARCHIVE_NEW
