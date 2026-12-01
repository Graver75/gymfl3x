"""Automatic / manual backups of athlete workout data + full SQLite copy.

Auto schedule: every 3 days at configured hour (see backup_interval_days).

ZIP layout (schema_version 1):
  manifest.json
  datasets/workout_log.json
  datasets/sqlite_full.db
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from app.services.clock import today_in_bot_tz
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.models import (
    AppSetting,
    BodyWeightLog,
    ExerciseNoteLog,
    SessionSet,
    User,
    UserExerciseState,
    WorkoutSession,
)
from app.db.session import SessionLocal
from app.fsm_storage import sqlite_path_from_database_url

logger = logging.getLogger("gymflex.backup")

SCHEMA_VERSION = 1

SETTING_ENABLED = "backup_enabled"
SETTING_HOUR = "backup_hour"
SETTING_KEEP_DAYS = "backup_keep_days"
SETTING_LAST_CRON_DATE = "backup_last_cron_date"
SETTING_INTERVAL_DAYS = "backup_interval_days"

DEFAULT_ENABLED = True
DEFAULT_HOUR = 22
DEFAULT_KEEP_DAYS = 14
DEFAULT_INTERVAL_DAYS = 3


@dataclass
class DatasetInfo:
    name: str
    rows: int = 0
    bytes: int = 0
    sha256: str = ""
    ok: bool = True
    error: str | None = None


@dataclass
class BackupResult:
    ok: bool
    path: Path | None = None
    size: int = 0
    trigger: str = "manual"
    created_at: str = ""
    datasets: list[DatasetInfo] = field(default_factory=list)
    error: str | None = None
    pruned: int = 0


@dataclass
class BackupInfo:
    path: Path
    name: str
    size: int
    mtime: float
    created_at: str | None = None
    trigger: str | None = None
    sets_rows: int | None = None
    schema_version: int | None = None
    ok: bool = True


@dataclass
class BackupSettings:
    enabled: bool = DEFAULT_ENABLED
    hour: int = DEFAULT_HOUR
    keep_days: int = DEFAULT_KEEP_DAYS
    interval_days: int = DEFAULT_INTERVAL_DAYS
    last_cron_date: str | None = None


def backups_due(
    last_cron_date: str | None,
    *,
    today: date | None = None,
    interval_days: int = DEFAULT_INTERVAL_DAYS,
) -> bool:
    """True if an automatic backup should run today (every interval_days)."""
    day = today or today_in_bot_tz()
    if not last_cron_date:
        return True
    try:
        last = date.fromisoformat(str(last_cron_date).strip())
    except ValueError:
        return True
    return (day - last).days >= max(1, int(interval_days))


def backups_dir(settings: Settings | None = None) -> Path:
    s = settings or get_settings()
    db_path = sqlite_path_from_database_url(s.database_url)
    base = db_path.parent
    if base.name == "data":
        out = base / "backups"
    elif (base / "data").is_dir():
        out = base / "data" / "backups"
    else:
        out = base / "backups"
    out.mkdir(parents=True, exist_ok=True)
    return out


# Official Bot API limit for sending documents (50 MB).
TELEGRAM_BOT_UPLOAD_LIMIT = 50 * 1024 * 1024


def resolve_backup_zip(stem: str, settings: Settings | None = None) -> Path | None:
    """Map a short stem from callback data to a zip inside backups_dir.

    The file may not exist yet. Returns None if the stem is empty, contains
    illegal characters, or would resolve outside the backups directory.
    """
    raw = stem or ""
    safe = "".join(c for c in raw if c.isalnum() or c in {"_", "-"})
    if not safe or safe != raw:
        return None
    out_dir = backups_dir(settings).resolve()
    target = (out_dir / f"gymflex_{safe}.zip").resolve()
    try:
        target.relative_to(out_dir)
    except ValueError:
        return None
    if target.parent != out_dir:
        return None
    if not target.name.startswith("gymflex_") or target.suffix != ".zip":
        return None
    return target


def format_backup_download_caption(path: Path, man: dict[str, Any] | None = None) -> str:
    from app import ui_copy as ui

    size = path.stat().st_size
    created = (man or {}).get("created_at")
    when = ui.format_user_datetime(created) if created else "—"
    return (
        f"{ui.BTN_ADM_BACKUP_DOWNLOAD} {ui.esc(path.name)}\n"
        f"{ui.esc(format_size(size))} · {ui.esc(when)}"
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _json_default(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, date):
        return obj.isoformat()
    if hasattr(obj, "value"):
        return obj.value
    raise TypeError(f"Not serializable: {type(obj)!r}")


async def get_backup_settings(session: AsyncSession) -> BackupSettings:
    enabled_row = await session.get(AppSetting, SETTING_ENABLED)
    hour_row = await session.get(AppSetting, SETTING_HOUR)
    keep_row = await session.get(AppSetting, SETTING_KEEP_DAYS)
    last_row = await session.get(AppSetting, SETTING_LAST_CRON_DATE)
    interval_row = await session.get(AppSetting, SETTING_INTERVAL_DAYS)

    enabled = DEFAULT_ENABLED
    if enabled_row and enabled_row.value is not None and str(enabled_row.value).strip() != "":
        enabled = str(enabled_row.value).strip().lower() not in {
            "0",
            "false",
            "off",
            "no",
        }

    hour = DEFAULT_HOUR
    if hour_row and str(hour_row.value or "").strip().isdigit():
        hour = max(0, min(23, int(hour_row.value)))

    keep = DEFAULT_KEEP_DAYS
    if keep_row and str(keep_row.value or "").strip().isdigit():
        keep = max(1, min(365, int(keep_row.value)))

    interval = DEFAULT_INTERVAL_DAYS
    if interval_row and str(interval_row.value or "").strip().isdigit():
        interval = max(1, min(30, int(interval_row.value)))

    last = (last_row.value.strip() if last_row and last_row.value else None) or None
    return BackupSettings(
        enabled=enabled,
        hour=hour,
        keep_days=keep,
        interval_days=interval,
        last_cron_date=last,
    )


async def _set_setting(session: AsyncSession, key: str, value: str) -> None:
    row = await session.get(AppSetting, key)
    if row is None:
        session.add(AppSetting(key=key, value=value))
    else:
        row.value = value


async def set_backup_enabled(session: AsyncSession, enabled: bool) -> BackupSettings:
    await _set_setting(session, SETTING_ENABLED, "1" if enabled else "0")
    await session.commit()
    return await get_backup_settings(session)


async def set_backup_hour(session: AsyncSession, hour: int) -> BackupSettings:
    hour = max(0, min(23, int(hour)))
    await _set_setting(session, SETTING_HOUR, str(hour))
    await session.commit()
    return await get_backup_settings(session)


async def set_backup_keep_days(session: AsyncSession, days: int) -> BackupSettings:
    days = max(1, min(365, int(days)))
    await _set_setting(session, SETTING_KEEP_DAYS, str(days))
    await session.commit()
    return await get_backup_settings(session)


async def export_workout_log(
    session: AsyncSession,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Core athlete log: users + sessions + sets + notes + states + BW."""
    users = (await session.execute(select(User).order_by(User.id))).scalars().all()
    sessions = (
        await session.execute(select(WorkoutSession).order_by(WorkoutSession.id))
    ).scalars().all()
    sets = (
        await session.execute(select(SessionSet).order_by(SessionSet.id))
    ).scalars().all()
    notes = (
        await session.execute(select(ExerciseNoteLog).order_by(ExerciseNoteLog.id))
    ).scalars().all()
    states = (
        await session.execute(select(UserExerciseState).order_by(UserExerciseState.id))
    ).scalars().all()
    bw = (
        await session.execute(select(BodyWeightLog).order_by(BodyWeightLog.id))
    ).scalars().all()

    payload = {
        "users": [
            {
                "id": u.id,
                "telegram_id": u.telegram_id,
                "display_name": u.display_name,
                "short_code": u.short_code,
                "body_weight": u.body_weight,
                "sex": u.sex,
                "phase": u.phase.value if u.phase else None,
            }
            for u in users
        ],
        "sessions": [
            {
                "id": s.id,
                "user_id": s.user_id,
                "template_id": s.template_id,
                "session_date": s.session_date,
                "status": s.status.value if s.status else None,
                "started_at": s.started_at,
                "finished_at": s.finished_at,
                "notes": s.notes,
                "energy_1_5": s.energy_1_5,
                "sleep_1_5": s.sleep_1_5,
                "pain_1_5": s.pain_1_5,
            }
            for s in sessions
        ],
        "session_sets": [
            {
                "id": r.id,
                "session_id": r.session_id,
                "exercise_id": r.exercise_id,
                "exercise_name": r.exercise_name,
                "reps": r.reps,
                "weight": r.weight,
                "sets_count": r.sets_count,
                "difficulty": r.difficulty.value if r.difficulty else None,
                "volume": r.volume,
                "set_number": r.set_number,
                "drop_index": r.drop_index,
                "rpe_1_10": r.rpe_1_10,
                "planned_kg": r.planned_kg,
                "planned_reps": r.planned_reps,
                "planned_rpe": r.planned_rpe,
                "plan_source": r.plan_source,
                "created_at": r.created_at,
            }
            for r in sets
        ],
        "exercise_note_logs": [
            {
                "id": n.id,
                "user_id": n.user_id,
                "exercise_id": n.exercise_id,
                "exercise_name": n.exercise_name,
                "session_id": n.session_id,
                "text": n.text,
                "cleared": n.cleared,
                "created_at": n.created_at,
            }
            for n in notes
        ],
        "user_exercise_state": [
            {
                "id": st.id,
                "user_id": st.user_id,
                "exercise_id": st.exercise_id,
                "working_weight": st.working_weight,
                "suggested_weight": st.suggested_weight,
                "last_reps": st.last_reps,
                "last_sets": st.last_sets,
                "last_difficulty": (
                    st.last_difficulty.value if st.last_difficulty else None
                ),
                "hard_streak": st.hard_streak,
                "note": st.note,
                "updated_at": st.updated_at,
            }
            for st in states
        ],
        "body_weight_logs": [
            {
                "id": b.id,
                "user_id": b.user_id,
                "weight": b.weight,
                "recorded_at": b.recorded_at,
            }
            for b in bw
        ],
    }
    counts = {
        "users": len(users),
        "sessions": len(sessions),
        "session_sets": len(sets),
        "exercise_note_logs": len(notes),
        "user_exercise_state": len(states),
        "body_weight_logs": len(bw),
    }
    return payload, counts


def _copy_sqlite_safe(src: Path, dest: Path) -> None:
    """Online-safe SQLite copy via backup API."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    with sqlite3.connect(str(src)) as src_conn:
        with sqlite3.connect(str(dest)) as dest_conn:
            src_conn.backup(dest_conn)


async def run_backup(
    *,
    trigger: str = "manual",
    settings: Settings | None = None,
) -> BackupResult:
    s = settings or get_settings()
    tz = ZoneInfo(s.timezone)
    now = datetime.now(tz)
    stamp = now.strftime("%Y%m%d_%H%M%S")
    out_dir = backups_dir(s)
    zip_path = out_dir / f"gymflex_{stamp}.zip"
    created_at = now.isoformat()
    datasets: list[DatasetInfo] = []

    try:
        async with SessionLocal() as session:
            workout, counts = await export_workout_log(session)

        with tempfile.TemporaryDirectory(prefix="gymflex_bak_") as tmp:
            tmp_path = Path(tmp)
            ds_dir = tmp_path / "datasets"
            ds_dir.mkdir()

            wl_path = ds_dir / "workout_log.json"
            wl_bytes = json.dumps(
                {"counts": counts, "data": workout},
                ensure_ascii=False,
                default=_json_default,
                indent=2,
            ).encode("utf-8")
            wl_path.write_bytes(wl_bytes)
            datasets.append(
                DatasetInfo(
                    name="workout_log",
                    rows=int(counts.get("session_sets") or 0),
                    bytes=len(wl_bytes),
                    sha256=_sha256_bytes(wl_bytes),
                    ok=True,
                )
            )

            db_src = sqlite_path_from_database_url(s.database_url)
            sqlite_dest = ds_dir / "sqlite_full.db"
            sqlite_ok = True
            sqlite_err: str | None = None
            sqlite_rows = 0
            try:
                if not db_src.exists():
                    raise FileNotFoundError(f"DB not found: {db_src}")
                _copy_sqlite_safe(db_src, sqlite_dest)
                sqlite_rows = 1
            except Exception as e:
                sqlite_ok = False
                sqlite_err = str(e)[:300]
                logger.exception("sqlite_full backup failed")
            datasets.append(
                DatasetInfo(
                    name="sqlite_full",
                    rows=sqlite_rows,
                    bytes=sqlite_dest.stat().st_size if sqlite_dest.exists() else 0,
                    sha256=_sha256_file(sqlite_dest) if sqlite_dest.exists() else "",
                    ok=sqlite_ok,
                    error=sqlite_err,
                )
            )

            manifest = {
                "schema_version": SCHEMA_VERSION,
                "created_at": created_at,
                "timezone": s.timezone,
                "trigger": trigger,
                "datasets": [
                    {
                        "name": d.name,
                        "rows": d.rows,
                        "bytes": d.bytes,
                        "sha256": d.sha256,
                        "ok": d.ok,
                        "error": d.error,
                    }
                    for d in datasets
                ],
                "workout_log_counts": counts,
            }
            (tmp_path / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(tmp_path / "manifest.json", "manifest.json")
                for p in ds_dir.iterdir():
                    zf.write(p, f"datasets/{p.name}")

        size = zip_path.stat().st_size
        cfg = await _load_settings_standalone()
        pruned = prune_backups(cfg.keep_days, settings=s)

        ok = any(d.name == "workout_log" and d.ok for d in datasets)
        logger.info(
            "Backup %s trigger=%s size=%s sets=%s pruned=%s",
            zip_path.name,
            trigger,
            size,
            counts.get("session_sets"),
            pruned,
        )
        return BackupResult(
            ok=ok,
            path=zip_path,
            size=size,
            trigger=trigger,
            created_at=created_at,
            datasets=datasets,
            pruned=pruned,
        )
    except Exception as e:
        logger.exception("Backup failed")
        if zip_path.exists():
            try:
                zip_path.unlink()
            except OSError:
                pass
        return BackupResult(
            ok=False, trigger=trigger, created_at=created_at, error=str(e)[:400]
        )


async def _load_settings_standalone() -> BackupSettings:
    async with SessionLocal() as session:
        return await get_backup_settings(session)


def read_manifest(path: Path) -> dict[str, Any] | None:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            raw = zf.read("manifest.json")
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def list_backups(settings: Settings | None = None) -> list[BackupInfo]:
    out_dir = backups_dir(settings)
    items: list[BackupInfo] = []
    for path in sorted(
        out_dir.glob("gymflex_*.zip"), key=lambda p: p.stat().st_mtime, reverse=True
    ):
        st = path.stat()
        man = read_manifest(path)
        sets_rows = None
        created_at = None
        trigger = None
        schema_version = None
        ok = True
        if man:
            created_at = man.get("created_at")
            trigger = man.get("trigger")
            schema_version = man.get("schema_version")
            counts = man.get("workout_log_counts") or {}
            sets_rows = counts.get("session_sets")
            if sets_rows is None:
                for d in man.get("datasets") or []:
                    if d.get("name") == "workout_log":
                        sets_rows = d.get("rows")
            ds = man.get("datasets") or []
            if ds:
                ok = all(bool(d.get("ok", True)) for d in ds)
        items.append(
            BackupInfo(
                path=path,
                name=path.name,
                size=st.st_size,
                mtime=st.st_mtime,
                created_at=created_at,
                trigger=trigger,
                sets_rows=sets_rows,
                schema_version=schema_version,
                ok=ok,
            )
        )
    return items


def delete_backup(path: Path, settings: Settings | None = None) -> bool:
    out_dir = backups_dir(settings).resolve()
    target = path.resolve()
    if target.parent != out_dir:
        return False
    if not target.name.startswith("gymflex_") or target.suffix != ".zip":
        return False
    if not target.exists():
        return False
    target.unlink()
    return True


def prune_backups(keep_days: int, settings: Settings | None = None) -> int:
    """Delete ZIPs older than keep_days (by mtime). Always keep at least the newest one."""
    items = list_backups(settings)
    if len(items) <= 1:
        return 0
    s = settings or get_settings()
    tz = ZoneInfo(s.timezone)
    now = datetime.now(tz)
    cutoff = now.timestamp() - max(1, keep_days) * 86400
    deleted = 0
    for info in items[1:]:
        if info.mtime < cutoff:
            try:
                info.path.unlink()
                deleted += 1
            except OSError:
                logger.exception("Failed to prune %s", info.path)
    return deleted


async def send_scheduled_backup(bot=None, settings: Settings | None = None) -> None:
    """Cron entry: run every interval_days (default 3) at configured hour if enabled."""
    del bot  # signature matches other scheduler jobs
    from app.services.scheduled_tasks import is_cancelled_today

    if await is_cancelled_today("backup"):
        logger.info("scheduled backup skipped — cancelled today")
        return

    s = settings or get_settings()
    tz = ZoneInfo(s.timezone)
    now = datetime.now(tz)
    today = now.date()
    today_s = today.isoformat()

    async with SessionLocal() as session:
        cfg = await get_backup_settings(session)
        if not cfg.enabled:
            return
        if now.hour != cfg.hour:
            return
        if cfg.last_cron_date == today_s:
            return
        if not backups_due(
            cfg.last_cron_date,
            today=today,
            interval_days=cfg.interval_days,
        ):
            logger.info(
                "scheduled backup skipped — next in %s day(s) (every %s)",
                max(
                    1,
                    cfg.interval_days
                    - (
                        (
                            today
                            - date.fromisoformat(cfg.last_cron_date)
                        ).days
                        if cfg.last_cron_date
                        else 0
                    ),
                ),
                cfg.interval_days,
            )
            return

    result = await run_backup(trigger="cron", settings=s)
    if result.ok:
        async with SessionLocal() as session:
            await _set_setting(session, SETTING_LAST_CRON_DATE, today_s)
            await session.commit()
    else:
        logger.error("Scheduled backup failed: %s", result.error)


def format_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


_TRIGGER_RU = {
    "cron": "авто",
    "manual": "ручной",
    "force": "форс",
}


def _trigger_label(trigger: object) -> str:
    raw = str(trigger or "").strip()
    if not raw:
        return "—"
    return _TRIGGER_RU.get(raw, raw)


def format_backups_home_html(
    *,
    enabled: bool,
    hour: int,
    keep_days: int,
    timezone: str,
    last_cron_date: str | None,
    items: list[BackupInfo],
    interval_days: int = DEFAULT_INTERVAL_DAYS,
) -> str:
    """Main admin backups screen."""
    from app import ui_copy as ui

    lines = [ui.b(ui.BTN_ADM_BACKUPS), ""]
    if enabled:
        lines.append(
            f"🟢 <b>Включено</b> · каждые <b>{interval_days}</b> дн в {hour:02d}:00"
        )
    else:
        lines.append(f"⚪ <b>Выключено</b> · автозапуск молчит")
    lines.append(f"часовой пояс · {ui.esc(timezone)}")
    lines.append(f"хранить · <b>{keep_days}</b> дн")
    cron = ui.format_user_date(last_cron_date) if last_cron_date else "—"
    lines.append(f"последний авто · {ui.esc(cron)}")
    if last_cron_date and enabled:
        due = backups_due(
            last_cron_date, interval_days=interval_days
        )
        if due:
            lines.append("<i>сегодня слот авто-бэкапа открыт</i>")
        else:
            try:
                last = date.fromisoformat(str(last_cron_date).strip())
                left = max(1, interval_days - (today_in_bot_tz() - last).days)
                lines.append(f"<i>следующий авто через ~{left} дн</i>")
            except ValueError:
                pass
    lines.append("")
    lines.append("<b>Последний архив</b>")
    if items:
        last = items[0]
        mark = "✅" if last.ok else "⚠️"
        when = ui.format_user_datetime(last.created_at) if last.created_at else "—"
        sets = (
            f" · {last.sets_rows} сетов"
            if last.sets_rows is not None
            else ""
        )
        lines.append(
            f"{mark} <code>{ui.esc(when)}</code> · {_trigger_label(last.trigger)}"
        )
        lines.append(
            f"   {ui.esc(format_size(last.size))}{sets} · "
            f"всего архивов <b>{len(items)}</b>"
        )
    else:
        lines.append("<i>Пока нет архивов — сделай бэкап вручную.</i>")
    lines.append("")
    lines.append("<b>Что внутри</b>")
    lines.append("• workout_log — сессии и подходы")
    lines.append("• полная копия SQLite")
    return "\n".join(lines)


def format_backup_hist_entry(info: BackupInfo) -> str:
    from app import ui_copy as ui

    mark = "✅" if info.ok else "⚠️"
    when = ui.format_user_datetime(info.created_at) if info.created_at else "—"
    sets = f" · {info.sets_rows} сетов" if info.sets_rows is not None else ""
    return (
        f"{mark} <code>{ui.esc(when)}</code> · {_trigger_label(info.trigger)}\n"
        f"   {ui.esc(format_size(info.size))}{sets}"
    )


def format_backup_detail_html(path: Path, man: dict[str, Any]) -> str:
    from app import ui_copy as ui

    size = path.stat().st_size
    lines = [
        ui.b(ui.BTN_ADM_BACKUPS),
        "",
        f"<code>{ui.esc(path.name)}</code>",
        f"размер · <b>{ui.esc(format_size(size))}</b>",
        f"создан · {ui.esc(ui.format_user_datetime(man.get('created_at')))}",
        f"тип · {_trigger_label(man.get('trigger'))}",
        f"schema · {ui.esc(man.get('schema_version') or '—')}",
        "",
        "<b>Datasets</b>",
    ]
    for d in man.get("datasets") or []:
        ok = bool(d.get("ok", True))
        mark = "✅" if ok else "❌"
        err = d.get("error")
        extra = f" · {ui.esc(err)}" if err and not ok else ""
        lines.append(
            f"{mark} <b>{ui.esc(d.get('name') or '?')}</b> · "
            f"{d.get('rows') or 0} строк · "
            f"{ui.esc(format_size(int(d.get('bytes') or 0)))}{extra}"
        )
    counts = man.get("workout_log_counts") or {}
    if counts:
        lines.append("")
        lines.append("<b>Counts</b>")
        bits = [f"{ui.esc(k)}={v}" for k, v in counts.items()]
        lines.append(" · ".join(bits))
    return "\n".join(lines)
