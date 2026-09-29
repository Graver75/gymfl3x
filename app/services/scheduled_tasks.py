"""Admin «Задачи»: today's scheduled jobs, cancel/restore, status board."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import AppSetting, RecapSent
from app.db.session import SessionLocal
from app import ui_copy as ui

logger = logging.getLogger("gymflex.scheduled_tasks")

SETTING_OVERRIDES = "task_day_overrides"

TaskKind = Literal[
    "reminder",
    "missing_nudge",
    "recap",
    "week_digest",
    "week_plan",
    "program_review",
    "backup",
]
TaskStatus = Literal["pending", "sent", "cancelled", "missed", "not_today", "off"]

STATUS_LABELS: dict[TaskStatus, str] = {
    "pending": "⏳ ожидает",
    "sent": "✅ отправлено",
    "cancelled": "🚫 отменено",
    "missed": "⚠️ пропущено",
    "not_today": "⏭ не сегодня",
    "off": "⏸ выкл",
}

STATUS_HINTS: dict[TaskStatus, str] = {
    "pending": "час ещё не наступил — cron дождётся слота",
    "sent": "за сегодня уже есть отметка об отправке",
    "cancelled": "вручную отменено на сегодня (кнопка в карточке)",
    "missed": "час уже прошёл, а отметки об отправке нет "
    "(бот был выкл / ошибка / некому слать)",
    "not_today": "задача не на сегодня (день дайджеста / цикл бэкапа)",
    "off": "выключено в настройках часов (opt-in)",
}

JOB_META: dict[TaskKind, dict[str, str]] = {
    "reminder": {
        "title": "Утро в группу",
        "desc": "Напоминание программы в чат. По умолчанию выкл — включи в «Часы».",
    },
    "missing_nudge": {
        "title": "Nudge «кто не залогировал»",
        "desc": "DM + мягкий пинг в группу тем, кто ещё не в сводке.",
    },
    "recap": {
        "title": "Вечерняя сводка",
        "desc": "Факты по логам + опционально ИИ session_group в групповые чаты.",
    },
    "week_digest": {
        "title": "Неделя (чат + личные)",
        "desc": "Личные week-DM и week_group в чаты (день дайджеста).",
    },
    "week_plan": {
        "title": "Прогноз недели (скрытый)",
        "desc": "Скрытый ИИ-прогноз весов/повторов на неделю (тот же слот дайджеста).",
    },
    "program_review": {
        "title": "Разбор программы (скрытый)",
        "desc": "Скрытый разбор шаблонов/программы (тот же слот дайджеста).",
    },
    "backup": {
        "title": "Бэкап данных",
        "desc": "ZIP: workout_log + копия SQLite. Авто — каждые 3 дня.",
    },
}

ALL_KINDS: tuple[TaskKind, ...] = (
    "reminder",
    "missing_nudge",
    "recap",
    "week_digest",
    "week_plan",
    "program_review",
    "backup",
)


@dataclass
class TodayJob:
    kind: TaskKind
    title: str
    hour: int
    status: TaskStatus
    description: str
    weekday_only: int | None = None  # 0=Mon..6=Sun if job is weekday-gated

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)

    @property
    def status_hint(self) -> str:
        return STATUS_HINTS.get(self.status, "")

    @property
    def button_line(self) -> str:
        """Plain text for Telegram buttons (no HTML)."""
        return f"{self.status_label} · {self.hour:02d}:00 · {self.title}"

    @property
    def line(self) -> str:
        """HTML line for the tasks board message."""
        return (
            f"{self.status_label} · <code>{self.hour:02d}:00</code> · "
            f"{ui.esc(self.title)}"
        )


def _today_msk() -> tuple[date, datetime]:
    settings = get_settings()
    tz = ZoneInfo(settings.timezone)
    now = datetime.now(tz)
    return now.date(), now


async def _load_overrides(session: AsyncSession) -> dict[str, Any]:
    row = await session.get(AppSetting, SETTING_OVERRIDES)
    if not row or not (row.value or "").strip():
        return {}
    try:
        data = json.loads(row.value)
    except json.JSONDecodeError:
        logger.warning("task_day_overrides: invalid JSON")
        return {}
    return data if isinstance(data, dict) else {}


async def _save_overrides(session: AsyncSession, data: dict[str, Any]) -> None:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    row = await session.get(AppSetting, SETTING_OVERRIDES)
    if row is None:
        session.add(AppSetting(key=SETTING_OVERRIDES, value=raw))
    else:
        row.value = raw
    await session.commit()


def _prune_old_days(data: dict[str, Any], keep_today: str) -> dict[str, Any]:
    """Keep today + a few recent days to avoid unbounded growth."""
    out: dict[str, Any] = {}
    for key, val in data.items():
        if not isinstance(key, str):
            continue
        if key >= keep_today or key == keep_today:
            out[key] = val
            continue
        # keep last ~7 calendar days by string compare on ISO dates
        try:
            d = date.fromisoformat(key)
        except ValueError:
            continue
        try:
            today = date.fromisoformat(keep_today)
        except ValueError:
            out[key] = val
            continue
        if (today - d).days <= 7:
            out[key] = val
    return out


async def is_cancelled_today(
    kind: TaskKind | str,
    *,
    session: AsyncSession | None = None,
    day: date | None = None,
) -> bool:
    if day is None:
        day, _ = _today_msk()

    async def _check(s: AsyncSession) -> bool:
        data = await _load_overrides(s)
        day_map = data.get(day.isoformat()) or {}
        if not isinstance(day_map, dict):
            return False
        return day_map.get(kind) == "cancel"

    if session is not None:
        return await _check(session)
    async with SessionLocal() as s:
        return await _check(s)


async def cancel_today(session: AsyncSession, kind: TaskKind | str) -> None:
    if kind not in ALL_KINDS:
        raise ValueError(f"unknown kind={kind}")
    day, _ = _today_msk()
    key = day.isoformat()
    data = await _load_overrides(session)
    data = _prune_old_days(data, key)
    day_map = dict(data.get(key) or {})
    day_map[kind] = "cancel"
    data[key] = day_map
    await _save_overrides(session, data)


async def restore_today(session: AsyncSession, kind: TaskKind | str) -> None:
    if kind not in ALL_KINDS:
        raise ValueError(f"unknown kind={kind}")
    day, _ = _today_msk()
    key = day.isoformat()
    data = await _load_overrides(session)
    day_map = dict(data.get(key) or {})
    if kind in day_map:
        del day_map[kind]
    if day_map:
        data[key] = day_map
    elif key in data:
        del data[key]
    data = _prune_old_days(data, key)
    await _save_overrides(session, data)


async def _any_recap_sent(
    session: AsyncSession,
    day: date,
    kinds: tuple[str, ...],
    *,
    chat_id: int | None = None,
) -> bool:
    q = select(RecapSent.id).where(
        RecapSent.recap_date == day,
        RecapSent.kind.in_(kinds),
    )
    if chat_id is not None:
        q = q.where(RecapSent.chat_id == chat_id)
    q = q.limit(1)
    row = (await session.execute(q)).scalar_one_or_none()
    return row is not None


async def _job_hour(kind: TaskKind, session: AsyncSession) -> int:
    settings = get_settings()
    if kind == "reminder":
        return int(settings.reminder_hour)
    if kind == "missing_nudge":
        return int(settings.missing_nudge_hour)
    if kind == "recap":
        return int(settings.recap_hour)
    if kind in {"week_digest", "week_plan", "program_review"}:
        return int(settings.week_digest_hour)
    if kind == "backup":
        from app.services.backup import get_backup_settings

        cfg = await get_backup_settings(session)
        return int(cfg.hour)
    return 0


async def _is_sent(session: AsyncSession, kind: TaskKind, day: date) -> bool:
    if kind == "reminder":
        return await _any_recap_sent(session, day, ("reminder",))
    if kind == "missing_nudge":
        return await _any_recap_sent(session, day, ("missing_nudge",))
    if kind == "recap":
        return await _any_recap_sent(session, day, ("recap",))
    if kind == "week_digest":
        return await _any_recap_sent(session, day, ("ai_week", "ai_week_group"))
    if kind == "week_plan":
        return await _any_recap_sent(session, day, ("ai_week_plan",), chat_id=0)
    if kind == "program_review":
        return await _any_recap_sent(session, day, ("ai_program_review",), chat_id=0)
    if kind == "backup":
        from app.services.backup import get_backup_settings

        cfg = await get_backup_settings(session)
        return (cfg.last_cron_date or "") == day.isoformat()
    return False


async def _feature_enabled(session: AsyncSession, kind: TaskKind) -> bool:
    if kind not in {"reminder", "missing_nudge"}:
        return True
    from app.db.models import GroupChat

    group = (await session.execute(select(GroupChat).limit(1))).scalar_one_or_none()
    if group is None:
        return False if kind == "reminder" else True
    if kind == "reminder":
        return bool(getattr(group, "morning_reminder_enabled", False))
    return bool(getattr(group, "missing_nudge_enabled", True))


def _resolve_status(
    *,
    cancelled: bool,
    sent: bool,
    hour: int,
    now_hour: int,
    weekday_gated: bool,
    is_digest_day: bool,
    enabled: bool = True,
) -> TaskStatus:
    if not enabled:
        return "off"
    if weekday_gated and not is_digest_day:
        return "not_today"
    if cancelled:
        return "cancelled"
    if sent:
        return "sent"
    if now_hour > hour:
        return "missed"
    return "pending"


async def list_today_jobs(session: AsyncSession) -> list[TodayJob]:
    settings = get_settings()
    day, now = _today_msk()
    digest_wd = int(settings.week_digest_weekday)
    is_digest_day = day.weekday() == digest_wd

    jobs: list[TodayJob] = []
    for kind in ALL_KINDS:
        meta = JOB_META[kind]
        hour = await _job_hour(kind, session)
        if kind in {"reminder", "missing_nudge", "recap"}:
            from app.db.models import GroupChat

            g = (await session.execute(select(GroupChat).limit(1))).scalar_one_or_none()
            if g is not None:
                if kind == "reminder" and g.reminder_hour is not None:
                    hour = int(g.reminder_hour)
                elif (
                    kind == "missing_nudge"
                    and getattr(g, "missing_nudge_hour", None) is not None
                ):
                    hour = int(g.missing_nudge_hour)
                elif kind == "recap" and g.recap_hour is not None:
                    hour = int(g.recap_hour)
        cancelled = await is_cancelled_today(kind, session=session, day=day)
        sent = await _is_sent(session, kind, day)
        enabled = await _feature_enabled(session, kind)
        weekday_gated = kind in {"week_digest", "week_plan", "program_review"}
        is_day = is_digest_day
        if kind == "backup" and enabled and not cancelled and not sent:
            from app.services.backup import backups_due, get_backup_settings

            bak = await get_backup_settings(session)
            if not backups_due(
                bak.last_cron_date,
                today=day,
                interval_days=bak.interval_days,
            ):
                # Not a backup day in the 3-day cycle
                weekday_gated = True
                is_day = False
        status = _resolve_status(
            cancelled=cancelled,
            sent=sent,
            hour=hour,
            now_hour=now.hour,
            weekday_gated=weekday_gated,
            is_digest_day=is_day,
            enabled=enabled,
        )
        jobs.append(
            TodayJob(
                kind=kind,
                title=meta["title"],
                hour=hour,
                status=status,
                description=meta["desc"],
                weekday_only=digest_wd if weekday_gated else None,
            )
        )
    jobs.sort(key=lambda j: (j.hour, j.kind))
    return jobs


async def get_today_job(session: AsyncSession, kind: TaskKind | str) -> TodayJob | None:
    if kind not in ALL_KINDS:
        return None
    for job in await list_today_jobs(session):
        if job.kind == kind:
            return job
    return None


def format_jobs_board(jobs: list[TodayJob], *, day: date | None = None) -> str:
    if day is None:
        day, now = _today_msk()
    else:
        _, now = _today_msk()
    settings = get_settings()
    lines = [
        ui.b(ui.BTN_ADM_TASKS),
        f"сегодня · <b>{ui.format_user_date(day)}</b> · "
        f"{ui.esc(settings.timezone)} · сейчас <code>{now.strftime('%H:%M')}</code>",
        "",
    ]
    for job in jobs:
        lines.append(job.line)
    lines.append("")
    lines.append("<b>Статусы</b>")
    # Only show hints for statuses that appear on the board (compact)
    seen: set[TaskStatus] = set()
    for job in jobs:
        if job.status in seen:
            continue
        seen.add(job.status)
        hint = job.status_hint
        if hint:
            lines.append(f"{job.status_label} — {ui.esc(hint)}")
    lines.append("")
    lines.append("<i>Тап по задаче — отмена / возврат / форс.</i>")
    return "\n".join(lines)


def format_job_detail(job: TodayJob) -> str:
    day, now = _today_msk()
    settings = get_settings()
    lines = [
        f"{ui.b(ui.BTN_ADM_TASKS)} · {ui.esc(job.title)}",
        "",
        f"дата · {ui.format_user_date(day)}",
        f"час · <b>{job.hour:02d}:00</b> ({ui.esc(settings.timezone)})",
        f"сейчас · <code>{now.strftime('%H:%M')}</code>",
        f"статус · {job.status_label}",
    ]
    if job.status_hint:
        lines.append(f"<i>{ui.esc(job.status_hint)}</i>")
    if job.status == "missed":
        lines.append(
            f"<i>Слот был в {job.hour:02d}:00, сейчас уже "
            f"{now.strftime('%H:%M')} — автоматом не догоняем; "
            f"можно форснуть кнопкой ниже.</i>"
        )
    lines.append("")
    lines.append(ui.esc(job.description))
    if job.weekday_only is not None:
        from app.services.reminders import WEEKDAY_NAMES

        lines.append("")
        lines.append(f"день недели · {WEEKDAY_NAMES[job.weekday_only]}")
    return "\n".join(lines)
