"""Phone layout for admin agent notes: HTML, escaping, Moscow time, splits."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from types import SimpleNamespace

from app.keyboards import (
    admin_agent_feedback_detail_kb,
    admin_agent_feedback_kb,
)
from app.services.agent.self_feedback import (
    format_feedback_aggregate,
    format_feedback_detail_pages,
    format_feedback_digest,
    format_feedback_list,
    format_msk,
    format_run_line,
    split_feedback_messages,
)


def _balanced(text: str) -> bool:
    opens = len(re.findall(r"<blockquote(?: expandable)?>", text))
    return (
        opens == text.count("</blockquote>")
        and text.count("<b>") == text.count("</b>")
        and text.count("<code>") == text.count("</code>")
        and text.count("<i>") == text.count("</i>")
    )


def _run(**kwargs):
    base = dict(
        id=12,
        user_label="Илья <admin>",
        kind="chat",
        status="ok",
        question="жим < 60 & жим",
        final_text="ответ <b>не тег</b>\n" + ("строка\n" * 40),
        steps_json='[{"name":"get_program","ok":true},{"name":"report_friction","ok":true}]',
        prompt_tokens=120,
        output_tokens=40,
        finish_reason="stop",
        created_at=datetime(2026, 12, 2, 7, 30, tzinfo=timezone.utc),
        error=None,
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def _note(**kwargs):
    base = dict(
        kind="bug",
        severity="high",
        title="пусто <b>ломает</b> & да",
        body="ожидал дни, факт []",
        tool_name="get_program",
        created_at=datetime(2026, 12, 2, 7, 30, tzinfo=timezone.utc),
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_moscow_clock_is_utc_plus_3():
    stamp = datetime(2026, 12, 2, 7, 30, tzinfo=timezone.utc)
    assert format_msk(stamp) == "02.12 10:30"
    assert format_msk(None) == "—"


def test_list_line_is_compact_and_escaped():
    run = _run()
    line = format_run_line(run, [_note(), _note(kind="improve", severity="low", title="идея")], index=1)
    assert line.startswith("1. <b>02.12 10:30</b>")
    assert "Илья &lt;admin&gt;" in line
    assert "жим &lt; 60 &amp; жим" in line
    assert "🐞1" in line
    assert "💡1" in line
    assert "120+40" in line
    assert "<b>ломает</b>" not in line
    assert _balanced(line)


def test_list_screen_one_line_per_run():
    runs = [_run(id=1), _run(id=2, user_label="К", question="привет", prompt_tokens=3, output_tokens=1)]
    grouped = {1: [_note()], 2: []}
    text = format_feedback_list(
        runs,
        grouped,
        total=2,
        page=0,
        page_size=6,
        kind_code="all",
        sev_code="all",
    )
    assert "Заметки агента" in text
    assert "1/1" in text
    assert text.count("<b>02.12 10:30</b>") == 2
    assert "🐞1" in text
    assert "3+1" in text
    assert _balanced(text)
    assert len(text) <= 4096


def test_detail_sections_emoji_and_escaping():
    pages = format_feedback_detail_pages(_run(), [_note()])
    text = "\n".join(pages)
    assert all(len(page) <= 4096 for page in pages)
    assert all(_balanced(page) for page in pages)
    assert "<b>Вопрос</b>" in text
    assert "<b>Ответ</b>" in text
    assert "<b>Tools</b>" in text
    assert "<b>Токены</b>" in text
    assert "120 in + 40 out" in text
    assert "<code>stop</code>" in text
    assert "<code>get_program</code>" in text
    assert "02.12 10:30" in text
    assert "🐞" in text and "🔴" in text
    assert "<b>пусто &lt;b&gt;ломает&lt;/b&gt; &amp; да</b>" in text
    assert "жим &lt; 60 &amp; жим" in text
    assert "<blockquote expandable>" in text
    assert "<b>не тег</b>" not in text


def test_long_note_splits_without_breaking_tags():
    body = "&" * 2000 + "\nхвост"
    pages = format_feedback_detail_pages(_run(final_text="ок", question="?"), [_note(body=body)])
    assert len(pages) >= 2
    joined = "\n".join(pages)
    assert "&amp;" in joined
    assert all(len(page) <= 4096 for page in pages)
    assert all(_balanced(page) for page in pages)
    assert all("<blockquote expandable>" in page or "ещё" in page or "Заметки" in page for page in pages)


def test_split_keeps_each_message_under_telegram_limit():
    block = "<b>x</b>\n" + _note_quote("a" * 500)
    text = "\n\n".join([block] * 20)
    parts = split_feedback_messages(text, limit=1000)
    assert len(parts) > 1
    assert all(len(part) <= 1000 or _balanced(part) for part in parts)
    assert all(len(part) <= 4096 for part in parts)


def _note_quote(text: str) -> str:
    from app import ui_copy as ui

    return f"<blockquote expandable>{ui.esc(text)}</blockquote>"


def test_aggregate_shows_count_and_latest_moscow_time():
    when = datetime(2026, 12, 2, 7, 30, tzinfo=timezone.utc)
    groups = [
        {
            "n": 4,
            "kind": "friction",
            "severity": "medium",
            "title": "не тот день",
            "body": "ждал вторник",
            "tool": "get_program",
            "latest_at": when,
            "run_ids": [9, 12],
        },
        {
            "n": 1,
            "kind": "missing_data",
            "severity": "low",
            "title": "нет веса",
            "body": "",
            "tool": None,
            "latest_at": when,
            "run_ids": [3],
        },
    ]
    text = format_feedback_aggregate(groups, scanned=8, kind_code="all")
    assert text.index("×4") < text.index("×1")
    assert "⚠️" in text and "🟠" in text
    assert "❓" in text and "🟢" in text
    assert "02.12 10:30" in text
    assert "<code>get_program</code>" in text
    assert _balanced(text)
    assert len(text) <= 4096


def test_digest_escapes_and_counts():
    items = [
        _note(),
        _note(kind="tool_failure", severity="medium", title="сбой <x>", body="упало"),
    ]
    text = format_feedback_digest(items, period_label="сутки")
    assert "сутки" in text
    assert "🐞 1" in text
    assert "🛠 1" in text
    assert "&lt;x&gt;" in text
    assert "<x>" not in text
    assert format_feedback_digest([], period_label="сутки") == ""
    assert _balanced(text)


def test_keyboard_has_pager_filters_and_back():
    markup = admin_agent_feedback_kb(
        [SimpleNamespace(id=4), SimpleNamespace(id=5)],
        page=1,
        total=18,
        page_size=6,
        kind_code="bug",
        sev_code="high",
    )
    labels = [btn.text for row in markup.inline_keyboard for btn in row]
    data = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert "◀️" in labels and "▶️" in labels
    assert "✓ 🐞" in labels
    assert "✓ 🔴" in labels
    assert "Частые" in labels
    assert any(item == "adm:agfb:0:bug:high" for item in data)
    assert any(item.startswith("adm:agfbi:4:") for item in data)
    detail = admin_agent_feedback_detail_kb(4, 1, "bug", "high", chunk=0, chunks=2)
    dlabels = [btn.text for row in detail.inline_keyboard for btn in row]
    ddata = [btn.callback_data for row in detail.inline_keyboard for btn in row]
    assert "▶️" in dlabels
    assert any(item.startswith("adm:agfb:1:bug:high") for item in ddata)
    assert "⬅️ Назад" in dlabels
