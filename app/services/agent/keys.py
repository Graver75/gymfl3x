"""Stable draft keys → indices for program_proposal mutators.

Also resolves human names («День спины», «Хаммер плечи») because models
often pass names instead of keys like ``id:12``.
"""

from __future__ import annotations

from typing import Any

from app.services.archive import name_key as _nk


def _clean(raw: str | None) -> str:
    if raw is None:
        return ""
    return str(raw).strip().strip("«»\"'")


def template_index(draft: dict[str, Any], key: str | None) -> int | None:
    key = _clean(key)
    if not key:
        return None
    templates = draft.get("templates") or []
    for i, tpl in enumerate(templates):
        if tpl.get("key") == key:
            return i
    want = _nk(key)
    for i, tpl in enumerate(templates):
        if _nk(str(tpl.get("name") or "")) == want:
            return i
    # Soft: unique substring match
    hits = [
        i
        for i, tpl in enumerate(templates)
        if want and want in _nk(str(tpl.get("name") or ""))
    ]
    if len(hits) == 1:
        return hits[0]
    return None


def exercise_index(
    draft: dict[str, Any], day_key: str | None, ex_key: str | None
) -> tuple[int, int] | None:
    ex_key = _clean(ex_key)
    if not ex_key:
        return None
    ti = template_index(draft, day_key)
    if ti is not None:
        found = _ex_in_template(draft["templates"][ti], ex_key)
        if found is not None:
            return ti, found
    # Global by key / name
    for i, tpl in enumerate(draft.get("templates") or []):
        j = _ex_in_template(tpl, ex_key)
        if j is not None:
            return i, j
    return None


def _ex_in_template(tpl: dict[str, Any], ex_key: str) -> int | None:
    exercises = tpl.get("exercises") or []
    for j, ex in enumerate(exercises):
        if ex.get("key") == ex_key:
            return j
    want = _nk(ex_key)
    for j, ex in enumerate(exercises):
        if _nk(str(ex.get("name") or "")) == want:
            return j
    hits = [
        j
        for j, ex in enumerate(exercises)
        if want and want in _nk(str(ex.get("name") or ""))
    ]
    if len(hits) == 1:
        return hits[0]
    return None


def find_exercise(
    draft: dict[str, Any], ex_key: str
) -> tuple[int, int, dict[str, Any]] | None:
    idx = exercise_index(draft, None, ex_key)
    if idx is None:
        return None
    ti, ei = idx
    return ti, ei, draft["templates"][ti]["exercises"][ei]
