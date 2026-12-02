"""Admin backup detail: download button and send path (no live Telegram)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import ui_copy as ui
from app.keyboards import admin_backup_detail_kb
from app.services.backup import (
    TELEGRAM_BOT_UPLOAD_LIMIT,
    format_backup_download_caption,
    format_size,
    resolve_backup_zip,
)


STEM = "20261201_161428"
CALLBACK = f"adm:bak:dl:{STEM}"


def test_detail_keyboard_has_download_above_delete():
    kb = admin_backup_detail_kb(STEM)
    rows = kb.inline_keyboard
    assert rows[0][0].text == ui.BTN_ADM_BACKUP_DOWNLOAD
    assert rows[0][0].text == "⬇️ Скачать"
    assert rows[0][0].callback_data == CALLBACK
    assert len(CALLBACK.encode("utf-8")) <= 64
    assert rows[1][0].text == "🗑️ Удалить"
    assert rows[1][0].callback_data == f"adm:bak:del:{STEM}"
    assert rows[2][0].callback_data == "adm:bak:hist:0"


def test_resolve_backup_zip_accepts_stem_and_rejects_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.backup.backups_dir", lambda settings=None: tmp_path
    )
    got = resolve_backup_zip(STEM)
    assert got == (tmp_path / f"gymflex_{STEM}.zip").resolve()

    assert resolve_backup_zip("") is None
    assert resolve_backup_zip("../etc/passwd") is None
    assert resolve_backup_zip("..") is None
    assert resolve_backup_zip("20261201_161428/../secret") is None
    assert resolve_backup_zip("20261201_161428.zip") is None  # extra suffix/dot
    assert resolve_backup_zip("foo bar") is None


def test_download_caption_includes_name_size_date(tmp_path):
    path = tmp_path / f"gymflex_{STEM}.zip"
    path.write_bytes(b"x" * 2048)
    cap = format_backup_download_caption(
        path, {"created_at": "2026-12-01T16:14:28+03:00"}
    )
    assert path.name in cap
    assert format_size(2048) in cap
    assert "⬇️ Скачать" in cap
    assert "2026" in cap or "16:14" in cap or "01.12" in cap


def _callback(data: str = CALLBACK) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.from_user = MagicMock(id=804749918, full_name="Ilya")
    cb.message = MagicMock()
    cb.message.answer_document = AsyncMock()
    cb.message.answer = AsyncMock()
    cb.answer = AsyncMock()
    return cb


async def _ok_admin(*_a, **_k):
    return object()


async def _no_admin(*_a, **_k):
    return None


@pytest.mark.asyncio
async def test_adm_bak_dl_sends_document(tmp_path, monkeypatch):
    path = tmp_path / f"gymflex_{STEM}.zip"
    path.write_bytes(b"PK\x03\x04fake-zip")
    monkeypatch.setattr(
        "app.services.backup.backups_dir", lambda settings=None: tmp_path
    )
    monkeypatch.setattr("app.handlers.admin._full_admin", _ok_admin)

    from app.handlers.admin import adm_bak_dl

    cb = _callback()
    await adm_bak_dl(cb)

    cb.answer.assert_awaited_once()
    assert cb.answer.await_args.args[0] == "Отправляю…"
    cb.message.answer_document.assert_awaited_once()
    kwargs = cb.message.answer_document.await_args.kwargs
    doc = kwargs["document"]
    assert Path(getattr(doc, "path", None) or doc).resolve() == path.resolve()
    caption = kwargs["caption"]
    assert path.name in caption
    assert format_size(path.stat().st_size) in caption
    cb.message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_adm_bak_dl_rejects_non_admin(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.backup.backups_dir", lambda settings=None: tmp_path
    )
    monkeypatch.setattr("app.handlers.admin._full_admin", _no_admin)
    from app.handlers.admin import adm_bak_dl

    cb = _callback()
    await adm_bak_dl(cb)
    cb.answer.assert_awaited_once()
    assert "Нет доступа" in cb.answer.await_args.args[0]
    assert cb.answer.await_args.kwargs.get("show_alert") is True
    cb.message.answer_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_adm_bak_dl_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.backup.backups_dir", lambda settings=None: tmp_path
    )
    monkeypatch.setattr("app.handlers.admin._full_admin", _ok_admin)
    from app.handlers.admin import adm_bak_dl

    cb = _callback()
    await adm_bak_dl(cb)
    cb.answer.assert_awaited_once()
    assert "не найден" in cb.answer.await_args.args[0].lower()
    assert cb.answer.await_args.kwargs.get("show_alert") is True
    cb.message.answer_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_adm_bak_dl_rejects_oversize(tmp_path, monkeypatch):
    path = tmp_path / f"gymflex_{STEM}.zip"
    path.write_bytes(b"0123456789ab")  # 12 bytes
    monkeypatch.setattr(
        "app.services.backup.backups_dir", lambda settings=None: tmp_path
    )
    monkeypatch.setattr("app.services.backup.TELEGRAM_BOT_UPLOAD_LIMIT", 10)
    monkeypatch.setattr("app.handlers.admin._full_admin", _ok_admin)
    # handler imports TELEGRAM_BOT_UPLOAD_LIMIT inside the function, so the
    # name is looked up on the module at call time — patch the service module.
    from app.handlers.admin import adm_bak_dl

    cb = _callback()
    await adm_bak_dl(cb)
    cb.answer.assert_awaited_once()
    msg = cb.answer.await_args.args[0]
    assert "50 МБ" in msg or "большой" in msg.lower()
    assert cb.answer.await_args.kwargs.get("show_alert") is True
    cb.message.answer_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_adm_bak_dl_rejects_traversal_callback(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.backup.backups_dir", lambda settings=None: tmp_path
    )
    monkeypatch.setattr("app.handlers.admin._full_admin", _ok_admin)
    from app.handlers.admin import adm_bak_dl

    cb = _callback(data="adm:bak:dl:../secret")
    await adm_bak_dl(cb)
    assert "не найден" in cb.answer.await_args.args[0].lower()
    cb.message.answer_document.assert_not_awaited()
