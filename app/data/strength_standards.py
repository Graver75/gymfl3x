"""Default strength standards (BW ratios or reps). Admin edits live in SQLite.

10 levels: 1 = humiliating floor, 10 = immortal ceiling.
Shape: L2–L6 (Планктон…Зверь) stay close and reachable; L7+ (Чемпион…) harden sharply.
Each exercise seeds from two anchors: l2 (group median entry) and top (level 10).
"""

from __future__ import annotations

from typing import Any

STANDARDS_VERSION = 4
SETTING_STANDARDS_VERSION = "strength_standards_version"

# Relative step sizes for transitions 2→3 … 9→10; normalized to hit `top`.
# Easy through Зверь (…→6), hard wall from Чемпион (6→7) upward.
_STEP_WEIGHTS = (0.50, 0.55, 0.60, 0.70, 2.20, 2.40, 2.60, 2.80)
_FEMALE_RATIO = 0.72
_FEMALE_REPS = 0.85


def _ladder(l2: float, top: float) -> tuple[float, ...]:
    """Build 10 strictly increasing thresholds from entry (L2) and ceiling (L10)."""
    l2 = float(l2)
    top = float(top)
    if top <= l2:
        raise ValueError("top must be > l2")
    l1 = round(l2 * 0.85, 3)
    span = top - l2
    wsum = sum(_STEP_WEIGHTS)
    vals = [l1, round(l2, 3)]
    acc = 0.0
    for w in _STEP_WEIGHTS:
        acc += w
        vals.append(round(l2 + span * (acc / wsum), 3))
    # Force exact top and enforce strict increase
    vals[-1] = round(top, 3)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(max(v, out[-1] + 0.01))
    out[-1] = max(round(top, 3), out[-2] + 0.01)
    return tuple(round(x, 3) for x in out)


def _pair_ratio(l2: float, top: float) -> tuple[tuple[float, ...], tuple[float, ...]]:
    male = _ladder(l2, top)
    female = _ladder(round(l2 * _FEMALE_RATIO, 3), round(top * _FEMALE_RATIO, 3))
    return male, female


def _pair_reps(l2: float, top: float) -> tuple[tuple[float, ...], tuple[float, ...]]:
    male = _ladder(l2, top)
    female = _ladder(round(l2 * _FEMALE_REPS, 3), round(top * _FEMALE_REPS, 3))
    return male, female


# --- Male anchors (l2 / top). Female derived. ---
LAT_M, LAT_F = _pair_ratio(0.80, 1.90)
LAT_NARROW_M, LAT_NARROW_F = _pair_ratio(0.76, 1.80)
# Plate-loaded independent-arm pulldown: logged per arm, so ~half a cable stack.
LAT_LEVER_M, LAT_LEVER_F = _pair_ratio(0.40, 1.05)
ROW_M, ROW_F = _pair_ratio(0.62, 1.60)
PULLOVER_M, PULLOVER_F = _pair_ratio(1.00, 2.60)
CHEST_HS_M, CHEST_HS_F = _pair_ratio(0.24, 1.30)
OHP_HS_M, OHP_HS_F = _pair_ratio(0.19, 1.00)
PECK_M, PECK_F = _pair_ratio(0.30, 1.25)
CURL_M, CURL_F = _pair_ratio(0.29, 1.00)
HAMMER_CURL_M, HAMMER_CURL_F = _pair_ratio(0.12, 0.60)
TRI_ROPE_M, TRI_ROPE_F = _pair_ratio(0.22, 0.95)
TRI_BAR_M, TRI_BAR_F = _pair_ratio(0.28, 1.05)
FOREARM_REV_M, FOREARM_REV_F = _pair_ratio(0.22, 0.95)
FOREARM_M, FOREARM_F = _pair_ratio(0.14, 0.70)
LEGPRESS_M, LEGPRESS_F = _pair_ratio(1.60, 5.50)
CURL_LEG_M, CURL_LEG_F = _pair_ratio(0.40, 1.70)
CALF_M, CALF_F = _pair_ratio(0.70, 3.00)
RAISE_M, RAISE_F = _pair_ratio(0.09, 0.50)
CRUNCH_M, CRUNCH_F = _pair_reps(14, 80)
LEGLIFT_M, LEGLIFT_F = _pair_reps(14, 60)

# Default for unknown isolation (sync_standards_from_catalog)
DEFAULT_ISOLATION_MALE, DEFAULT_ISOLATION_FEMALE = _pair_ratio(0.18, 0.75)

SEED: dict[str, dict[str, Any]] = {
    "верхняя тяга палка": {
        "name": "Верхняя тяга палка",
        "mode": "ratio",
        "male": LAT_M,
        "female": LAT_F,
    },
    "верхняя тяга узкий хват": {
        "name": "Верхняя тяга узкий хват",
        "mode": "ratio",
        "male": LAT_NARROW_M,
        "female": LAT_NARROW_F,
    },
    "верхняя тяга рычажная": {
        "name": "Верхняя тяга рычажная",
        "mode": "ratio",
        "male": LAT_LEVER_M,
        "female": LAT_LEVER_F,
        "needs_review": True,
    },
    "тяга горизонтального блока": {
        "name": "Тяга горизонтального блока",
        "mode": "ratio",
        "male": ROW_M,
        "female": ROW_F,
    },
    "жим ногами": {
        "name": "Жим ногами",
        "mode": "ratio",
        "male": LEGPRESS_M,
        "female": LEGPRESS_F,
        "needs_review": True,
    },
    "hammer strength верхняя грудь": {
        "name": "Hammer Strength верхняя грудь",
        "mode": "ratio",
        "male": CHEST_HS_M,
        "female": CHEST_HS_F,
    },
    "hammer strength плечи": {
        "name": "Hammer Strength плечи",
        "mode": "ratio",
        "male": OHP_HS_M,
        "female": OHP_HS_F,
    },
    "хаммер": {
        "name": "Хаммер",
        "mode": "ratio",
        "male": CHEST_HS_M,
        "female": CHEST_HS_F,
        "needs_review": True,
    },
    "хаммер плечи": {
        "name": "Хаммер плечи",
        "mode": "ratio",
        "male": OHP_HS_M,
        "female": OHP_HS_F,
    },
    "хаммер пуловер": {
        "name": "Хаммер пуловер",
        "mode": "ratio",
        "male": PULLOVER_M,
        "female": PULLOVER_F,
    },
    "бабочка": {
        "name": "Бабочка",
        "mode": "ratio",
        "male": PECK_M,
        "female": PECK_F,
    },
    "обабочка": {
        "name": "Обабочка",
        "mode": "ratio",
        "male": PECK_M,
        "female": PECK_F,
        "needs_review": True,
    },
    "бицепс": {
        "name": "Бицепс",
        "mode": "ratio",
        "male": CURL_M,
        "female": CURL_F,
    },
    "молоточки": {
        "name": "Молоточки",
        "mode": "ratio",
        "male": HAMMER_CURL_M,
        "female": HAMMER_CURL_F,
    },
    "трицепс канат": {
        "name": "Трицепс канат",
        "mode": "ratio",
        "male": TRI_ROPE_M,
        "female": TRI_ROPE_F,
    },
    "трицепс палка": {
        "name": "Трицепс палка",
        "mode": "ratio",
        "male": TRI_BAR_M,
        "female": TRI_BAR_F,
    },
    "махи": {
        "name": "Махи",
        "mode": "ratio",
        "male": RAISE_M,
        "female": RAISE_F,
    },
    "сгибания ног": {
        "name": "Сгибания ног",
        "mode": "ratio",
        "male": CURL_LEG_M,
        "female": CURL_LEG_F,
    },
    "крикры": {
        "name": "Крикры",
        "mode": "ratio",
        "male": CALF_M,
        "female": CALF_F,
        "needs_review": True,
    },
    "икры": {
        "name": "Икры",
        "mode": "ratio",
        "male": CALF_M,
        "female": CALF_F,
    },
    "скручивания": {
        "name": "Скручивания",
        "mode": "reps",
        "male": CRUNCH_M,
        "female": CRUNCH_F,
    },
    "подъём ног к корпусу": {
        "name": "Подъём ног к корпусу",
        "mode": "reps",
        "male": LEGLIFT_M,
        "female": LEGLIFT_F,
    },
    "суперсет предплечья": {
        "name": "Суперсет предплечья",
        "mode": "ratio",
        "male": FOREARM_REV_M,
        "female": FOREARM_REV_F,
        "needs_review": True,
    },
    "предплечья обратный хват": {
        "name": "Предплечья обратный хват",
        "mode": "ratio",
        "male": FOREARM_REV_M,
        "female": FOREARM_REV_F,
    },
    "предплечья прямой хват": {
        "name": "Предплечья прямой хват",
        "mode": "ratio",
        "male": FOREARM_M,
        "female": FOREARM_F,
    },
}

# Alias keys resolve to canonical standards; duplicate rows are removed on reseed.
ALIASES: dict[str, str] = {
    "обабочка": "бабочка",
    "крикры": "икры",
    "hammer strength плечи": "хаммер плечи",
}

# Rows that only exist as aliases — drop from DB on reseed
ALIAS_ONLY_KEYS = frozenset(ALIASES.keys())
