"""Admin-chat program edits: ops over a live snapshot → draft dict."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from app.services.program_proposal import (
    add_exercise,
    hashtag_from_name,
)

OPS = (
    "reorder",
    "move_exercise",
    "remove_exercise",
    "rename_exercise",
    "set_targets",
    "add_exercise",
    "rename_day",
    "set_schedule",
)


def program_sig(snapshot: dict[str, Any]) -> str:
    raw = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _norm(s: Any) -> str:
    return " ".join(str(s or "").lower().replace("ё", "е").split())


def _find_day(draft: dict[str, Any], ref: Any) -> tuple[int | None, str | None]:
    templates = draft.get("templates") or []
    if ref is None or ref == "":
        return None, "Нужен day_key."
    for i, t in enumerate(templates):
        if str(t.get("key")) == str(ref):
            return i, None
    q = _norm(ref)
    hits = [i for i, t in enumerate(templates) if q and q in _norm(t.get("name"))]
    if len(hits) == 1:
        return hits[0], None
    if not hits:
        return None, f"День «{ref}» не найден."
    return None, f"День «{ref}» неоднозначен."


def _find_ex(
    draft: dict[str, Any], ref: Any, day_ref: Any = None
) -> tuple[int | None, int | None, str | None]:
    templates = draft.get("templates") or []
    scope = range(len(templates))
    if day_ref not in (None, ""):
        ti, err = _find_day(draft, day_ref)
        if err:
            return None, None, err
        scope = [ti]
    for ti in scope:
        for ei, ex in enumerate(templates[ti].get("exercises") or []):
            if str(ex.get("key")) == str(ref):
                return ti, ei, None
    q = _norm(ref)
    exact: list[tuple[int, int]] = []
    partial: list[tuple[int, int]] = []
    for ti in scope:
        for ei, ex in enumerate(templates[ti].get("exercises") or []):
            name = _norm(ex.get("name"))
            if not q:
                continue
            if name == q:
                exact.append((ti, ei))
            elif q in name:
                partial.append((ti, ei))
    hits = exact or partial
    if len(hits) == 1:
        return hits[0][0], hits[0][1], None
    if not hits:
        return None, None, f"Упражнение «{ref}» не найдено."
    return None, None, f"Упражнение «{ref}» неоднозначно — укажи ex_key или day_key."


def _renumber(draft: dict[str, Any]) -> None:
    for t in draft.get("templates") or []:
        for i, ex in enumerate(t.get("exercises") or []):
            ex["position"] = i


def _int(v: Any, default: int | None = None) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def apply_ops(
    snapshot: dict[str, Any], ops: list[dict[str, Any]]
) -> tuple[dict[str, Any], list[str]]:
    """Return (new_draft, errors). Snapshot is not mutated."""
    draft = copy.deepcopy(snapshot)
    errors: list[str] = []
    for n, op in enumerate(ops or [], start=1):
        if not isinstance(op, dict):
            errors.append(f"#{n}: не объект")
            continue
        kind = str(op.get("op") or "").strip()
        err: str | None = None
        if kind == "reorder":
            ti, err = _find_day(draft, op.get("day_key"))
            if err is None:
                exs = list(draft["templates"][ti].get("exercises") or [])
                order = op.get("order") or []
                picked: list[dict[str, Any]] = []
                for ref in order:
                    _, ei, e2 = _find_ex(
                        {"templates": [{"exercises": exs}]}, ref
                    )
                    if e2:
                        err = e2
                        break
                    ex = exs[ei]
                    if any(ex is p for p in picked):
                        continue
                    picked.append(ex)
                if err is None:
                    rest = [e for e in exs if not any(e is p for p in picked)]
                    draft["templates"][ti]["exercises"] = picked + rest
        elif kind == "move_exercise":
            ti, ei, err = _find_ex(draft, op.get("ex_key"), op.get("from_day_key"))
            if err is None:
                to_ti = ti
                if op.get("to_day_key") not in (None, ""):
                    to_ti, err = _find_day(draft, op.get("to_day_key"))
            if err is None:
                ex = draft["templates"][ti]["exercises"].pop(ei)
                dest = draft["templates"][to_ti].setdefault("exercises", [])
                pos = _int(op.get("position"))
                idx = len(dest) if pos is None else max(0, min(len(dest), pos - 1))
                dest.insert(idx, ex)
        elif kind == "remove_exercise":
            ti, ei, err = _find_ex(draft, op.get("ex_key"), op.get("day_key"))
            if err is None:
                draft["templates"][ti]["exercises"].pop(ei)
        elif kind == "rename_exercise":
            ti, ei, err = _find_ex(draft, op.get("ex_key"), op.get("day_key"))
            name = str(op.get("name") or "").strip()
            if err is None and len(name) < 2:
                err = "Короткое название."
            if err is None:
                draft["templates"][ti]["exercises"][ei]["name"] = name[:128]
        elif kind == "set_targets":
            ti, ei, err = _find_ex(draft, op.get("ex_key"), op.get("day_key"))
            if err is None:
                ex = draft["templates"][ti]["exercises"][ei]
                sets = _int(op.get("sets"), ex.get("target_sets"))
                rmin = _int(op.get("reps_min"), ex.get("target_reps_min"))
                rmax = _int(op.get("reps_max"), ex.get("target_reps_max"))
                try:
                    step = float(op.get("step") or ex.get("weight_step") or 2.5)
                except (TypeError, ValueError):
                    step = float(ex.get("weight_step") or 2.5)
                if not (1 <= sets <= 20 and 1 <= rmin <= rmax <= 100 and 0 < step <= 100):
                    err = "Недопустимые цели."
                else:
                    ex["target_sets"] = sets
                    ex["target_reps_min"] = rmin
                    ex["target_reps_max"] = rmax
                    ex["weight_step"] = step
        elif kind == "add_exercise":
            ti, err = _find_day(draft, op.get("day_key"))
            if err is None:
                sets = _int(op.get("sets"), 3)
                rmin = _int(op.get("reps_min"), 8)
                rmax = _int(op.get("reps_max"), max(rmin, 12))
                try:
                    step = float(op.get("step") or 2.5)
                except (TypeError, ValueError):
                    step = 2.5
                err = add_exercise(
                    draft, ti, str(op.get("name") or ""), sets, rmin, rmax, step
                )
                pos = _int(op.get("position"))
                if err is None and pos is not None:
                    exs = draft["templates"][ti]["exercises"]
                    ex = exs.pop()
                    exs.insert(max(0, min(len(exs), pos - 1)), ex)
        elif kind == "rename_day":
            ti, err = _find_day(draft, op.get("day_key"))
            name = str(op.get("name") or "").strip()
            if err is None and len(name) < 2:
                err = "Короткое название."
            if err is None:
                draft["templates"][ti]["name"] = name[:128]
                draft["templates"][ti]["hashtag"] = hashtag_from_name(name)
        elif kind == "set_schedule":
            wd = _int(op.get("weekday"))
            if wd is None or not (0 <= wd <= 6):
                err = "weekday 0–6."
            else:
                ref = op.get("day_key")
                if ref in (None, "", "rest", "null"):
                    draft["schedule"][str(wd)] = None
                else:
                    ti, err = _find_day(draft, ref)
                    if err is None:
                        draft["schedule"][str(wd)] = draft["templates"][ti].get("key")
        else:
            err = f"неизвестный op «{kind}»"
        if err:
            errors.append(f"#{n} {kind}: {err}")
    _renumber(draft)
    return draft, errors
