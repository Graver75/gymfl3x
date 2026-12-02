"""Hidden AI job: weekly per-exercise set prescriptions for athletes."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from app.services.clock import today_in_bot_tz
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import ui_copy as ui
from app.config import get_settings
from app.db.models import (
    AppSetting,
    SessionSet,
    SessionStatus,
    TemplateExercise,
    User,
    UserExerciseState,
    UserExerciseWeekPlan,
    WorkoutSession,
)
from app.db.session import SessionLocal
from app.services.coach_context import build_coach_context
from app.services.coach_usage import is_quota_exhausted
from app.services.nn_client import NnStatus, get_nn_status, request_coach_detailed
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


_ATHLETE_ERR_RU = {
    "no_exercises": "нет упражнений в расписании",
    "llm_empty": "ИИ не ответил",
    "json_parse": "ответ не разобрать",
    "bad_schema": "неверный формат ответа",
    "no_sets_saved": "подходы не сохранились",
    "missing_ex": "не все упражнения порции",
    "truncated": "ответ обрезан (~3k лимит провайдера)",
    "nn_offline": "ИИ офлайн",
    "429": "лимит запросов",
    "soft_block:rpm": "лимит частоты (RPM)",
    "soft_block:rpd": "дневной лимит запросов",
    "rpm": "лимит частоты (RPM)",
    "rpd": "дневной лимит запросов",
    "unknown": "причина неизвестна",
}


def athlete_error_label(err: object) -> str:
    """Russian label for per-athlete week_plan error codes (incl. «chunkN:code»)."""
    raw = str(err or "").strip()
    if not raw:
        return _ATHLETE_ERR_RU["unknown"]
    if raw.startswith("soft_block:"):
        return _ATHLETE_ERR_RU.get(raw, raw)
    m = re.fullmatch(r"chunk(\d+):(\w+)(?::(.*))?", raw)
    if m:
        code = m.group(2)
        extra = (m.group(3) or "").strip()
        if code == "soft_block":
            key = f"soft_block:{extra}" if extra else "soft_block:rpm"
            return f"порц.{m.group(1)} {_ATHLETE_ERR_RU.get(key, key)}"
        base = _ATHLETE_ERR_RU.get(code, code)
        if extra and code == "missing_ex":
            return f"порц.{m.group(1)} {base} ({extra})"
        return f"порц.{m.group(1)} {base}"
    return _ATHLETE_ERR_RU.get(raw, raw)


def _short_ex_name(name: object, *, limit: int = 24) -> str:
    s = str(name or "").strip()
    if len(s) <= limit:
        return s
    cut = s[: limit - 1].rsplit(" ", 1)[0]
    return (cut or s[: limit - 1]) + "…"


def _fmt_int_ranges(values: list[str]) -> str:
    """'1,2,3,5,6' → '1–3, 5–6'."""
    nums: list[int] = []
    for v in values:
        try:
            nums.append(int(str(v).strip()))
        except (TypeError, ValueError):
            continue
    if not nums:
        return ", ".join(values)
    nums = sorted(set(nums))
    ranges: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        ranges.append(str(start) if start == prev else f"{start}–{prev}")
        start = prev = n
    ranges.append(str(start) if start == prev else f"{start}–{prev}")
    return ", ".join(ranges)


def _compact_warning_labels(errs: list[object]) -> str:
    """Collapse chunk1:truncated, chunk2:missing_ex:26 into one short Russian line."""
    trunc: list[str] = []
    missing: list[str] = []
    empty: list[str] = []
    other: list[str] = []
    for e in errs:
        raw = str(e or "").strip()
        m = re.fullmatch(r"chunk(\d+):(\w+)(?::(.*))?", raw)
        if not m:
            other.append(athlete_error_label(raw))
            continue
        n, code, extra = m.group(1), m.group(2), (m.group(3) or "").strip()
        if code == "truncated":
            trunc.append(n)
        elif code == "missing_ex":
            missing.extend(x for x in extra.split(",") if x)
        elif code in {"llm_empty", "json_parse", "bad_schema", "no_sets_saved"}:
            empty.append(n)
        else:
            other.append(athlete_error_label(raw))
    parts: list[str] = []
    if trunc:
        parts.append(f"обрезан {_fmt_int_ranges(trunc)}")
    if missing:
        parts.append(f"нет id {_fmt_int_ranges(missing)}")
    if empty:
        parts.append(f"пусто {_fmt_int_ranges(empty)}")
    parts.extend(other)
    return " · ".join(parts) if parts else _ATHLETE_ERR_RU["unknown"]


def history_problems(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-athlete issues of a batch for run history: skipped, failed, partial."""
    out: list[dict[str, Any]] = []
    for code in report.get("skipped") or []:
        out.append({"code": code, "kind": "skip", "error": "no_exercises"})
    for r in report.get("results") or []:
        code = r.get("code") or r.get("user_id")
        if not r.get("ok"):
            out.append({"code": code, "kind": "fail", "error": r.get("error")})
        elif r.get("warnings"):
            out.append({"code": code, "kind": "partial", "error": list(r["warnings"])})
    return out


def _format_problem_line(p: dict[str, Any]) -> str:
    mark = {"skip": "⏭", "fail": "❌", "partial": "⚠️"}.get(p.get("kind"), "•")
    code = ui.esc(str(p.get("code") or "?"))
    err = p.get("error")
    if isinstance(err, list):
        label = _compact_warning_labels(err)
    else:
        label = athlete_error_label(err)
    return f"{mark}  <b>{code}</b>  —  {ui.esc(label)}"


def format_hidden_hist_entry(h: dict[str, Any], *, full: bool = False) -> str:
    """One history row for hidden-AI admin screens."""
    at = ui.format_user_datetime(h.get("at"))
    scope = _hidden_scope_label(h.get("scope"))
    job = h.get("job") or "week_plan"
    if job == "program_review":
        if h.get("skipped"):
            mark = "⏭"
        elif h.get("ok"):
            mark = "✅"
        else:
            mark = "❌"
        reason = _hidden_reason_label(h.get("reason") or h.get("error"))
        lines = [
            f"{mark}  <b>программа</b>  ·  {ui.esc(scope)}",
            f"<code>{ui.esc(at)}</code>",
        ]
        if reason:
            lines.append(ui.esc(reason))
        return "\n".join(lines)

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
        mark = "⚠️"
    else:
        mark = "❌"
    if target not in (None, "", "?"):
        detail = f"{ok_a}/{n_a} атл  ·  +{saved}/{target} упр"
    else:
        detail = f"{ok_a}/{n_a} атл  ·  +{saved} упр"
    err = h.get("error") or h.get("reason")
    if err:
        detail = f"{detail}  ·  {ui.esc(athlete_error_label(err))}"
    lines = [
        f"{mark}  <b>прогноз</b>  ·  {ui.esc(scope)}",
        f"<code>{ui.esc(at)}</code>  ·  {detail}",
    ]
    problems = h.get("problems") or []
    limit = 8 if full else 4
    if problems:
        body = [_format_problem_line(p) for p in problems[:limit]]
        if len(problems) > limit:
            body.append(f"<i>…ещё {len(problems) - limit}</i>")
        lines.append("<blockquote>" + "\n".join(body) + "</blockquote>")
    return "\n".join(lines)


def _fit_telegram_html(lines: list[str], *, limit: int = 3800) -> str:
    """Drop trailing history/problem blocks instead of cutting mid-sentence."""
    text = "\n".join(lines)
    if len(text) <= limit:
        return text
    # Peel from the end: blank lines, then whole hist entries / problem blocks
    work = list(lines)
    while work and len("\n".join(work)) > limit:
        # Prefer dropping a trailing history entry (after «История»)
        try:
            hist_i = next(i for i, ln in enumerate(work) if ln == "<b>История</b>")
        except StopIteration:
            hist_i = -1
        if hist_i >= 0 and len(work) > hist_i + 1:
            work.pop()
            while work and work[-1] == "":
                work.pop()
            # If only the header left, drop it too
            if work and work[-1] == "<b>История</b>":
                work.pop()
                while work and work[-1] == "":
                    work.pop()
            continue
        work.pop()
    text = "\n".join(work)
    if len(text) <= limit:
        return text
    # Last resort: cut at last newline under limit
    cut = text[:limit].rsplit("\n", 1)[0]
    return (cut or text[: limit - 1]) + "…"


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
        job_title = "программа" if job == "program_review" else "прогноз"
        lines.append(f"🟢  <b>Выполняется</b>  ·  {ui.esc(job_title)}")
        lines.append(f"<i>{ui.esc(started)}  ·  {ui.esc(scope)}</i>")
        lines.extend(_format_live_progress_lines(run, job=job))
    else:
        lines.append("⚪  <b>Свободно</b>")
        lines.append("")
        lines.append("<b>Как устроено</b>")
        lines.append("• результат — в БД / карточке")
        lines.append("• форс → краткий отчёт тебе")
        lines.append("• авто — с недельным дайджестом")
    hist = history or []
    hist_n = 2 if run else 4
    if hist:
        lines.append("")
        lines.append("<b>История</b>")
        for h in hist[:hist_n]:
            lines.append("")
            lines.append(format_hidden_hist_entry(h))
    return _fit_telegram_html(lines)


def monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


def target_week_start(today: date | None = None) -> date:
    """Week the plan applies to: current Mon–Sun, or next week if Sat/Sun (digest day)."""
    today = today or today_in_bot_tz()
    this_monday = monday_of(today)
    if today.weekday() >= 5:  # Sat/Sun → upcoming week
        return this_monday + timedelta(days=7)
    return this_monday


def current_week_start(today: date | None = None) -> date:
    return monday_of(today or today_in_bot_tz())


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


def sanitize_gf_suggest(
    suggest: dict[str, Any] | None,
    *,
    bodyweight: bool = False,
) -> dict[str, Any] | None:
    """Drop / fix implausible GF_NEXT tips (kg↔reps swap, kg on bodyweight)."""
    if not suggest:
        return None
    try:
        kg = float(suggest.get("kg"))
        reps = int(suggest.get("reps"))
    except (TypeError, ValueError):
        return None
    if bodyweight:
        out = dict(suggest)
        out["kg"] = 0.0
        if reps < 1:
            return None
        out["reps"] = reps
        return out
    if kg < 0 or reps < 1:
        return None
    # Classic swap: tiny weight with huge reps looks like 12kg×80 instead of 80×12
    if reps >= 30 and 0 < kg < float(reps):
        return None
    if kg > 500 or reps > 100:
        return None
    out = dict(suggest)
    out["kg"] = kg
    out["reps"] = reps
    return out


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


# Provider hard-caps completion ~3k tokens — 2 exercises keep JSON under the ceiling.
EXERCISE_CHUNK = 2
WEEK_PLAN_MAX_TOKENS = 8192
# Tokenn/OpenAI-compat often hard-caps completion near 3k regardless of max_tokens
_PROVIDER_OUT_SOFT_CAP = 2800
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
            "prepare": "сборка",
            "llm": "ждём ИИ…",
            "save": "сохраняю",
        }
        step = {"prepare": 1, "llm": 2, "save": 3}.get(phase, 1)
        frac = step / 3
        bar = _progress_bar(frac)
        pct = int(round(frac * 100))
        out.append(f"<code>{bar}</code>  <b>{pct}%</b>")
        out.append(f"шаг {step}/3  ·  {ui.esc(labels.get(phase, phase))}")
        return out

    total = int(run.get("total_athletes") or 0)
    done = int(run.get("done_athletes") or 0)
    ok_n = int(run.get("ok_athletes") or 0)
    fail_n = int(run.get("fail_athletes") or 0)
    saved = int(run.get("saved") or 0)
    cur_code = run.get("current_code")
    chunk = run.get("chunk")
    chunks_total = run.get("chunks_total")
    phase = str(run.get("phase") or "")
    phase_ru = {
        "athletes": "список атлетов",
        "athlete": "подготовка",
        "llm": "ждём ИИ…",
        "retry": "добивка",
        "save": "пишу в БД",
        "recover": "добивка одиночных",
    }.get(phase, phase)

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
    eta = _eta_label(run.get("started_at"), frac_athletes, denom if total else 0)
    top = f"<code>{bar}</code>  <b>{pct}%</b>"
    if total > 0:
        top += f"  ·  <b>{done}/{total}</b>"
    if eta:
        top += f"  ·  {eta}"
    out.append(top)

    if cur_code:
        bits = [f"▶ <b>{ui.esc(str(cur_code))}</b>"]
        if chunks_total:
            bits.append(f"порция <b>{int(chunk or 0)}/{int(chunks_total)}</b>")
        if phase_ru:
            bits.append(ui.esc(phase_ru))
        out.append("  ·  ".join(bits))
        names = run.get("chunk_exercises") or []
        if names:
            shown = " · ".join(ui.esc(_short_ex_name(n)) for n in names[:4])
            out.append(f"<i>{shown}</i>")

    stats: list[str] = []
    if ok_n or fail_n:
        stats.append(f"ок {ok_n}" + (f" / ✗ {fail_n}" if fail_n else ""))
    if saved:
        stats.append(f"+{saved} упр")
    if stats:
        out.append("  ·  ".join(stats))

    done_codes = run.get("done_codes") or []
    if done_codes:
        out.append("✓  " + " · ".join(ui.esc(str(x)) for x in done_codes[:8]))

    queue = run.get("queue") or []
    if queue:
        out.append("→  " + " · ".join(ui.esc(str(x)) for x in queue[:8]))

    problems = run.get("problems") or []
    if problems:
        body = [_format_problem_line(p) for p in problems[:5]]
        out.append("<blockquote>" + "\n".join(body) + "</blockquote>")
    return out



async def exercises_for_week(
    session: AsyncSession,
    week_start: date,
    *,
    crew_id: int | None = None,
) -> list[TemplateExercise]:
    """Unique template exercises from schedule Mon–Sun of week_start (crew-scoped).

    Rotation programs contribute every day in the cycle: the calendar week
    does not decide which letter is next.
    """
    from app.services.rotation import MODE_ROTATION, crew_mode, ordered_rotation_templates

    by_id: dict[int, TemplateExercise] = {}
    if crew_id is not None and await crew_mode(session, crew_id) == MODE_ROTATION:
        for tpl in await ordered_rotation_templates(session, crew_id):
            for ex in tpl.exercises or []:
                by_id[ex.id] = ex
        return sorted(by_id.values(), key=lambda e: (e.template_id, e.position, e.id))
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
                "bodyweight": bool(getattr(ex, "bodyweight", False))
                and not bool(getattr(ex, "timed", False)),
                "timed": bool(getattr(ex, "timed", False)),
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
    advice = ui.sanitize_coach_user_text((plan.advice or "").strip())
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


async def _wait_rpm_slot(*, max_wait_sec: float = 180.0) -> str | None:
    """Block until soft RPM gate clears. Returns remaining block reason or None."""
    deadline = asyncio.get_running_loop().time() + max_wait_sec
    while True:
        async with SessionLocal() as session:
            exhausted, reason = await is_quota_exhausted(session)
        if not exhausted:
            return None
        if reason != "rpm":
            return reason
        if asyncio.get_running_loop().time() >= deadline:
            return "rpm"
        await asyncio.sleep(5.0)


def _slim_week_plan_ctx(ctx: dict[str, Any], chunk_ids: set[int]) -> dict[str, Any]:
    """Keep only data needed for this chunk — smaller prompt → shorter answers."""
    out: dict[str, Any] = {
        "user": ctx.get("user"),
        "kind": "week_plan",
    }
    for key in ("window_days", "generated_at", "active_crew_id"):
        if key in ctx:
            out[key] = ctx[key]

    # States / plans / adherence for chunk exercises only
    states = ctx.get("exercise_state") or ctx.get("states") or []
    if isinstance(states, list):
        slim_states = []
        for st in states:
            if not isinstance(st, dict):
                continue
            eid = st.get("exercise_id") or st.get("ex_id") or st.get("id")
            try:
                if int(eid) in chunk_ids:
                    slim_states.append(st)
            except (TypeError, ValueError):
                continue
        if slim_states:
            out["exercise_state"] = slim_states

    for key in ("week_plans", "plan_adherence", "plan_calibration"):
        block = ctx.get(key)
        if isinstance(block, list):
            slim = []
            for row in block:
                if not isinstance(row, dict):
                    continue
                eid = row.get("exercise_id") or row.get("ex_id")
                try:
                    if eid is not None and int(eid) in chunk_ids:
                        slim.append(row)
                except (TypeError, ValueError):
                    continue
            if slim:
                out[key] = slim
        elif isinstance(block, dict) and key == "plan_calibration":
            by_ex = block.get("by_exercise") or {}
            if isinstance(by_ex, dict):
                slim_by = {
                    str(k): v
                    for k, v in by_ex.items()
                    if str(k).isdigit() and int(k) in chunk_ids
                }
                if slim_by:
                    out[key] = {**block, "by_exercise": slim_by}

    # Recent sessions: only sets for chunk exercises, last few sessions
    sessions = ctx.get("sessions") or []
    if isinstance(sessions, list):
        slim_sessions = []
        for sess in sessions[:8]:
            if not isinstance(sess, dict):
                continue
            by_ex = sess.get("by_ex") or []
            if isinstance(by_ex, list):
                kept = []
                for row in by_ex:
                    if not isinstance(row, dict):
                        continue
                    eid = row.get("ex_id") or row.get("exercise_id") or row.get("id")
                    try:
                        if int(eid) in chunk_ids:
                            kept.append(row)
                    except (TypeError, ValueError):
                        continue
                if kept:
                    slim_sessions.append(
                        {
                            k: sess.get(k)
                            for k in ("id", "date", "day", "template", "rpe")
                            if k in sess
                        }
                        | {"by_ex": kept}
                    )
            else:
                slim_sessions.append(sess)
        if slim_sessions:
            out["sessions"] = slim_sessions[:6]

    standards = ctx.get("standards") or []
    if isinstance(standards, list):
        slim_std = []
        for row in standards:
            if not isinstance(row, dict):
                continue
            eid = row.get("exercise_id") or row.get("ex_id")
            try:
                if eid is not None and int(eid) in chunk_ids:
                    slim_std.append(row)
            except (TypeError, ValueError):
                continue
        if slim_std:
            out["standards"] = slim_std

    return out


def _norm_key(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("ё", "е").lower()).strip()


# Explicit renames only. Do not merge exercises that merely share a generic
# machine_name («палка», «бабочка») — those are different movements.
EXERCISE_NAME_SYNONYMS: tuple[frozenset[str], ...] = (
    frozenset(
        {
            "Хаммер плечи",
            "Hammer Strength плечи",
            "Hammer Strength  плечи",
        }
    ),
)


def history_names_for(exercise_name: str) -> set[str]:
    """Template name plus explicit synonyms (normalized-key match)."""
    key = _norm_key(exercise_name)
    names = {exercise_name}
    for group in EXERCISE_NAME_SYNONYMS:
        if key in {_norm_key(n) for n in group}:
            names |= set(group)
            break
    return names


def _set_matches_exercise(ex: TemplateExercise, ss: SessionSet) -> bool:
    if ex.id is not None and ss.exercise_id == ex.id:
        return True
    keys = {_norm_key(n) for n in history_names_for(ex.name)}
    return _norm_key(ss.exercise_name) in keys


async def last_logged_sets(
    session: AsyncSession, user_id: int, exs: list[TemplateExercise]
) -> dict[int, list[dict[str, Any]]]:
    """Per template exercise: main sets of the athlete's latest session on it.

    Matches by exercise id or name, plus explicit synonyms only
    («Хаммер плечи» ↔ «Hammer Strength плечи»). Does not treat a shared
    machine_name as the same exercise. Empty → never done.
    """
    if not exs:
        return {}
    ids = {ex.id for ex in exs if ex.id is not None}
    all_names: set[str] = set()
    for ex in exs:
        all_names |= history_names_for(ex.name)
    match_clauses = []
    if ids:
        match_clauses.append(SessionSet.exercise_id.in_(ids))
    if all_names:
        match_clauses.append(SessionSet.exercise_name.in_(all_names))
    if not match_clauses:
        return {ex.id: [] for ex in exs}
    rows = (
        await session.execute(
            select(SessionSet, WorkoutSession.session_date)
            .join(WorkoutSession, WorkoutSession.id == SessionSet.session_id)
            .where(
                WorkoutSession.user_id == user_id,
                WorkoutSession.status == SessionStatus.finished,
                or_(*match_clauses),
            )
        )
    ).all()

    # (exercise.id) -> date -> sets
    by_ex_date: dict[int, dict[date, list[SessionSet]]] = {ex.id: {} for ex in exs}
    for ss, d in rows:
        for ex in exs:
            if _set_matches_exercise(ex, ss):
                by_ex_date[ex.id].setdefault(d, []).append(ss)

    out: dict[int, list[dict[str, Any]]] = {}
    for ex in exs:
        days = by_ex_date.get(ex.id) or {}
        if not days:
            out[ex.id] = []
            continue
        _d, sets = max(days.items(), key=lambda x: x[0])
        by_set: dict[int, list[SessionSet]] = {}
        for s in sets:
            by_set.setdefault(int(s.set_number or 0), []).append(s)
        main: list[dict[str, Any]] = []
        for _n, parts in sorted(by_set.items()):
            parts.sort(key=lambda s: (s.drop_index or 0, s.id or 0))
            main.append(
                {
                    "kg": float(parts[0].weight or 0),
                    "reps": int(parts[0].reps or 0),
                    "drop": any((p.drop_index or 0) > 0 for p in parts),
                }
            )
        out[ex.id] = main
    return out


def _round_down(kg: float) -> float:
    step = 2.5 if kg >= 10 else 0.5
    return max(step, (kg // step) * step)


def guard_plan_sets(
    ex: TemplateExercise,
    sets: list[dict[str, Any]],
    last: list[dict[str, Any]],
    pinned: float | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Bring an LLM plan in line with the program and the athlete's facts.

    · number of sets = program target_sets;
    · pinned working weight → every set is exactly that kg;
    · no drop below last time's working weight if last time was clean
      (no drop-sets, every set ≥ minimum reps); otherwise floor at 70% of last (do not go lower).
    Returns (sets, replacement advice when weight was corrected).
    """
    target = int(ex.target_sets or 0)
    if target > 0 and sets:
        sets = [dict(s) for s in sets[:target]]
        while len(sets) < target:
            sets.append({**sets[-1], "n": len(sets) + 1})
        for i, s in enumerate(sets, 1):
            s["n"] = i
    if pinned is not None and not ex.bodyweight and sets:
        if all(abs(s["kg"] - pinned) < 0.01 for s in sets):
            return sets, None
        for s in sets:
            s["kg"] = float(pinned)
        return sets, f"Рабочий вес закреплён: {pinned:g} кг — прогрессируй повторами."
    if ex.bodyweight or not last or not sets:
        return sets, None
    last_kg = max(s["kg"] for s in last)
    if last_kg <= 0:
        return sets, None
    lo = int(ex.target_reps_min or 1)
    clean = all(not s["drop"] and s["reps"] >= lo for s in last)
    floor = last_kg if clean else _round_down(last_kg * 0.7)
    if all(s["kg"] >= floor for s in sets):
        return sets, None
    for s in sets:
        s["kg"] = max(s["kg"], floor)
    if clean:
        note = (
            f"Держи не меньше {last_kg:g} кг — прошлый раз все подходы были чистыми."
        )
    else:
        note = f"Прошлый раз было тяжело ({last_kg:g} кг) — не ставь ниже {floor:g} кг."
    return sets, note


async def _persist_chunk_items(
    session: AsyncSession,
    *,
    user: User,
    week_start: date,
    items: list[Any],
    allowed: set[int],
    chunk_ids: set[int],
    by_id: dict[int, TemplateExercise] | None = None,
    last: dict[int, list[dict[str, Any]]] | None = None,
    pins: dict[int, float] | None = None,
) -> set[int]:
    """Upsert valid exercise plans from one LLM response. Returns saved ids."""
    saved_ids: set[int] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            ex_id = int(item.get("exercise_id"))
        except (TypeError, ValueError):
            continue
        if ex_id not in allowed or ex_id not in chunk_ids:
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
                if n < 1 or kg < 0 or reps <= 0:
                    continue
                row: dict[str, Any] = {"n": n, "kg": kg, "reps": reps}
                if 1 <= rpe <= 10:
                    row["rpe"] = rpe
                sets.append(row)
        sets = sorted(sets, key=lambda x: x["n"])
        if not sets:
            continue
        advice = item.get("advice")
        advice_s = ui.sanitize_coach_user_text(str(advice))[:280] if advice else None
        ex = (by_id or {}).get(ex_id)
        if ex is not None:
            sets, note = guard_plan_sets(
                ex, sets, (last or {}).get(ex_id) or [], (pins or {}).get(ex_id)
            )
            if note:
                logger.info(
                    "week_plan guard user=%s ex=%s: %s", user.short_code, ex.name, note
                )
                advice_s = note
        await _upsert_plan(
            session,
            user_id=user.id,
            exercise_id=ex_id,
            week_start=week_start,
            advice=advice_s,
            sets=sets,
            usage_log_id=None,
        )
        saved_ids.add(ex_id)
    if saved_ids:
        await session.commit()
    return saved_ids


async def _call_week_plan_chunk(
    *,
    user: User,
    week_start: date,
    ctx: dict[str, Any],
    chunk: list[TemplateExercise],
    machines: dict[str, str | None],
    chunk_i: int,
    n_chunks: int,
    micro: bool = False,
) -> tuple[Any, list[dict[str, Any]] | None, str | None]:
    """LLM call for one chunk. Returns (call, exercise_items|None, error_code|None)."""
    chunk_ids = {ex.id for ex in chunk}
    slim_ctx = _slim_week_plan_ctx(ctx, chunk_ids)
    short = (
        "МИНИ: один exercise_id, advice ≤1 предложение (≤100 символов), "
        "компактный JSON без markdown."
        if micro
        else (
            f"JSON строго по {len(chunk)} id из target_exercises "
            f"({sorted(chunk_ids)}). advice ≤1 короткое предложение. Без markdown."
        )
    )
    payload = {
        **slim_ctx,
        "kind": "week_plan",
        "week_start": week_start.isoformat(),
        "target_exercises": _target_exercises_payload(chunk, machines=machines),
        "chunk": f"{chunk_i}/{n_chunks}",
        "instruction": short,
    }
    rpm_block = await _wait_rpm_slot()
    if rpm_block:
        return None, None, f"soft_block:{rpm_block}"

    call = await request_coach_detailed(
        kind="week_plan",
        athlete=payload,
        focus={"week_start": week_start.isoformat()},
        history=[],
        user_id=user.id,
        user_label=user.display_name or user.short_code,
        max_tokens=WEEK_PLAN_MAX_TOKENS,
    )
    raw = call.text if call.status == "ok" else None
    need_retry = (not raw) or (not extract_json_object(raw or "")) or call.truncated
    if need_retry:
        set_week_plan_progress(phase="retry")
        rpm_block = await _wait_rpm_slot()
        if not rpm_block:
            call_retry = await request_coach_detailed(
                kind="week_plan",
                athlete={
                    **payload,
                    "retry": True,
                    "hint": (
                        "КРИТИЧНО короче: только JSON, advice 1 предложение ≤80 символов, "
                        f"ровно id {sorted(chunk_ids)}, никаких других."
                    ),
                },
                focus={"week_start": week_start.isoformat()},
                history=[],
                user_id=user.id,
                user_label=user.display_name or user.short_code,
                max_tokens=WEEK_PLAN_MAX_TOKENS,
            )
            if call_retry.status == "ok" and call_retry.text:
                raw = call_retry.text
                call = call_retry

    if not raw:
        if call and call.error and str(call.error).startswith("soft_block:"):
            return call, None, str(call.error)
        return call, None, "llm_empty"

    parsed = extract_json_object(raw)
    if not parsed:
        return call, None, "truncated" if call.truncated else "json_parse"
    items = parsed.get("exercises")
    if not isinstance(items, list):
        return call, None, "bad_schema"
    # Attach raw for caller preview
    call._week_plan_raw = raw  # type: ignore[attr-defined]
    return call, items, None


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

    last = await last_logged_sets(session, user.id, exs)
    from app.services.working_weight import pinned_weights

    pins = await pinned_weights(session, user.id, [ex.id for ex in exs])
    never_done = [
        ex for ex in exs if not ex.bodyweight and not last.get(ex.id) and ex.id not in pins
    ]
    if never_done:
        # No history → any kg would be invented; no plan, athlete picks the weight.
        stale = (
            await session.execute(
                select(UserExerciseWeekPlan).where(
                    UserExerciseWeekPlan.user_id == user.id,
                    UserExerciseWeekPlan.week_start == week_start,
                    UserExerciseWeekPlan.exercise_id.in_([ex.id for ex in never_done]),
                )
            )
        ).scalars().all()
        for row in stale:
            await session.delete(row)
        if stale:
            await session.commit()
        exs = [ex for ex in exs if ex not in never_done]
    if not exs:
        return {
            "user_id": user.id,
            "code": user.short_code,
            "ok": True,
            "saved": 0,
            "skipped_no_history": len(never_done),
        }

    ctx = await build_coach_context(session, user.id, kind="week_plan")
    allowed = {ex.id for ex in exs}
    by_id = {ex.id: ex for ex in exs}
    saved_ids: set[int] = set()
    raw_parts: list[str] = []
    errors: list[str] = []

    from app.services.archive import name_key, resolve_machine_for_name

    machines: dict[str, str | None] = {}
    for ex in exs:
        key = name_key(ex.name)
        if key in machines:
            continue
        machines[key] = (ex.machine_name or None) or await resolve_machine_for_name(
            session, ex.name
        )

    primary: list[list[TemplateExercise]] = [
        exs[i : i + EXERCISE_CHUNK] for i in range(0, len(exs), EXERCISE_CHUNK)
    ]
    # Estimate total steps: primary + possible micro recoveries
    n_chunks = len(primary) + len(exs)

    async def _run_batches(
        batches: list[list[TemplateExercise]],
        *,
        start_i: int,
        micro: bool,
        phase: str,
    ) -> None:
        nonlocal saved_ids
        for offset, chunk in enumerate(batches):
            # Skip already saved (recovery may re-list)
            chunk = [ex for ex in chunk if ex.id not in saved_ids]
            if not chunk:
                continue
            chunk_i = start_i + offset
            set_week_plan_progress(
                current_code=user.short_code,
                chunk=chunk_i,
                chunks_total=n_chunks,
                athlete_ex_total=len(exs),
                chunk_exercises=[ex.name for ex in chunk],
                phase=phase,
            )
            call, items, err = await _call_week_plan_chunk(
                user=user,
                week_start=week_start,
                ctx=ctx,
                chunk=chunk,
                machines=machines,
                chunk_i=chunk_i,
                n_chunks=n_chunks,
                micro=micro,
            )
            raw = getattr(call, "_week_plan_raw", None) if call else None
            if raw:
                raw_parts.append(raw)
            if err or not items:
                errors.append(f"chunk{chunk_i}:{err or 'llm_empty'}")
                continue
            set_week_plan_progress(phase="save")
            got = await _persist_chunk_items(
                session,
                user=user,
                week_start=week_start,
                items=items,
                allowed=allowed,
                chunk_ids={ex.id for ex in chunk},
                by_id=by_id,
                last=last,
                pins=pins,
            )
            saved_ids |= got
            missing = sorted({ex.id for ex in chunk} - got)
            if missing:
                # Only keep as warning if not recovered later
                errors.append(
                    f"chunk{chunk_i}:missing_ex:{','.join(str(x) for x in missing)}"
                )
                if call and call.truncated:
                    errors.append(f"chunk{chunk_i}:truncated")

    await _run_batches(primary, start_i=1, micro=False, phase="llm")

    # Recover missing exercises one-by-one (provider ~3k ceiling)
    missing_exs = [by_id[i] for i in sorted(allowed - saved_ids) if i in by_id]
    if missing_exs:
        set_week_plan_progress(phase="recover")
        # Clear provisional missing/truncated warnings — recovery may finish them
        errors = [
            e
            for e in errors
            if not (
                e.endswith(":truncated")
                or ":missing_ex:" in e
                or e.endswith(":llm_empty")
                or e.endswith(":json_parse")
                or e.endswith(":bad_schema")
                or e.endswith(":no_sets_saved")
            )
        ]
        micro_batches = [[ex] for ex in missing_exs]
        await _run_batches(
            micro_batches,
            start_i=len(primary) + 1,
            micro=True,
            phase="recover",
        )
        # Second micro pass for stubborn leftovers
        still = [by_id[i] for i in sorted(allowed - saved_ids) if i in by_id]
        if still:
            await _run_batches(
                [[ex] for ex in still],
                start_i=len(primary) + len(missing_exs) + 1,
                micro=True,
                phase="recover",
            )

    final_missing = sorted(allowed - saved_ids)
    # Drop transient noise; keep soft_block + unresolved missing only
    soft = [e for e in errors if ":soft_block:" in e]
    errors = list(soft)
    if final_missing:
        errors.append(
            f"chunk0:missing_ex:{','.join(str(x) for x in final_missing)}"
        )

    saved_total = len(saved_ids)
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
    skipped: list[str] = []
    target_n = 0
    # Prefer short_code for queue display; fall back to id
    code_by_id: dict[int, str] = {}
    async with SessionLocal() as session:
        for uid in user_ids:
            u = await session.get(User, uid)
            if u:
                code_by_id[uid] = u.short_code or str(uid)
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
        chunk_exercises=None,
        athlete_ex_total=None,
        done_codes=[],
        queue=[code_by_id.get(uid, str(uid)) for uid in user_ids],
        phase="athletes",
    )
    for idx, uid in enumerate(user_ids):
        remaining = [
            code_by_id.get(x, str(x)) for x in user_ids[idx + 1 :]
        ]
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
            if not exs:
                skipped.append(user.short_code or str(uid))
                set_week_plan_progress(
                    total_athletes=len(user_ids) - len(skipped),
                    queue=remaining,
                    problems=history_problems({"skipped": skipped, "results": results}),
                )
                continue
            target_n += len(exs)
            n_chunks = (len(exs) + EXERCISE_CHUNK - 1) // EXERCISE_CHUNK
            set_week_plan_progress(
                current_code=user.short_code,
                chunk=0,
                chunks_total=n_chunks or None,
                athlete_ex_total=len(exs),
                chunk_exercises=None,
                queue=remaining,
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
            done_codes = []
            for r in results:
                code = r.get("code") or r.get("user_id")
                if r.get("ok"):
                    done_codes.append(f"{code} +{r.get('saved') or 0}")
                else:
                    done_codes.append(f"{code} ✗")
            set_week_plan_progress(
                done_athletes=len(results),
                ok_athletes=ok_n,
                fail_athletes=fail_n,
                saved=saved_n,
                current_code=None,
                chunk=None,
                chunks_total=None,
                chunk_exercises=None,
                athlete_ex_total=None,
                done_codes=done_codes,
                queue=remaining,
                problems=history_problems({"skipped": skipped, "results": results}),
            )

    ok_n = sum(1 for r in results if r.get("ok"))
    saved_n = sum(int(r.get("saved") or 0) for r in results)
    return {
        "ok": ok_n > 0,
        "week_start": ws.isoformat(),
        "athletes": len(results),
        "ok_athletes": ok_n,
        "skipped": skipped,
        "exercises_saved": saved_n,
        "target_exercise_n": target_n,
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
    ]
    for code in report.get("skipped") or []:
        lines.append(f"· {code}: пропущен — {athlete_error_label('no_exercises')}")
    for r in report.get("results") or []:
        code = r.get("code") or r.get("user_id")
        if r.get("ok"):
            warn = r.get("warnings")
            extra = (
                f" (часть не вышла: {'; '.join(athlete_error_label(w) for w in warn)})"
                if warn
                else ""
            )
            lines.append(f"· {code}: +{r.get('saved')} упр.{extra}")
        else:
            lines.append(f"· {code}: ошибка — {athlete_error_label(r.get('error'))}")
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
            status = "OK" if a.get("ok") else f"ошибка — {athlete_error_label(a.get('error'))}"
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
        advice = ui.sanitize_coach_user_text((plan.advice or "").strip())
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
                        "problems": history_problems(report) or None,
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
                        "problems": history_problems(report) or None,
                        "week_start": report.get("week_start"),
                        "error": report.get("error"),
                    },
                )
        finally:
            _job_running = None

    if not report:
        return "Job оборвался без результата.", {}

    summary = format_batch_summary(report)

    async with SessionLocal() as session:
        await save_last_force_preview(session, report)

    # Only a short summary into chat — no raw dump / full plan flood.
    # Detail stays in DB; «📜 Превью» on demand; request logs in «Запросы ИИ».
    header = "🤫 Результат скрытого job: Прогноз недели"
    n = await send_admin_result_messages(
        bot,
        admin_telegram_id,
        f"{header}\n\n{summary}",
    )
    panel = (
        f"{summary}\n\n"
        f"Краткий итог отправлен в личку ({n} сообщ.).\n"
        "Планы в БД; при необходимости — «📜 Превью» или «Запросы ИИ»."
    )
    if len(panel) > 3500:
        panel = panel[:3490] + "…"
    return panel, report
