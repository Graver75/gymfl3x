"""Lean always-on athlete context for the agent chat (numbers come from tools)."""

from __future__ import annotations

from typing import Any

AGENT_DM_JSON_CAP = 6_000
AGENT_GROUP_JSON_CAP = 9_000

_STATE_MAX = 25
_GROUP_STATE_MAX = 12
_LAST_SESSIONS = 3
_NOTES_MAX = 5
_MENTIONED_SESSIONS = 4


def _slim_schedule(schedule: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in schedule or []:
        if not isinstance(row, dict):
            continue
        item: dict[str, Any] = {"wd": row.get("wd"), "date": row.get("date"), "tpl": row.get("tpl")}
        if row.get("today"):
            item["today"] = True
        if row.get("rotation"):
            item["rotation"] = True
        if row.get("reminder") is False:
            item["reminder"] = False
        out.append(item)
    return out


def _slim_states(states: Any, limit: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for st in states or []:
        if not isinstance(st, dict):
            continue
        row: dict[str, Any] = {"ex": st.get("ex")}
        for key in ("pw", "ww", "m", "bodyweight", "ss"):
            if st.get(key):
                row[key] = st[key]
        out.append(row)
        if len(out) >= limit:
            break
    return out


def _last_sessions(sessions: Any) -> list[dict[str, Any]]:
    rows = [s for s in (sessions or []) if isinstance(s, dict)]
    return [
        {"date": s.get("date"), "tpl": s.get("tpl"), "sets_n": s.get("sets_n")}
        for s in rows[-_LAST_SESSIONS:]
    ]


def _last_same_day(full: dict[str, Any]) -> dict[str, Any] | None:
    """Last session of today's template — answers «что сегодня» without tools."""
    tpl_id = (full.get("today") or {}).get("tpl_id")
    if tpl_id is None:
        return None
    for s in reversed(full.get("sessions") or []):
        if isinstance(s, dict) and s.get("tpl_id") == tpl_id:
            return {k: s[k] for k in ("date", "tpl", "by_ex") if s.get(k)}
    return None


def _slim_notes(notes: Any) -> list[dict[str, Any]]:
    rows = [n for n in (notes or []) if isinstance(n, dict)]
    return [{"ex": n.get("ex"), "text": n.get("text")} for n in rows[-_NOTES_MAX:]]


def slim_athlete(full: dict[str, Any]) -> dict[str, Any]:
    """Private agent chat: calendar, profile, adherence, current weights index."""
    if not isinstance(full, dict) or full.get("error"):
        return full
    out: dict[str, Any] = {
        "kind": full.get("kind"),
        "today": full.get("today"),
        "schedule": _slim_schedule(full.get("schedule")),
        "user": full.get("user"),
        "adherence": full.get("adherence"),
        "aggregates": full.get("aggregates"),
        "last_sessions": _last_sessions(full.get("sessions")),
        "exercise_state": _slim_states(full.get("exercise_state"), _STATE_MAX),
        "last_same_day": _last_same_day(full),
    }
    if full.get("schedule_mode"):
        out["schedule_mode"] = full.get("schedule_mode")
    if full.get("rotation_pointer"):
        out["rotation_pointer"] = full.get("rotation_pointer")
    if full.get("memory"):
        out["memory"] = full["memory"]
    notes = _slim_notes(full.get("notes"))
    if notes:
        out["notes"] = notes
    out["data_via_tools"] = (
        "Полная история подходов, прогресс, программа, голосование — НЕ в этом JSON; "
        "бери через tools. last_same_day — прошлый раз по сегодняшнему дню."
    )
    return {k: v for k, v in out.items() if v not in (None, [], {})}


def slim_group_payload(payload: dict[str, Any], *, question: str = "") -> dict[str, Any]:
    """Group agent chat: speaker gets calendar; everyone gets a small weights index.

    Tools only read the speaker's data, so athletes named in the question keep
    their recent sessions for comparisons.
    """
    from app.services.agent.payload_trim import _mentioned

    if not isinstance(payload, dict):
        return payload
    rows: list[dict[str, Any]] = []
    for row in payload.get("athletes") or []:
        if not isinstance(row, dict):
            continue
        speaker = bool(row.get("speaker"))
        mentioned = not speaker and _mentioned(question, str(row.get("name") or ""))
        item: dict[str, Any] = {
            "name": row.get("name"),
            "code": row.get("code"),
            "speaker": speaker,
            "user": row.get("user"),
            "adherence": row.get("adherence"),
            "last_sessions": _last_sessions(row.get("sessions")),
            "exercise_state": _slim_states(
                row.get("exercise_state"),
                _STATE_MAX if speaker else _GROUP_STATE_MAX,
            ),
        }
        if speaker:
            item["today"] = row.get("today")
            item["schedule"] = _slim_schedule(row.get("schedule"))
        elif mentioned:
            item["sessions"] = list(row.get("sessions") or [])[-_MENTIONED_SESSIONS:]
        if row.get("private_notes"):
            item["private_notes"] = row["private_notes"]
        rows.append({k: v for k, v in item.items() if v not in (None, [], {})})
    out = {k: v for k, v in payload.items() if k != "athletes"}
    out["athletes"] = rows
    out["data_via_tools"] = (
        "Подходы, история, прогресс, программа, голосование speaker — НЕ в этом JSON; "
        "бери через tools. У упомянутых в вопросе — sessions[] ниже."
    )
    return out
