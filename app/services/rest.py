"""Rest between sets: previous set finished → next set started.

``set_finished_at`` is the moment the athlete signals the set is done.
That is the first input after the set: the weight/reps log screen opening,
or Stop / an explicit duration on a timed hold. Later taps (weight nudges,
the RPE screen) do not move it.

``next_set_started_at`` is when the following set begins («ещё подход»,
«готов», opening the next exercise). It is stored on the finished set.

``rest_sec`` is stored on the following set and equals its start minus the
previous set's finish. Time spent logging and rating sits inside that
window, so the countdown is anchored at ``set_finished_at`` and does not
start a fresh 90 s when RPE is tapped.

History cannot be rebuilt. ``session_sets.created_at`` is the INSERT after
the RPE step — a few seconds of button taps, not the end of the set — and
there was no finish timestamp. Old rows stay NULL.
"""

from __future__ import annotations

from datetime import datetime, timezone

from app.services.timeutil import as_utc, duration_seconds


def moment_iso(when: datetime | None = None) -> str:
    current = when or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc).isoformat()


def parse_moment(raw) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return as_utc(raw)
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return as_utc(parsed)


def to_naive_utc(raw) -> datetime | None:
    moment = parse_moment(raw)
    if moment is None:
        return None
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def rest_between(finished, started) -> int | None:
    """Seconds from the previous set's finish to the next set's start.

    Naive and aware datetimes are both treated as UTC. A missing side or a
    negative gap is unknown, not zero.
    """
    end = parse_moment(finished)
    start = parse_moment(started)
    if end is None or start is None:
        return None
    return duration_seconds(end, start)


def countdown_remaining(set_finished_at, total: int, now=None) -> int:
    """Prescribed rest still left, counting from the set-done signal.

    Logging and the rating prompt happen after that signal, so they are
    already spent when the rest screen appears.
    """
    end = parse_moment(set_finished_at)
    current = parse_moment(now) if now is not None else datetime.now(timezone.utc)
    if end is None or current is None:
        return max(0, int(total))
    spent = duration_seconds(end, current) or 0
    return max(0, int(total) - spent)


def countdown_started_unix(set_finished_at) -> float | None:
    moment = parse_moment(set_finished_at)
    if moment is None:
        return None
    return moment.timestamp()


def open_set_window(
    data: dict | None,
    now: datetime | None = None,
    *,
    count_rest: bool,
    anchor_finish: bool,
) -> dict:
    """FSM patch for the moment a set's screen opens.

    ``count_rest`` is false between superset partners: the gap is the
    partner's set, not rest. Rest is counted when the round is over and
    the next set of either exercise starts.

    ``anchor_finish`` is true for the weight/reps log screen (opening it
    is the done signal). A timed hold screen stays open during the set,
    so the finish is Stop and ``anchor_finish`` is false.
    """
    data = data or {}
    current = now or datetime.now(timezone.utc)
    started = moment_iso(current)
    prev = data.get("set_finished_at")
    logged = [dict(part) for part in (data.get("logged") or [])]
    patch: dict = {
        "set_started_at": started,
        "defer_finish": not anchor_finish,
    }
    if count_rest:
        patch["rest_before_sec"] = rest_between(prev, current)
        if logged and prev:
            logged[-1]["next_set_started_at"] = started
        if anchor_finish:
            patch["set_finished_at"] = started
        else:
            # Hold is still running. Drop the previous finish so Stop can
            # stamp this set without looking like it ended at the last one.
            patch["set_finished_at"] = None
    else:
        patch["rest_before_sec"] = None
        patch["set_finished_at"] = None
        patch["defer_finish"] = True
    patch["logged"] = logged
    return patch


def note_set_finished(
    data: dict | None,
    now: datetime | None = None,
    *,
    force: bool = False,
) -> dict:
    """Stamp ``set_finished_at`` once, unless ``force`` (Stop, drop).

    A weight log screen already anchored the finish when it opened, so a
    later reps tap does not move it. A timed hold and a superset partner
    defer the stamp until Stop or the reps confirm.
    """
    data = data or {}
    if data.get("set_finished_at") and not force:
        return {}
    current = now or datetime.now(timezone.utc)
    if (
        not force
        and not data.get("defer_finish")
        and data.get("set_started_at")
    ):
        return {"set_finished_at": data["set_started_at"], "defer_finish": False}
    return {"set_finished_at": moment_iso(current), "defer_finish": False}


def rest_fields_for_part(data: dict | None) -> dict:
    """Copy the frozen window onto the set that is about to be saved."""
    data = data or {}
    part: dict = {
        "set_finished_at": data.get("set_finished_at"),
        "started_at": data.get("set_started_at"),
    }
    raw = data.get("rest_before_sec")
    if raw is None or raw == "":
        part["rest_sec"] = None
    else:
        try:
            part["rest_sec"] = max(0, int(raw))
        except (TypeError, ValueError):
            part["rest_sec"] = None
    return part
