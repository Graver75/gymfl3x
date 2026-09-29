"""Hidden AI job: weekly per-exercise set prescriptions for athletes."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import ui_copy as ui
from app.config import get_settings
from app.db.models import (
    AppSetting,
    TemplateExercise,
    User,
    UserExerciseState,
    UserExerciseWeekPlan,
)
from app.db.session import SessionLocal
from app.services.coach_context import build_coach_context
from app.services.nn_client import NnStatus, get_nn_status, request_coach
from app.services.reminders import get_template_for_weekday

logger = logging.getLogger("gymflex.week_plan")

HIDDEN_JOBS = {
    "week_plan": "📅 Прогноз недели",
    "program_review": "📋 Разбор программы",
}

_SCOPE_RU = {
    "cron": "авто",
    "force": "форс",
    "force:all": "форс · все",
    "force:me": "форс · мне",
    "all": "форс · все",
    "me": "форс · мне",
}

_REASON_RU = {
    "fingerprint_unchanged": "без изменений",
}


def _hidden_scope_label(scope: object) -> str:
    raw = str(scope or "?").strip()
    return _SCOPE_RU.get(raw, raw)


def _hidden_reason_label(reason: object) -> str:
    raw = str(reason or "").strip()
    if not raw:
        return ""
    return _REASON_RU.get(raw, raw)


def format_hidden_hist_entry(h: dict[str, Any], *, full: bool = False) -> str:
    """One history row for hidden-AI admin screens."""
    at = ui.format_user_datetime(h.get("at"))
    if h.get("skipped"):
        mark = "⏭"
    elif h.get("ok"):
        mark = "✅"
    else:
        mark = "❌"
    scope = _hidden_scope_label(h.get("scope"))
    job = h.get("job") or "week_plan"
    if job == "program_review":
        reason = _hidden_reason_label(h.get("reason") or h.get("error"))
        fp = str(h.get("fingerprint") or "").strip()
        head = f"{mark} <code>{ui.esc(at)}</code> · <b>программа</b> · {ui.esc(scope)}"
        bits: list[str] = []
        if reason:
            bits.append(ui.esc(reason))
        if full and fp:
            bits.append(f"fp <code>{ui.esc(fp[:12])}</code>")
        elif not reason and fp:
            bits.append(f"fp <code>{ui.esc(fp[:8])}</code>")
        if bits:
            return f"{head}\n   {' · '.join(bits)}"
        return head

    ok_a = h.get("ok_athletes", "?")
    n_a = h.get("athletes", "?")
    saved = h.get("saved", "?")
    target = h.get("target")
    try:
        ok_n = int(ok_a)
        total_n = int(n_a)
    except (TypeError, ValueError):
        ok_n, total_n = -1, -1
    if h.get("skipped"):
        mark = "⏭"
    elif total_n > 0 and ok_n >= total_n:
        mark = "✅"
    elif ok_n > 0:
        mark = "⚠️"  # partial — not all athletes finished OK
    else:
        mark = "❌"
    head = f"{mark} <code>{ui.esc(at)}</code> · <b>прогноз</b> · {ui.esc(scope)}"
    if target not in (None, "", "?"):
        detail = f"{ok_a}/{n_a} атл. · +{saved}/{target} упр."
    else:
        detail = f"{ok_a}/{n_a} атл. · +{saved} упр."
    if full:
        week = ui.format_user_date(h.get("week_start"))
        if week and week != "—":
            detail = f"неделя {ui.esc(week)} · {detail}"
        err = _hidden_reason_label(h.get("error") or h.get("reason"))
        if err:
            detail = f"{detail} · {ui.esc(err)}"
    return f"{head}\n   {detail}"


def format_hidden_status_html(*, history: list[dict[str, Any]] | None = None) -> str:
    """Status block for admin hidden-AI screen."""
    from app.services.program_review import get_program_review_run_status

    run = get_week_plan_run_status() or get_program_review_run_status()
    lines = [f"{ui.b(ui.BTN_ADM_HIDDEN_AI)}", ""]
    if run:
        started = ui.format_user_datetime(run.get("started_at"))
        scope = _hidden_scope_label(run.get("scope"))
        job = run.get("job") or (
            "program_review"
            if run.get("phase") in {"prepare", "llm", "save"}
            else "week_plan"
        )
        job_title = (
            "разбор программы" if job == "program_review" else "прогноз недели"
        )
        lines.append("🟢 <b>Выполняется</b>")
        lines.append(
            f"с {ui.esc(started)} · {ui.esc(scope)} · {ui.esc(job_title)}"
        )
        lines.extend(_format_live_progress_lines(run, job=job))
    else:
        lines.append("⚪ <b>Свободно</b> · ничего не крутится")
    lines.append("")
    lines.append("<b>Как устроено</b>")
    lines.append("• результат — в БД / карточке, не в чат атлетам")
    lines.append("• форс → полный отчёт тебе в личку")
    lines.append("• авто — вместе с недельным дайджестом")
    lines.append("• программа — только если fingerprint изменился")
    hist = history or []
    if hist:
        lines.append("")
        lines.append("<b>История</b>")
        for h in hist[:8]:
            lines.append(format_hidden_hist_entry(h))
            lines.append("")
        while lines and lines[-1] == "":
            lines.pop()
    else:
        lines.append("")
        lines.append("<i>История пока пуста.</i>")
    return "\n".join(lines)


def monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


def target_week_start(today: date | None = None) -> date:
    """Week the plan applies to: current Mon–Sun, or next week if Sat/Sun (digest day)."""
    today = today or date.today()
    this_monday = monday_of(today)
    if today.weekday() >= 5:  # Sat/Sun → upcoming week
        return this_monday + timedelta(days=7)
    return this_monday


def current_week_start(today: date | None = None) -> date:
    return monday_of(today or date.today())


def parse_sets_json(raw: str | None) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for row in data:
        if not isinstance(row, dict):
            continue
        try:
            n = int(row.get("n") or row.get("set") or 0)
            kg = float(row.get("kg") or row.get("weight") or 0)
            reps = int(row.get("reps") or 0)
            rpe = int(row.get("rpe") or row.get("rpe_1_10") or 0)
        except (TypeError, ValueError):
            continue
        if n < 1:
            continue
        item = {"n": n, "kg": kg, "reps": reps}
        if 1 <= rpe <= 10:
            item["rpe"] = rpe
        out.append(item)
    return sorted(out, key=lambda x: x["n"])


def set_for_number(sets: list[dict[str, Any]], set_number: int) -> dict[str, Any] | None:
    for row in sets:
        if int(row.get("n") or 0) == int(set_number):
            return row
    return None


_GF_NEXT_RE = re.compile(
    r"(?im)^[ \t]*GF_NEXT:\s*"
    r"(?:none|"
    r"kg\s*=\s*([\d.,]+)\s+reps\s*=\s*(\d+)"
    r"(?:\s+rpe\s*=\s*(\d+))?)"
    r".*$"
)


def parse_gf_next(text: str) -> tuple[str, dict[str, Any] | None, bool]:
    """Strip GF_NEXT line from live_set reply.

    Returns (clean_text, suggest_or_None, explicit_none).
    Last matching GF_NEXT line wins.
    """
    if not text:
        return text, None, False
    lines = text.splitlines()
    kept: list[str] = []
    suggest: dict[str, Any] | None = None
    explicit_none = False
    found = False
    for line in lines:
        stripped = line.strip()
        if not re.match(r"(?i)^GF_NEXT:\s*", stripped):
            kept.append(line)
            continue
        found = True
        m = _GF_NEXT_RE.match(stripped)
        if re.search(r"(?i)^GF_NEXT:\s*none\b", stripped):
            explicit_none = True
            suggest = None
            continue
        if not m or m.group(1) is None:
            continue
        kg_s, reps_s, rpe_s = m.group(1), m.group(2), m.group(3)
        try:
            kg = float(str(kg_s).replace(",", "."))
            reps = int(reps_s)
        except (TypeError, ValueError):
            continue
        suggest = {"kg": kg, "reps": reps}
        explicit_none = False  # later numeric overrides earlier none
        if rpe_s is not None:
            try:
                suggest["rpe"] = int(rpe_s)
            except (TypeError, ValueError):
                pass
    if not found:
        return text, None, False
    clean = "\n".join(kept).strip()
    return clean, suggest, explicit_none


def planned_target_from_fsm(
    data: dict[str, Any],
    *,
    set_number: int,
    drop_index: int = 0,
) -> dict[str, Any] | None:
    """Resolve AI proposal for a logged set: live_suggest (same set) > week_plan slot."""
    if int(drop_index or 0) != 0:
        return None
    live = data.get("live_suggest")
    if isinstance(live, dict) and live.get("kg") is not None and live.get("reps") is not None:
        # Reject tip meant for another exercise (late async reply race)
        tip_ex = live.get("exercise_id")
        cur_ex = data.get("exercise_id")
        if tip_ex is not None and cur_ex is not None and int(tip_ex) != int(cur_ex):
            pass  # fall through to week_plan
        else:
            live_set = live.get("for_set")
            try:
                set_ok = live_set is not None and int(live_set) == int(set_number)
            except (TypeError, ValueError):
                set_ok = False
            # Require for_set match — unbound tip must not override week_plan for all sets
            if set_ok:
                try:
                    out: dict[str, Any] = {
                        "planned_kg": float(live["kg"]),
                        "planned_reps": int(live["reps"]),
                        "plan_source": "live",
                    }
                    if live.get("rpe") is not None:
                        try:
                            out["planned_rpe"] = int(live["rpe"])
                        except (TypeError, ValueError):
                            pass
                    return out
                except (TypeError, ValueError):
                    pass
    week_plan = data.get("week_plan")
    if not isinstance(week_plan, dict):
        return None
    sets = week_plan.get("sets") or []
    if not isinstance(sets, list):
        return None
    row = set_for_number(sets, int(set_number))
    if not row:
        return None
    kg = row.get("kg")
    reps = row.get("reps")
    if kg is None and reps is None:
        return None
    out = {"plan_source": "week_plan"}
    if kg is not None:
        try:
            out["planned_kg"] = float(kg)
        except (TypeError, ValueError):
            pass
    if reps is not None:
        try:
            out["planned_reps"] = int(reps)
        except (TypeError, ValueError):
            pass
    if row.get("rpe") is not None:
        try:
            out["planned_rpe"] = int(row["rpe"])
        except (TypeError, ValueError):
            pass
    if "planned_kg" not in out and "planned_reps" not in out:
        return None
    return out


def extract_json_object(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    cleaned = text.strip()
    # Prefer closed fence; else strip a dangling opening ```json
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    elif cleaned.lstrip().startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned.lstrip(), count=1, flags=re.I)
        cleaned = re.sub(r"\s*```\s*$", "", cleaned).strip()
    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            data = json.loads(cleaned[start : end + 1])
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
    salvaged = _salvage_exercises(cleaned)
    if salvaged:
        return {"exercises": salvaged}
    return None


def _salvage_exercises(raw: str) -> list[dict[str, Any]]:
    """Pull fully-formed exercise objects out of truncated week_plan JSON.

    Uses brace-depth scan (not a non-greedy regex) so nested ``sets`` objects
    do not cut the match short.
    """
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for m in re.finditer(r'\{\s*"exercise_id"\s*:', raw):
        start = m.start()
        depth = 0
        in_str = False
        esc = False
        end: int | None = None
        for i in range(start, len(raw)):
            ch = raw[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end is None:
            continue
        try:
            obj = json.loads(raw[start:end])
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or "exercise_id" not in obj:
            continue
        try:
            eid = int(obj["exercise_id"])
        except (TypeError, ValueError):
            continue
        if eid in seen:
            continue
        seen.add(eid)
        out.append(obj)
    return out


EXERCISE_CHUNK = 4
WEEK_PLAN_MAX_TOKENS = 6144
SETTING_LAST_PREVIEW = "hidden_week_plan_last_preview"
SETTING_RUN_HISTORY = "hidden_week_plan_run_history"
PREVIEW_CHUNK = 3500
HISTORY_MAX = 20

# In-process run flag (single systemd worker)
_job_lock = asyncio.Lock()
_job_running: dict[str, Any] | None = None


def is_week_plan_running() -> bool:
    return _job_running is not None


def get_week_plan_run_status() -> dict[str, Any] | None:
    """Snapshot of current run, or None if idle."""
    if _job_running is None:
        return None
    return dict(_job_running)


def set_week_plan_progress(**fields: Any) -> None:
    """Update live progress fields while a job is running (no-op if idle)."""
    global _job_running
    if _job_running is None:
        return
    _job_running.update(fields)
    _job_running["updated_at"] = datetime.now(timezone.utc).isoformat()


def _progress_bar(fraction: float, *, width: int = 10) -> str:
    frac = max(0.0, min(1.0, float(fraction)))
    filled = int(round(width * frac))
    filled = max(0, min(width, filled))
    return "█" * filled + "░" * (width - filled)


def _eta_label(started_at: str | None, done: float, total: float) -> str | None:
    """Rough ETA from elapsed / progress. Returns Russian short label or None."""
    if not started_at or total <= 0 or done <= 0:
        return None
    try:
        started = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    if elapsed < 5:
        return None
    remaining = elapsed * (total - done) / done
    if remaining < 45:
        return "~минута"
    if remaining < 90:
        return "~1–2 мин"
    mins = max(1, int(round(remaining / 60)))
    if mins <= 15:
        return f"~{mins} мин"
    return f"~{mins // 5 * 5}+ мин"


async def load_run_history(session: AsyncSession) -> list[dict[str, Any]]:
    row = await session.get(AppSetting, SETTING_RUN_HISTORY)
    if not row or not (row.value or "").strip():
        return []
    try:
        data = json.loads(row.value)
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


async def append_run_history(session: AsyncSession, entry: dict[str, Any]) -> None:
    hist = await load_run_history(session)
    hist.insert(0, entry)
    hist = hist[:HISTORY_MAX]
    value = json.dumps(hist, ensure_ascii=False)
    row = await session.get(AppSetting, SETTING_RUN_HISTORY)
    if row is None:
        session.add(AppSetting(key=SETTING_RUN_HISTORY, value=value))
    else:
        row.value = value
    await session.commit()


def _format_live_progress_lines(run: dict[str, Any], *, job: str) -> list[str]:
    """Pretty progress block under the running status line."""
    out: list[str] = [""]
    if job == "program_review":
        phase = str(run.get("phase") or "prepare")
        labels = {
            "prepare": "сборка программы",
            "llm": "ждём ответ ИИ…",
            "save": "сохраняю результат",
        }
        step = {"prepare": 1, "llm": 2, "save": 3}.get(phase, 1)
        frac = step / 3
        bar = _progress_bar(frac)
        pct = int(round(frac * 100))
        out.append(f"<code>{bar}</code>  {pct}%")
        out.append(f"шаг {step}/3 · {ui.esc(labels.get(phase, phase))}")
        return out

    total = int(run.get("total_athletes") or 0)
    done = int(run.get("done_athletes") or 0)
    ok_n = int(run.get("ok_athletes") or 0)
    fail_n = int(run.get("fail_athletes") or 0)
    saved = int(run.get("saved") or 0)
    cur_code = run.get("current_code")
    chunk = run.get("chunk")
    chunks_total = run.get("chunks_total")

    frac_athletes = float(done)
    if cur_code and chunks_total:
        try:
            frac_athletes += max(0, int(chunk or 0)) / max(1, int(chunks_total))
        except (TypeError, ValueError):
            pass
    denom = float(total) if total > 0 else 1.0
    frac = min(0.99, frac_athletes / denom) if total > 0 else 0.0
    if done >= total > 0 and not cur_code:
        frac = 1.0
    bar = _progress_bar(frac)
    pct = int(round(frac * 100))
    out.append(f"<code>{bar}</code>  {pct}%")

    if total > 0:
        left = max(0, total - done - (1 if cur_code else 0))
        out.append(
            f"<b>{done}/{total}</b> атл. готово"
            + (f" · осталось <b>{left}</b>" if left or cur_code else "")
        )
    else:
        out.append("считаю атлетов…")

    if cur_code:
        chunk_s = ""
        if chunk and chunks_total:
            chunk_s = f" · чанк {int(chunk)}/{int(chunks_total)}"
        out.append(f"сейчас · <b>{ui.esc(str(cur_code))}</b>{chunk_s}")

    bits: list[str] = []
    if ok_n or fail_n:
        bits.append(f"ок {ok_n}" + (f" · fail {fail_n}" if fail_n else ""))
    if saved:
        bits.append(f"+{saved} упр.")
    eta = _eta_label(run.get("started_at"), frac_athletes, denom if total else 0)
    if eta:
        bits.append(f"⏱ {eta}")
    if bits:
        out.append(" · ".join(bits))
    return out



async def exercises_for_week(
    session: AsyncSession,
    week_start: date,
    *,
    crew_id: int | None = None,
) -> list[TemplateExercise]:
    """Unique template exercises from schedule Mon–Sun of week_start (crew-scoped)."""
    by_id: dict[int, TemplateExercise] = {}
    for offset in range(7):
        day = week_start + timedelta(days=offset)
        tpl = await get_template_for_weekday(
            session, day.weekday(), crew_id=crew_id
        )
        if not tpl:
            continue
        for ex in tpl.exercises or []:
            by_id[ex.id] = ex
    return sorted(by_id.values(), key=lambda e: (e.template_id, e.position, e.id))


def _target_exercises_payload(
    exercises: list[TemplateExercise],
    *,
    machines: dict[str, str | None] | None = None,
) -> list[dict[str, Any]]:
    from app.services.archive import name_key

    rows: list[dict[str, Any]] = []
    for ex in exercises:
        machine = getattr(ex, "machine_name", None)
        if not machine and machines is not None:
            machine = machines.get(name_key(ex.name))
        rows.append(
            {
                "exercise_id": ex.id,
                "name": ex.name,
                "machine_name": machine,
                "superset_pair_key": getattr(ex, "superset_pair_key", None),
                "bodyweight": bool(getattr(ex, "bodyweight", False)),
                "target_sets": ex.target_sets,
                "target_reps_min": ex.target_reps_min,
                "target_reps_max": ex.target_reps_max,
                "weight_step": ex.weight_step,
            }
        )
    return rows


async def get_plan(
    session: AsyncSession,
    *,
    user_id: int,
    exercise_id: int,
    week_start: date | None = None,
) -> UserExerciseWeekPlan | None:
    """Active plan: prefer current week, else next week if present."""
    weeks: list[date] = []
    if week_start is not None:
        weeks.append(week_start)
    else:
        cur = current_week_start()
        nxt = cur + timedelta(days=7)
        weeks.extend([cur, nxt])
    for ws in weeks:
        row = (
            await session.execute(
                select(UserExerciseWeekPlan).where(
                    UserExerciseWeekPlan.user_id == user_id,
                    UserExerciseWeekPlan.exercise_id == exercise_id,
                    UserExerciseWeekPlan.week_start == ws,
                )
            )
        ).scalar_one_or_none()
        if row:
            return row
    return None


def plan_to_live_blob(plan: UserExerciseWeekPlan | None) -> dict[str, Any] | None:
    if not plan:
        return None
    return {
        "week_start": plan.week_start.isoformat(),
        "advice": (plan.advice or "")[:500],
        "sets": parse_sets_json(plan.sets_json),
    }


def format_plan_card_html(plan: UserExerciseWeekPlan) -> str:
    import html as html_mod

    sets = parse_sets_json(plan.sets_json)
    lines = [
        f"<b>План ИИ</b> · неделя с {html_mod.escape(ui.format_user_date(plan.week_start))}"
    ]
    for s in sets:
        rpe = s.get("rpe")
        rpe_s = f" @RPE{rpe}" if rpe else ""
        lines.append(
            f"· подход {s['n']}: <b>{s['kg']:g}×{s['reps']}</b>{rpe_s}"
        )
    advice = (plan.advice or "").strip()
    if advice:
        lines.append("")
        lines.append(html_mod.escape(advice))
    return "\n".join(lines)


async def _upsert_plan(
    session: AsyncSession,
    *,
    user_id: int,
    exercise_id: int,
    week_start: date,
    advice: str | None,
    sets: list[dict[str, Any]],
    usage_log_id: int | None,
) -> None:
    existing = (
        await session.execute(
            select(UserExerciseWeekPlan).where(
                UserExerciseWeekPlan.user_id == user_id,
                UserExerciseWeekPlan.exercise_id == exercise_id,
                UserExerciseWeekPlan.week_start == week_start,
            )
        )
    ).scalar_one_or_none()
    payload = json.dumps(sets, ensure_ascii=False)
    if existing:
        existing.advice = advice
        existing.sets_json = payload
        existing.usage_log_id = usage_log_id
    else:
        session.add(
            UserExerciseWeekPlan(
                user_id=user_id,
                exercise_id=exercise_id,
                week_start=week_start,
                advice=advice,
                sets_json=payload,
                usage_log_id=usage_log_id,
            )
        )
    # Sync suggested_weight from first set
    if sets:
        kg = float(sets[0].get("kg") or 0)
        if kg > 0:
            st = (
                await session.execute(
                    select(UserExerciseState).where(
                        UserExerciseState.user_id == user_id,
                        UserExerciseState.exercise_id == exercise_id,
                    )
                )
            ).scalar_one_or_none()
            if st:
                st.suggested_weight = kg
            else:
                # Do not invent working_weight — athlete never lifted this yet
                session.add(
                    UserExerciseState(
                        user_id=user_id,
                        exercise_id=exercise_id,
                        suggested_weight=kg,
                    )
                )


async def run_week_plan_for_user(
    session: AsyncSession,
    user: User,
    *,
    week_start: date,
    exercises: list[TemplateExercise] | None = None,
) -> dict[str, Any]:
    """Call LLM for one athlete (chunked) and upsert plans. Returns summary dict."""
    exs = (
        exercises
        if exercises is not None
        else await exercises_for_week(
            session, week_start, crew_id=user.active_crew_id
        )
    )
    if not exs:
        return {
            "user_id": user.id,
            "code": user.short_code,
            "ok": False,
            "error": "no_exercises",
            "saved": 0,
        }

    ctx = await build_coach_context(session, user.id, kind="week_plan")
    allowed = {ex.id for ex in exs}
    saved_total = 0
    raw_parts: list[str] = []
    errors: list[str] = []
    n_chunks = (len(exs) + EXERCISE_CHUNK - 1) // EXERCISE_CHUNK

    from app.services.archive import name_key, resolve_machine_for_name

    machines: dict[str, str | None] = {}
    for ex in exs:
        key = name_key(ex.name)
        if key in machines:
            continue
        machines[key] = (ex.machine_name or None) or await resolve_machine_for_name(
            session, ex.name
        )

    for i in range(0, len(exs), EXERCISE_CHUNK):
        chunk = exs[i : i + EXERCISE_CHUNK]
        chunk_i = i // EXERCISE_CHUNK + 1
        set_week_plan_progress(
            current_code=user.short_code,
            chunk=chunk_i,
            chunks_total=n_chunks,
        )
        payload = {
            **ctx,
            "kind": "week_plan",
            "week_start": week_start.isoformat(),
            "target_exercises": _target_exercises_payload(chunk, machines=machines),
            "chunk": f"{chunk_i}/{n_chunks}",
        }
        raw = await request_coach(
            kind="week_plan",
            athlete=payload,
            focus={"week_start": week_start.isoformat()},
            history=[],
            user_id=user.id,
            user_label=user.short_code,
            max_tokens=WEEK_PLAN_MAX_TOKENS,
        )
        if not raw:
            errors.append(f"chunk{chunk_i}:llm_empty")
            continue
        parsed = extract_json_object(raw)
        if not parsed:
            # One retry — И often truncates verbose JSON mid-object
            raw_retry = await request_coach(
                kind="week_plan",
                athlete={
                    **payload,
                    "retry": True,
                    "hint": "Ответ короче: advice ≤2 предложения, только JSON, "
                    "только exercise_id из target_exercises этого chunk.",
                },
                focus={"week_start": week_start.isoformat()},
                history=[],
                user_id=user.id,
                user_label=user.short_code,
                max_tokens=WEEK_PLAN_MAX_TOKENS,
            )
            if raw_retry:
                raw = raw_retry
                parsed = extract_json_object(raw)
        raw_parts.append(raw)
        if not parsed:
            errors.append(f"chunk{chunk_i}:json_parse")
            continue
        items = parsed.get("exercises")
        if not isinstance(items, list):
            errors.append(f"chunk{chunk_i}:bad_schema")
            continue
        # Keep only ids from this chunk (model sometimes dumps the whole week)
        chunk_allowed = {ex.id for ex in chunk}
        chunk_saved = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                ex_id = int(item.get("exercise_id"))
            except (TypeError, ValueError):
                continue
            if ex_id not in allowed or ex_id not in chunk_allowed:
                continue
            sets_raw = item.get("sets") or []
            sets: list[dict[str, Any]] = []
            if isinstance(sets_raw, list):
                for s in sets_raw:
                    if not isinstance(s, dict):
                        continue
                    try:
                        n = int(s.get("n") or s.get("set") or 0)
                        kg = float(s.get("kg") or s.get("weight") or 0)
                        reps = int(s.get("reps") or 0)
                        rpe = int(s.get("rpe") or 0)
                    except (TypeError, ValueError):
                        continue
                    if n < 1 or kg <= 0 or reps <= 0:
                        continue
                    row: dict[str, Any] = {"n": n, "kg": kg, "reps": reps}
                    if 1 <= rpe <= 10:
                        row["rpe"] = rpe
                    sets.append(row)
            sets = sorted(sets, key=lambda x: x["n"])
            if not sets:
                continue
            advice = item.get("advice")
            advice_s = str(advice).strip()[:1200] if advice else None
            await _upsert_plan(
                session,
                user_id=user.id,
                exercise_id=ex_id,
                week_start=week_start,
                advice=advice_s,
                sets=sets,
                usage_log_id=None,
            )
            chunk_saved += 1
            saved_total += 1
        # Release write locks between LLM chunks (SQLite + concurrent live_set)
        if chunk_saved:
            await session.commit()
        elif items:
            errors.append(f"chunk{chunk_i}:no_sets_saved")

    full_raw = "\n\n---\n\n".join(raw_parts)
    if saved_total > 0:
        return {
            "user_id": user.id,
            "code": user.short_code,
            "ok": True,
            "saved": saved_total,
            "raw_preview": full_raw,
            "warnings": errors or None,
        }
    err = "llm_empty"
    if errors:
        if all(e.endswith("llm_empty") for e in errors):
            err = "llm_empty"
        elif any(e.endswith("json_parse") for e in errors):
            err = "json_parse"
        else:
            err = errors[0]
    return {
        "user_id": user.id,
        "code": user.short_code,
        "ok": False,
        "error": err,
        "saved": 0,
        "raw_preview": full_raw or None,
        "warnings": errors or None,
    }


async def run_week_plan_batch(
    *,
    week_start: date | None = None,
    users: list[User] | None = None,
    only_user_id: int | None = None,
) -> dict[str, Any]:
    """Run week_plan for onboarded users (or one)."""
    settings = get_settings()
    tz = ZoneInfo(settings.timezone)
    today = datetime.now(tz).date()
    ws = week_start or target_week_start(today)

    if await get_nn_status() != NnStatus.online:
        return {"ok": False, "error": "nn_offline", "week_start": ws.isoformat(), "results": []}

    async with SessionLocal() as session:
        if users is None:
            q = select(User).where(User.onboarding_done.is_(True))
            if only_user_id is not None:
                q = q.where(User.id == only_user_id)
            users = list((await session.execute(q)).scalars().all())
        user_ids = [u.id for u in users]

    results: list[dict[str, Any]] = []
    set_week_plan_progress(
        job="week_plan",
        total_athletes=len(user_ids),
        done_athletes=0,
        ok_athletes=0,
        fail_athletes=0,
        saved=0,
        current_code=None,
        chunk=None,
        chunks_total=None,
        phase="athletes",
    )
    for uid in user_ids:
        async with SessionLocal() as session:
            user = await session.get(User, uid)
            if not user:
                continue
            try:
                exs = await exercises_for_week(
                    session, ws, crew_id=user.active_crew_id
                )
            except Exception as exc:
                logger.exception("week_plan exercises user=%s", uid)
                results.append(
                    {
                        "user_id": uid,
                        "code": user.short_code,
                        "ok": False,
                        "error": str(exc)[:200],
                        "saved": 0,
                    }
                )
                continue
            n_chunks = (len(exs) + EXERCISE_CHUNK - 1) // EXERCISE_CHUNK
            set_week_plan_progress(
                current_code=user.short_code,
                chunk=0,
                chunks_total=n_chunks or None,
                phase="athlete",
            )
            try:
                res = await run_week_plan_for_user(
                    session, user, week_start=ws, exercises=exs
                )
                results.append(res)
            except Exception as exc:
                logger.exception("week_plan failed user=%s", uid)
                results.append(
                    {
                        "user_id": uid,
                        "code": user.short_code if user else None,
                        "ok": False,
                        "error": str(exc)[:200],
                        "saved": 0,
                    }
                )
            ok_n = sum(1 for r in results if r.get("ok"))
            fail_n = sum(1 for r in results if not r.get("ok"))
            saved_n = sum(int(r.get("saved") or 0) for r in results)
            set_week_plan_progress(
                done_athletes=len(results),
                ok_athletes=ok_n,
                fail_athletes=fail_n,
                saved=saved_n,
                current_code=None,
                chunk=None,
                chunks_total=None,
            )

    ok_n = sum(1 for r in results if r.get("ok"))
    saved_n = sum(int(r.get("saved") or 0) for r in results)
    return {
        "ok": ok_n > 0,
        "week_start": ws.isoformat(),
        "athletes": len(results),
        "ok_athletes": ok_n,
        "exercises_saved": saved_n,
        "target_exercise_n": saved_n,
        "results": results,
    }


def format_batch_summary(report: dict[str, Any], *, max_preview: int = 800) -> str:
    week_label = ui.format_user_date(report.get("week_start"))
    if report.get("error") == "nn_offline":
        return "ИИ офлайн — week_plan не запущен"
    if report.get("error") == "no_exercises":
        return f"Нет упражнений в расписании на неделю {week_label}"

    lines = [
        f"Прогноз недели · с {week_label}",
        f"Атлетов: {report.get('ok_athletes', 0)}/{report.get('athletes', 0)} ок",
        f"Упражнений записано: {report.get('exercises_saved', 0)} "
        f"(целевых в шаблонах: {report.get('target_exercise_n', 0)})",
        "",
        "Полный raw — кнопками «📜 Превью» ниже (не обрезается).",
    ]
    for r in report.get("results") or []:
        code = r.get("code") or r.get("user_id")
        if r.get("ok"):
            warn = r.get("warnings")
            extra = f" (warn: {', '.join(warn)})" if warn else ""
            lines.append(f"· {code}: +{r.get('saved')} упр.{extra}")
        else:
            lines.append(f"· {code}: FAIL ({r.get('error')})")
            if r.get("raw_preview"):
                lines.append("  → есть raw, раскрой превью")
    text = "\n".join(lines)
    if len(text) > 3500:
        text = text[:3490] + "…"
    return text


async def save_last_force_preview(session: AsyncSession, report: dict[str, Any]) -> None:
    """Persist per-athlete raw for expand buttons in admin."""
    payload = {
        "week_start": report.get("week_start"),
        "athletes": [
            {
                "user_id": r.get("user_id"),
                "code": r.get("code"),
                "ok": bool(r.get("ok")),
                "error": r.get("error"),
                "saved": r.get("saved"),
                "raw": r.get("raw_preview") or "",
            }
            for r in (report.get("results") or [])
            if r.get("user_id") is not None
        ],
    }
    value = json.dumps(payload, ensure_ascii=False)
    # Cap stored blob to ~200k chars
    if len(value) > 200_000:
        for a in payload["athletes"]:
            a["raw"] = (a.get("raw") or "")[:20_000]
        value = json.dumps(payload, ensure_ascii=False)
    row = await session.get(AppSetting, SETTING_LAST_PREVIEW)
    if row is None:
        session.add(AppSetting(key=SETTING_LAST_PREVIEW, value=value))
    else:
        row.value = value
    await session.commit()


async def load_last_force_preview(session: AsyncSession) -> dict[str, Any] | None:
    row = await session.get(AppSetting, SETTING_LAST_PREVIEW)
    if not row or not (row.value or "").strip():
        return None
    try:
        data = json.loads(row.value)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def preview_athlete_raw(store: dict[str, Any], user_id: int) -> tuple[str, str]:
    """Returns (label, raw_text)."""
    for a in store.get("athletes") or []:
        if int(a.get("user_id") or 0) == int(user_id):
            code = a.get("code") or str(user_id)
            status = "OK" if a.get("ok") else f"FAIL ({a.get('error')})"
            raw = a.get("raw") or "—"
            return f"{code} · {status}", str(raw)
    return str(user_id), "Нет сохранённого превью"

def _chunk_text(text: str, limit: int = 3500) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    buf: list[str] = []
    size = 0
    for line in text.split("\n"):
        add = len(line) + (1 if buf else 0)
        if buf and size + add > limit:
            chunks.append("\n".join(buf))
            buf = [line]
            size = len(line)
        else:
            buf.append(line)
            size += add
    if buf:
        chunks.append("\n".join(buf))
    return chunks


async def format_saved_plans_detail(
    session: AsyncSession,
    *,
    week_start: date,
    user_ids: list[int] | None = None,
) -> str:
    """Human-readable plans from DB after a run."""
    q = (
        select(UserExerciseWeekPlan, User, TemplateExercise)
        .join(User, User.id == UserExerciseWeekPlan.user_id)
        .join(TemplateExercise, TemplateExercise.id == UserExerciseWeekPlan.exercise_id)
        .where(UserExerciseWeekPlan.week_start == week_start)
        .order_by(User.short_code, TemplateExercise.position, TemplateExercise.id)
    )
    if user_ids:
        q = q.where(UserExerciseWeekPlan.user_id.in_(user_ids))
    rows = list((await session.execute(q)).all())
    if not rows:
        return f"В БД нет планов на неделю с {ui.format_user_date(week_start)}."

    lines = [f"Результат планов · неделя с {ui.format_user_date(week_start)}", ""]
    current_code: str | None = None
    for plan, user, ex in rows:
        code = user.short_code or str(user.id)
        if code != current_code:
            if current_code is not None:
                lines.append("")
            lines.append(f"══ {code} ({user.display_name or '—'}) ══")
            current_code = code
        machine = f" [{ex.machine_name}]" if ex.machine_name else ""
        lines.append(f"• {ex.name}{machine}")
        for s in parse_sets_json(plan.sets_json):
            rpe = s.get("rpe")
            rpe_s = f" @RPE{rpe}" if rpe else ""
            lines.append(f"  {s['n']}: {s['kg']:g}×{s['reps']}{rpe_s}")
        advice = (plan.advice or "").strip()
        if advice:
            lines.append(f"  Совет: {advice}")
    return "\n".join(lines)


async def send_admin_result_messages(
    bot: Bot,
    admin_telegram_id: int,
    *parts: str,
) -> int:
    """Send one or more plain-text result messages. Returns count sent."""
    sent = 0
    for part in parts:
        for chunk in _chunk_text(part):
            try:
                await bot.send_message(admin_telegram_id, chunk)
                sent += 1
            except Exception:
                logger.exception("failed to DM week_plan chunk")
    return sent


async def maybe_run_scheduled_week_plan(bot: Bot | None = None) -> None:
    """Same hour/weekday as week digests; dedup via RecapSent chat_id=0."""
    global _job_running
    from app.services.reminders import _already_sent, _mark_sent
    from app.services.scheduled_tasks import is_cancelled_today

    if await is_cancelled_today("week_plan"):
        logger.info("week_plan scheduled skipped — cancelled today")
        return

    settings = get_settings()
    tz = ZoneInfo(settings.timezone)
    now = datetime.now(tz)
    today = now.date()
    if not (
        now.hour == settings.week_digest_hour
        and today.weekday() == settings.week_digest_weekday
    ):
        return

    async with SessionLocal() as session:
        if await _already_sent(session, 0, today, "ai_week_plan"):
            return

    if _job_lock.locked() or _job_running is not None:
        logger.info("week_plan scheduled skipped — already running")
        return

    async with _job_lock:
        async with SessionLocal() as session:
            if await _already_sent(session, 0, today, "ai_week_plan"):
                return
        _job_running = {
            "job": "week_plan",
            "scope": "cron",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "total_athletes": 0,
            "done_athletes": 0,
            "phase": "start",
        }
        report: dict[str, Any] = {}
        try:
            report = await run_week_plan_batch()
            async with SessionLocal() as session:
                # Only dedup-mark on partial/full success so a total fail can retry same day
                if report.get("ok") or int(report.get("exercises_saved") or 0) > 0:
                    await _mark_sent(session, 0, today, "ai_week_plan")
                await append_run_history(
                    session,
                    {
                        "at": datetime.now(timezone.utc).isoformat(),
                        "scope": "cron",
                        "ok": bool(report.get("ok")),
                        "athletes": report.get("athletes"),
                        "ok_athletes": report.get("ok_athletes"),
                        "saved": report.get("exercises_saved"),
                        "target": report.get("target_exercise_n"),
                        "week_start": report.get("week_start"),
                        "error": report.get("error"),
                    },
                )
        finally:
            _job_running = None

    logger.info(
        "week_plan scheduled: ok=%s athletes=%s saved=%s",
        report.get("ok"),
        report.get("athletes"),
        report.get("exercises_saved"),
    )
    if bot is not None and report.get("results"):
        _ = bot


async def force_week_plan(
    bot: Bot,
    *,
    admin_telegram_id: int,
    only_user_id: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Run job and DM admin a summary + full readable plans from DB.

    Returns (panel_text, report) — report used for expand-preview buttons.
    """
    global _job_running
    if _job_running is not None or _job_lock.locked():
        run = get_week_plan_run_status() or {}
        started = ui.format_user_datetime(run.get("started_at"))
        return (
            f"Уже выполняется (с {started}, {run.get('scope')}). "
            "Дождись окончания или обнови статус.",
            {},
        )

    scope = f"me:{only_user_id}" if only_user_id is not None else "all"
    async with _job_lock:
        _job_running = {
            "job": "week_plan",
            "scope": scope,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "admin_telegram_id": admin_telegram_id,
            "total_athletes": 0,
            "done_athletes": 0,
            "phase": "start",
        }
        report: dict[str, Any] = {}
        try:
            report = await run_week_plan_batch(only_user_id=only_user_id)
            async with SessionLocal() as session:
                await append_run_history(
                    session,
                    {
                        "at": datetime.now(timezone.utc).isoformat(),
                        "scope": scope,
                        "ok": bool(report.get("ok")),
                        "athletes": report.get("athletes"),
                        "ok_athletes": report.get("ok_athletes"),
                        "saved": report.get("exercises_saved"),
                        "target": report.get("target_exercise_n"),
                        "week_start": report.get("week_start"),
                        "error": report.get("error"),
                    },
                )
        finally:
            _job_running = None

    if not report:
        return "Job оборвался без результата.", {}

    summary = format_batch_summary(report)

    week_raw = report.get("week_start")
    try:
        week_start = date.fromisoformat(str(week_raw)) if week_raw else target_week_start()
    except ValueError:
        week_start = target_week_start()

    user_ids: list[int] | None = None
    if only_user_id is not None:
        user_ids = [only_user_id]
    else:
        user_ids = [
            int(r["user_id"])
            for r in (report.get("results") or [])
            if r.get("user_id") is not None
        ] or None

    async with SessionLocal() as session:
        await save_last_force_preview(session, report)
        detail = await format_saved_plans_detail(
            session, week_start=week_start, user_ids=user_ids
        )

    raw_bits: list[str] = []
    for r in report.get("results") or []:
        preview = r.get("raw_preview")
        if not preview:
            continue
        code = r.get("code") or r.get("user_id")
        tag = "OK" if r.get("ok") else "FAIL"
        raw_bits.append(f"--- {code} [{tag}] raw ---\n{preview}")
    raw_block = "\n\n".join(raw_bits[:5])

    header = "🤫 Результат скрытого job: Прогноз недели"
    n = await send_admin_result_messages(
        bot,
        admin_telegram_id,
        f"{header}\n\n{summary}",
        detail,
    )
    if raw_block:
        for chunk in _chunk_text(raw_block):
            try:
                await bot.send_message(admin_telegram_id, ui.pre(chunk))
                n += 1
            except Exception:
                logger.exception("failed to DM week_plan raw chunk")
    panel = (
        f"{summary}\n\n"
        f"Полный результат отправлен в личку ({n} сообщ.).\n"
        "Кнопки «📜 Превью» — раскрыть raw без обрезки.\n"
        "Сырой request/response — также в «Запросы ИИ» (kind=week_plan)."
    )
    if len(panel) > 3500:
        panel = panel[:3490] + "…"
    return panel, report
