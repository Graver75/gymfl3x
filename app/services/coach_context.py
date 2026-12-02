"""Compact athlete context for the LLM coach (small CPU models)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.athlete_features import build_athlete_snapshot


def _coach_today() -> date:
    """Calendar 'today' in bot timezone (not UTC-naive host date)."""
    from app.services.clock import today_in_bot_tz

    return today_in_bot_tz()


WINDOW_DAYS = {
    "session": 14,
    "week": 365,
    "week_plan": 365,
    "chat": 365,
    "month": 45,
    "exercise": 45,
    "live_set": 45,
    "session_group": 14,
    "week_group": 365,
}
MAX_SESSIONS = {
    "session": 8,
    "week": 80,
    "week_plan": 80,
    "chat": 80,
    "month": 18,
    "exercise": 14,
    "live_set": 14,
    "session_group": 8,
    "week_group": 80,
}
# Weekly kinds: last N sessions keep full by_ex; older ones are ultra-compact
WEEKLY_RECENT_SESSIONS = 16
WEEKLY_BW_POINTS = 52
WEEKLY_KINDS = frozenset({"week", "week_group", "week_plan", "chat"})
NOTE_MAX = 120


def _trim_note(text: str | None) -> str | None:
    if not text:
        return text
    t = text.strip()
    if len(t) <= NOTE_MAX:
        return t
    return t[: NOTE_MAX - 1] + "…"


def _compact_set(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ex": row.get("exercise_name"),
        "n": row.get("set_number"),
        "d": row.get("drop_index"),
        "diff": row.get("difficulty"),
        "rpe": row.get("rpe_1_10"),
    }
    sec = row.get("sec") if row.get("sec") is not None else row.get("duration_sec")
    if sec:
        out["sec"] = int(sec)
        out["timed"] = True
    else:
        out["kg"] = row.get("weight")
        out["reps"] = row.get("reps")
    machine = row.get("machine_name")
    if machine:
        out["m"] = machine
    pair = row.get("superset_pair_key")
    if pair:
        out["ss"] = pair
    if row.get("bodyweight"):
        out["bodyweight"] = True
    if row.get("rest_sec"):
        out["rest_sec"] = int(row["rest_sec"])
    if row.get("planned_kg") is not None:
        out["pkg"] = row.get("planned_kg")
    if row.get("planned_reps") is not None:
        out["preps"] = row.get("planned_reps")
    if row.get("planned_rpe") is not None:
        out["prpe"] = row.get("planned_rpe")
    if row.get("plan_source"):
        out["psrc"] = row.get("plan_source")
    if row.get("followed_kg") is not None:
        out["fkg"] = row.get("followed_kg")
    if row.get("followed_reps") is not None:
        out["freps"] = row.get("followed_reps")
    return out


def _session_volume(ws: dict[str, Any]) -> float:
    total = 0.0
    for s in ws.get("sets") or []:
        vol = s.get("volume")
        if vol is not None:
            total += float(vol)
        else:
            try:
                total += float(s.get("reps") or 0) * float(s.get("weight") or 0)
            except (TypeError, ValueError):
                pass
    return round(total, 1)


def _working_sets_n(sets: list[dict[str, Any]]) -> int:
    """Unique working sets (exercise + set_number), ignoring drop variants."""
    keys: set[tuple[Any, Any]] = set()
    for s in sets:
        keys.add((s.get("exercise_name"), s.get("set_number")))
    return len(keys)


def _exercise_names_in_session(ws: dict[str, Any] | None) -> list[str]:
    if not ws:
        return []
    names: list[str] = []
    seen: set[str] = set()
    for s in ws.get("sets") or []:
        name = s.get("exercise_name")
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def _filter_session_to_exercises(
    ws: dict[str, Any], names: set[str]
) -> dict[str, Any] | None:
    """Keep only sets for given exercise names; None if nothing left."""
    if not names:
        return None
    keep = [s for s in (ws.get("sets") or []) if s.get("exercise_name") in names]
    if not keep:
        return None
    slim = dict(ws)
    slim["sets"] = keep
    return slim


def _part_pair(s: dict[str, Any]) -> dict[str, Any]:
    """One logged fragment as kg/reps, or seconds for a hold."""
    sec = s.get("sec") if s.get("sec") is not None else s.get("duration_sec")
    if sec:
        return {"sec": int(sec)}
    return {"kg": s.get("weight"), "reps": s.get("reps")}


def _ex_volume(vals: dict[str, Any]) -> float:
    total = 0.0
    parts = vals.get("parts")
    if isinstance(parts, list) and parts and isinstance(parts[0], dict):
        for p in parts:
            try:
                total += float(p.get("reps") or 0) * float(p.get("kg") or 0)
            except (TypeError, ValueError):
                pass
        return total
    # Legacy parallel arrays (if any remain)
    for reps, kg in zip(vals.get("reps") or [], vals.get("kg") or []):
        try:
            total += float(reps or 0) * float(kg or 0)
        except (TypeError, ValueError):
            pass
    return total


def _sample_bw(series: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    if len(series) <= limit:
        return series
    if limit <= 2:
        return series[:1] + series[-1:]
    # Evenly sample including first and last
    n = len(series)
    idxs = {0, n - 1}
    for i in range(1, limit - 1):
        idxs.add(round(i * (n - 1) / (limit - 1)))
    return [series[i] for i in sorted(idxs)]


def _compact_session(
    ws: dict[str, Any],
    *,
    full_sets: bool,
    detail: str = "full",
) -> dict[str, Any]:
    """detail: full (by_ex all kg/reps) | older (ultra-compact for year history)."""
    sets = ws.get("sets") or []
    parts_n = len(sets)
    sets_n = _working_sets_n(sets)
    out: dict[str, Any] = {
        "id": ws.get("id"),
        "date": ws.get("date"),
        "tpl": ws.get("template_name"),
        "tpl_id": ws.get("template_id"),
        "vol": _session_volume(ws),
        "sets_n": sets_n,
        "parts_n": parts_n,
    }
    if detail == "older":
        # Ultra-compact: optional top-2 exercises by volume, no full rows
        by_ex: dict[str, dict[str, Any]] = {}
        for s in sets:
            name = s.get("exercise_name") or "?"
            slot = by_ex.setdefault(name, {"parts": []})
            slot["parts"].append(_part_pair(s))
        ranked = sorted(by_ex.items(), key=lambda kv: -_ex_volume(kv[1]))[:2]
        if ranked:
            out["top"] = [
                {
                    "ex": name,
                    "vol": round(_ex_volume(vals), 1),
                    "parts": len(vals.get("parts") or []),
                }
                for name, vals in ranked
            ]
        return out

    out["dur"] = ws.get("duration_sec")
    out["checkin"] = ws.get("checkin")
    if full_sets:
        out["sets"] = [_compact_set(s) for s in sets]
        return out

    by_ex: dict[str, dict[str, Any]] = {}
    for s in sets:
        name = s.get("exercise_name") or "?"
        slot = by_ex.setdefault(
            name,
            {
                "parts": [],
                "diff": None,
                "rpe": [],
                "m": s.get("machine_name"),
                "ss": s.get("superset_pair_key"),
                "bodyweight": bool(s.get("bodyweight")),
                "timed": bool(s.get("timed") or s.get("sec") or s.get("duration_sec")),
                "set_keys": set(),
            },
        )
        slot["parts"].append(_part_pair(s))
        if s.get("difficulty"):
            slot["diff"] = s["difficulty"]
        if s.get("rpe_1_10") is not None:
            slot["rpe"].append(s["rpe_1_10"])
        if s.get("machine_name") and not slot.get("m"):
            slot["m"] = s["machine_name"]
        if s.get("superset_pair_key") and not slot.get("ss"):
            slot["ss"] = s["superset_pair_key"]
        if s.get("bodyweight"):
            slot["bodyweight"] = True
        if s.get("sec") or s.get("duration_sec") or s.get("timed"):
            slot["timed"] = True
        slot["set_keys"].add(s.get("set_number"))
    out["by_ex"] = []
    for name, vals in by_ex.items():
        row: dict[str, Any] = {
            "ex": name,
            "sets": len(vals["set_keys"]),
            "parts": vals["parts"],
            "diff": vals["diff"],
            "rpe_avg": (
                round(sum(vals["rpe"]) / len(vals["rpe"]), 1) if vals["rpe"] else None
            ),
        }
        if vals.get("m"):
            row["m"] = vals["m"]
        if vals.get("ss"):
            row["ss"] = vals["ss"]
        if vals.get("bodyweight"):
            row["bodyweight"] = True
        if vals.get("timed"):
            row["timed"] = True
        out["by_ex"].append(row)
    return out


def _avg_rpe(sessions: list[dict[str, Any]]) -> float | None:
    values: list[float] = []
    for ws in sessions:
        for s in ws.get("sets") or []:
            if s.get("rpe_1_10") is not None:
                values.append(float(s["rpe_1_10"]))
    if not values:
        return None
    return round(sum(values) / len(values), 2)


async def _week_schedule(
    session: AsyncSession,
    *,
    crew_id: int | None = None,
    user_id: int | None = None,
) -> list[dict[str, Any]]:
    from app.db.models import Crew
    from app.services.reminders import get_template_for_weekday
    from app.services.rotation import (
        MODE_ROTATION,
        crew_mode,
        next_rotation_template,
        reminder_allows,
    )

    today = _coach_today()
    monday = today - timedelta(days=today.weekday())
    if await crew_mode(session, crew_id) == MODE_ROTATION:
        crew = await session.get(Crew, crew_id) if crew_id is not None else None
        nxt = None
        if user_id is not None:
            nxt = await next_rotation_template(
                session, user_id=user_id, crew_id=crew_id
            )
        rows: list[dict[str, Any]] = []
        for offset in range(7):
            day = monday + timedelta(days=offset)
            row: dict[str, Any] = {
                "wd": day.weekday(),
                "date": day.isoformat(),
                "tpl": None,
                "tpl_id": None,
                "schedule_mode": MODE_ROTATION,
                "reminder": reminder_allows(
                    getattr(crew, "reminder_weekdays", None) if crew else None,
                    day.weekday(),
                ),
            }
            if day == today:
                row["today"] = True
                row["rotation"] = True
                if nxt is not None:
                    row["tpl"] = nxt.name
                    row["tpl_id"] = nxt.id
            rows.append(row)
        return rows
    rows = []
    for offset in range(7):
        day = monday + timedelta(days=offset)
        tpl = await get_template_for_weekday(
            session, day.weekday(), crew_id=crew_id, on_date=day
        )
        row: dict[str, Any] = {
            "wd": day.weekday(),
            "date": day.isoformat(),
            "tpl": tpl.name if tpl else None,
            "tpl_id": tpl.id if tpl else None,
        }
        if day == today:
            row["today"] = True
        rows.append(row)
    return rows


def _today_block(schedule: list[dict[str, Any]]) -> dict[str, Any]:
    """Explicit today pointer so the model does not confuse last session with today."""
    today = _coach_today()
    for row in schedule:
        if row.get("today") or row.get("date") == today.isoformat():
            block = {
                "date": row.get("date") or today.isoformat(),
                "wd": row.get("wd", today.weekday()),
                "tpl": row.get("tpl"),
                "tpl_id": row.get("tpl_id"),
                "rest": not bool(row.get("tpl")),
            }
            if row.get("rotation"):
                block["rotation"] = True
                block["schedule_mode"] = row.get("schedule_mode")
            return block
    return {
        "date": today.isoformat(),
        "wd": today.weekday(),
        "tpl": None,
        "tpl_id": None,
        "rest": True,
    }


async def build_coach_context(
    session: AsyncSession,
    user_id: int,
    *,
    kind: str,
    focus_session_id: int | None = None,
    focus_exercise_id: int | None = None,
    focus_exercise_name: str | None = None,
    live: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from app.db.models import User
    from app.services.crew import fix_active_crew

    user = await session.get(User, user_id)
    if user is not None:
        await fix_active_crew(session, user)
        await session.flush()

    days = WINDOW_DAYS.get(kind, 21)
    snap = await build_athlete_snapshot(session, user_id, days=days)
    if snap.get("error"):
        return snap

    sessions = list(snap.get("sessions") or [])
    max_n = MAX_SESSIONS.get(kind, 12)

    focus_session = None
    if focus_session_id is not None:
        for ws in sessions:
            if ws.get("id") == focus_session_id:
                focus_session = ws
                break

    focus_logged_names: list[str] | None = None
    if kind == "session" and focus_session is not None:
        # Review ONLY exercises logged in the finished focus session.
        # History is comparison for those same names (your past days), not a second workout.
        focus_logged_names = _exercise_names_in_session(focus_session)
        name_set = set(focus_logged_names)
        focus_compact = _compact_session(focus_session, full_sets=True)
        focus_compact["is_focus"] = True
        sessions_out = [focus_compact]
        if name_set:
            tpl_id = focus_session.get("template_id")
            same = [
                ws
                for ws in sessions
                if ws.get("template_id") == tpl_id
                and ws.get("id") != focus_session_id
            ]
            for ws in same[-2:]:
                slim = _filter_session_to_exercises(ws, name_set)
                if slim is None:
                    continue
                prev_c = _compact_session(slim, full_sets=False)
                prev_c["cmp"] = True
                sessions_out.append(prev_c)
    elif kind == "session" and focus_session_id is not None:
        # Focus id given but not in snapshot — don't dump unrelated history as "the workout".
        sessions_out = []
        focus_logged_names = []
    elif kind in {"exercise", "live_set"}:
        filtered = []
        for ws in sessions:
            sets = ws.get("sets") or []
            keep = []
            for s in sets:
                if focus_exercise_id is not None and s.get("exercise_id") == focus_exercise_id:
                    keep.append(s)
                elif focus_exercise_name and s.get("exercise_name") == focus_exercise_name:
                    keep.append(s)
            if keep:
                slim = dict(ws)
                slim["sets"] = keep
                filtered.append(slim)
        sessions_out = [
            _compact_session(ws, full_sets=True) for ws in filtered[-max_n:]
        ]
    elif kind in WEEKLY_KINDS:
        picked = sessions[-max_n:]
        recent_cut = max(0, len(picked) - WEEKLY_RECENT_SESSIONS)
        sessions_out = []
        for i, ws in enumerate(picked):
            if i < recent_cut:
                sessions_out.append(
                    _compact_session(ws, full_sets=False, detail="older")
                )
            else:
                sessions_out.append(
                    _compact_session(ws, full_sets=False, detail="full")
                )
    else:
        sessions_out = [
            _compact_session(ws, full_sets=False) for ws in sessions[-max_n:]
        ]

    bw_raw = list(snap.get("body_weight_series") or [])
    if kind in WEEKLY_KINDS:
        bw = _sample_bw(bw_raw, WEEKLY_BW_POINTS)
    else:
        bw = bw_raw[-10:]

    notes = []
    for n in snap.get("notes_timeline") or []:
        if n.get("cleared"):
            continue
        if kind in {"exercise", "live_set"}:
            if focus_exercise_id is not None and n.get("exercise_id") != focus_exercise_id:
                if not (focus_exercise_name and n.get("exercise_name") == focus_exercise_name):
                    continue
        elif kind == "session" and focus_logged_names is not None:
            if n.get("exercise_name") not in set(focus_logged_names):
                continue
        notes.append(
            {
                "ex": n.get("exercise_name"),
                "text": _trim_note(n.get("text")),
                "at": n.get("created_at"),
            }
        )
    notes = notes[-15:] if kind not in WEEKLY_KINDS else notes[-40:]

    states = []
    focus_name_set = set(focus_logged_names) if focus_logged_names is not None else None
    for st in snap.get("exercise_state") or []:
        if kind in {"exercise", "live_set"}:
            if focus_exercise_id is not None and st.get("exercise_id") != focus_exercise_id:
                continue
        elif kind == "session" and focus_name_set is not None:
            if st.get("exercise_name") not in focus_name_set:
                continue
        # month: prefer stuck / notable; weekly: all with weights
        if kind == "month" and not (st.get("hard_streak") or 0) and not st.get(
            "current_note"
        ):
            continue
        if kind in WEEKLY_KINDS:
            if not (
                st.get("working_weight")
                or st.get("suggested_weight")
                or st.get("pinned_weight")
                or st.get("hard_streak")
                or st.get("current_note")
            ):
                continue
        states.append(
            {
                "ex_id": st.get("exercise_id"),
                "ex": st.get("exercise_name"),
                **({"m": st["machine_name"]} if st.get("machine_name") else {}),
                **(
                    {"muscles": [x.get("k") for x in (st.get("muscles") or []) if x.get("k")]}
                    if st.get("muscles")
                    else {}
                ),
                **({"ss": st["superset_pair_key"]} if st.get("superset_pair_key") else {}),
                **({"bodyweight": True} if st.get("bodyweight") else {}),
                **({"pw": st["pinned_weight"]} if st.get("pinned_weight") else {}),
                "ww": st.get("working_weight"),
                "sw": st.get("suggested_weight"),
                "last_reps": st.get("last_reps"),
                "last_sets": st.get("last_sets"),
                "diff": st.get("last_difficulty"),
                "hard_streak": st.get("hard_streak"),
                "note": _trim_note(st.get("current_note")),
            }
        )
    if kind == "month" and len(states) > 20:
        states = sorted(states, key=lambda x: -(x.get("hard_streak") or 0))[:20]
    elif kind in WEEKLY_KINDS and len(states) > 60:
        states = sorted(
            states,
            key=lambda x: (
                -(x.get("hard_streak") or 0),
                -(float(x.get("ww") or x.get("sw") or 0)),
            ),
        )[:60]

    user = snap.get("user") or {}
    focus: dict[str, Any] = {
        "session_id": focus_session_id,
        "exercise_id": focus_exercise_id,
        "exercise_name": focus_exercise_name,
    }
    if kind == "session":
        logged = focus_logged_names if focus_logged_names is not None else []
        focus["logged_ex"] = logged
        focus["empty"] = len(logged) == 0
    live_machine = (live or {}).get("machine_name") if live else None
    if live_machine:
        focus["machine_name"] = live_machine
    elif focus_exercise_id is not None:
        for st in snap.get("exercise_state") or []:
            if st.get("exercise_id") == focus_exercise_id and st.get("machine_name"):
                focus["machine_name"] = st["machine_name"]
                break
    elif focus_exercise_name:
        for st in snap.get("exercise_state") or []:
            if st.get("exercise_name") == focus_exercise_name and st.get("machine_name"):
                focus["machine_name"] = st["machine_name"]
                break

    live_ss = (live or {}).get("superset_pair_key") if live else None
    if live_ss:
        focus["superset_pair_key"] = live_ss
    elif focus_exercise_id is not None:
        for st in snap.get("exercise_state") or []:
            if st.get("exercise_id") == focus_exercise_id and st.get("superset_pair_key"):
                focus["superset_pair_key"] = st["superset_pair_key"]
                break
    elif focus_exercise_name:
        for st in snap.get("exercise_state") or []:
            if st.get("exercise_name") == focus_exercise_name and st.get("superset_pair_key"):
                focus["superset_pair_key"] = st["superset_pair_key"]
                break

    live_bw = bool((live or {}).get("bw") or (live or {}).get("bodyweight")) if live else False
    if live_bw:
        focus["bodyweight"] = True
    elif focus_exercise_id is not None:
        for st in snap.get("exercise_state") or []:
            if st.get("exercise_id") == focus_exercise_id and st.get("bodyweight"):
                focus["bodyweight"] = True
                break
    elif focus_exercise_name:
        for st in snap.get("exercise_state") or []:
            if st.get("exercise_name") == focus_exercise_name and st.get("bodyweight"):
                focus["bodyweight"] = True
                break

    from app.services.progression import PHASE_LABELS
    from app.db.models import TrainingPhase

    raw_phase = user.get("phase")
    try:
        phase_ru = PHASE_LABELS[TrainingPhase(raw_phase)] if raw_phase else None
    except (ValueError, KeyError):
        phase_ru = str(raw_phase) if raw_phase else None

    user_out: dict[str, Any] = {
        "name": user.get("display_name"),
        "phase": phase_ru,
        "log_level": user.get("log_level"),
        "body_kg": user.get("body_weight"),
        "exp_m": user.get("experience_months"),
        # short_code kept for disambiguation only — address athletes by name in replies
        "code": user.get("short_code"),
        "sex": user.get("sex"),
        "age": user.get("age"),
    }
    if kind != "live_set" and user.get("height_cm") is not None:
        user_out["height_cm"] = user.get("height_cm")

    out: dict[str, Any] = {
        "kind": kind,
        "window_days": days,
        "user": user_out,
        "notes": notes,
        "exercise_state": states,
        "sessions": sessions_out,
        "focus": focus,
    }
    if kind != "live_set":
        out["adherence"] = snap.get("adherence")
        out["aggregates"] = {
            "sessions_n": len(snap.get("sessions") or []),
            "total_vol": round(
                sum(_session_volume(ws) for ws in snap.get("sessions") or []), 1
            ),
            "avg_rpe": _avg_rpe(snap.get("sessions") or []),
            "bw_delta": (
                round(float(bw[-1]["weight"]) - float(bw[0]["weight"]), 2)
                if len(bw) >= 2
                else None
            ),
        }
        out["body_weight_series"] = bw
        pa = snap.get("plan_adherence")
        if pa and (
            pa.get("with_plan_sets")
            or pa.get("exercises")
            or pa.get("deviations")
        ):
            exercises_pa = list(pa.get("exercises") or [])
            deviations_pa = list(pa.get("deviations") or [])
            if kind == "exercise":
                if focus_exercise_id is not None:
                    exercises_pa = [
                        e
                        for e in exercises_pa
                        if e.get("exercise_id") == focus_exercise_id
                    ]
                elif focus_exercise_name:
                    exercises_pa = [
                        e
                        for e in exercises_pa
                        if e.get("exercise_name") == focus_exercise_name
                    ]
                names = {e.get("exercise_name") for e in exercises_pa}
                if focus_exercise_name:
                    names.add(focus_exercise_name)
                deviations_pa = [d for d in deviations_pa if d.get("ex") in names]
            elif kind == "session" and focus_name_set is not None:
                exercises_pa = [
                    e
                    for e in exercises_pa
                    if e.get("exercise_name") in focus_name_set
                ]
                deviations_pa = [
                    d for d in deviations_pa if d.get("ex") in focus_name_set
                ]
            out["plan_adherence"] = {
                "with_plan_sets": (
                    sum(int(e.get("with_plan_n") or 0) for e in exercises_pa)
                    if kind in {"exercise", "session"}
                    else pa.get("with_plan_sets")
                ),
                "followed_sets": (
                    sum(int(e.get("followed_n") or 0) for e in exercises_pa)
                    if kind in {"exercise", "session"}
                    else pa.get("followed_sets")
                ),
                "deviated_sets": (
                    sum(int(e.get("deviated_n") or 0) for e in exercises_pa)
                    if kind in {"exercise", "session"}
                    else pa.get("deviated_sets")
                ),
                "calibration_sets": pa.get("calibration_sets"),
                "calibration_notes": (pa.get("calibration_notes") or [])[-20:],
                "exercises": exercises_pa[:30],
                "deviations": deviations_pa[-20:],
            }
        pc = snap.get("plan_calibration")
        if pc:
            by_ex = dict(pc.get("by_exercise") or {})
            if kind == "exercise" and focus_exercise_id is not None:
                key = str(focus_exercise_id)
                by_ex = {key: by_ex[key]} if key in by_ex else {}
            elif kind == "exercise" and focus_exercise_name:
                # keys are usually ids; keep full map if name-only focus
                pass
            elif kind == "session" and focus_name_set is not None:
                # keep entries that appear in plan_adherence exercises after filter
                keep_ids = {
                    str(e.get("exercise_id"))
                    for e in (out.get("plan_adherence") or {}).get("exercises") or []
                    if e.get("exercise_id") is not None
                }
                if keep_ids:
                    by_ex = {k: v for k, v in by_ex.items() if k in keep_ids}
            out["plan_calibration"] = {
                "sessions_required": pc.get("sessions_required"),
                "by_exercise": by_ex,
            }
        wps = snap.get("week_plans") or []
        if wps and kind in WEEKLY_KINDS | {"exercise", "month", "session"}:
            if kind == "exercise" and focus_exercise_id is not None:
                wps = [wp for wp in wps if wp.get("exercise_id") == focus_exercise_id]
            elif kind == "exercise" and focus_exercise_name:
                wps = [
                    wp for wp in wps if wp.get("exercise_name") == focus_exercise_name
                ]
            elif kind == "session" and focus_name_set is not None:
                wps = [
                    wp for wp in wps if wp.get("exercise_name") in focus_name_set
                ]
            out["week_plans"] = [
                {
                    "ex_id": wp.get("exercise_id"),
                    "ex": wp.get("exercise_name"),
                    "sets": wp.get("sets"),
                    "advice": wp.get("advice"),
                }
                for wp in wps[:40]
            ]
    if kind in WEEKLY_KINDS:
        crew_id = snap.get("active_crew_id")
        schedule = await _week_schedule(
            session, crew_id=crew_id, user_id=user_id
        )
        out["schedule"] = schedule
        out["today"] = _today_block(schedule)
        if schedule and schedule[0].get("schedule_mode") == "rotation":
            out["schedule_mode"] = "rotation"
            out["rotation_pointer"] = "per_user"
    if live:
        out["live"] = live
    # live_set: slim calibration for current exercise
    if kind == "live_set":
        pc = snap.get("plan_calibration") or {}
        by_ex = dict(pc.get("by_exercise") or {})
        slim: dict[str, Any] = {}
        if focus_exercise_id is not None:
            key = str(focus_exercise_id)
            if key in by_ex:
                slim[key] = by_ex[key]
        if slim or pc.get("sessions_required"):
            out["plan_calibration"] = {
                "sessions_required": pc.get("sessions_required"),
                "by_exercise": slim,
            }
    if kind in {
        "session",
        "week",
        "month",
        "exercise",
        "live_set",
        "week_plan",
        "chat",
    }:
        standards = await _build_standards_block(
            session,
            snap,
            sessions_out=sessions_out,
            focus_exercise_name=focus_exercise_name,
            kind=kind,
        )
        if standards:
            out["standards"] = standards
    if kind in {
        "session",
        "week",
        "month",
        "exercise",
        "live_set",
        "week_plan",
        "chat",
    }:
        from app.services.nn_memory import list_memories

        mems = await list_memories(session, user_id)
        if mems:
            out["memory"] = mems
    # Put calendar first: athlete JSON is hard-truncated ~28k from the end,
    # and models otherwise confuse last session with "today".
    if "today" in out or "schedule" in out:
        head_keys = ("kind", "today", "schedule", "window_days", "user")
        ordered: dict[str, Any] = {}
        for k in head_keys:
            if k in out:
                ordered[k] = out[k]
        for k, v in out.items():
            if k not in ordered:
                ordered[k] = v
        out = ordered
    return out


async def _build_standards_block(
    session: AsyncSession,
    snap: dict[str, Any],
    *,
    sessions_out: list[dict[str, Any]],
    focus_exercise_name: str | None,
    kind: str,
) -> list[dict[str, Any]]:
    """Compact strength-level rows for exercises present in context."""
    from app.services.strength_levels import evaluate_level, get_standard

    user = snap.get("user") or {}
    bw = user.get("body_weight")
    sex = user.get("sex")
    names: list[str] = []
    if focus_exercise_name:
        names.append(focus_exercise_name)
    for ws in sessions_out:
        for s in ws.get("sets") or []:
            n = s.get("ex")
            if n and n not in names:
                names.append(n)
        for row in ws.get("by_ex") or []:
            n = row.get("ex")
            if n and n not in names:
                names.append(n)
    for st in snap.get("exercise_state") or []:
        n = st.get("exercise_name")
        if n and n not in names:
            names.append(n)
    if kind == "live_set" and focus_exercise_name:
        names = [focus_exercise_name]
    names = names[:12]

    out: list[dict[str, Any]] = []
    for name in names:
        parts: list[dict] = []
        for ws in reversed(sessions_out):
            for s in ws.get("sets") or []:
                if s.get("ex") == name:
                    parts.append(
                        {
                            "reps": s.get("reps") or 0,
                            "weight": s.get("kg") or 0,
                        }
                    )
            if parts:
                break
            for row in ws.get("by_ex") or []:
                if row.get("ex") == name:
                    parts_list = row.get("parts") or []
                    if parts_list and isinstance(parts_list[0], dict):
                        for p in parts_list:
                            parts.append(
                                {
                                    "reps": p.get("reps") or 0,
                                    "weight": p.get("kg") or 0,
                                }
                            )
                    else:
                        # Legacy parallel arrays
                        reps = row.get("reps") or []
                        kgs = row.get("kg") or []
                        for i, r in enumerate(reps):
                            parts.append(
                                {
                                    "reps": r,
                                    "weight": kgs[i] if i < len(kgs) else 0,
                                }
                            )
            if parts:
                break
        if not parts:
            for st in snap.get("exercise_state") or []:
                if st.get("exercise_name") == name and st.get("working_weight"):
                    parts = [
                        {
                            "reps": st.get("last_reps") or 8,
                            "weight": st.get("working_weight"),
                        }
                    ]
                    break
        std = await get_standard(session, name)
        lvl = evaluate_level(
            exercise_name=name,
            std=std,
            parts=parts,
            body_weight=float(bw) if bw else None,
            sex=sex,
        )
        if lvl.missing_standard or lvl.missing_bw:
            continue
        out.append(
            {
                "ex": name,
                "lvl": lvl.level_label,
                "idx": lvl.level_index,
                "mode": lvl.mode,
                "val": round(float(lvl.value or 0), 3),
                "e1rm": round(float(lvl.e1rm), 1) if lvl.e1rm else None,
                "next": lvl.next_label,
                "next_th": lvl.next_threshold,
            }
        )
    return out
