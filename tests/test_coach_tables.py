"""Coach markdown tables, safe Telegram HTML, and message splitting."""

from __future__ import annotations

import io
import re

from PIL import Image

from app.services.coach_markdown import (
    PRE_MAX_COLS,
    PhotoSegment,
    TextSegment,
    display_width,
    expand_outbound,
    html_is_telegram_safe,
    render_coach_message,
)
from app.services.coach_prompts import CORE_RULES
from app.services.telegram_safe import TELEGRAM_MESSAGE_LIMIT, chunk_telegram_text
from app.ui_copy import _coach_pretty_body, coach_html, coach_plain, coach_pretty_html

_TAG_RE = re.compile(r"<[^>]+>")


def _assert_safe(html: str) -> None:
    assert html_is_telegram_safe(html), html


def _pre_lines(html: str) -> list[str]:
    match = re.search(r"<pre>(.*)</pre>", html, re.DOTALL)
    assert match, html
    inner = match.group(1).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return inner.split("\n")


def test_display_width_cyrillic_is_one_emoji_is_two():
    assert display_width("Жим") == 3
    assert display_width("Жим") == len("Жим")
    assert display_width("А") == 1
    assert display_width("й") == 1
    assert display_width("…") == 1
    # Fullwidth latin is two columns; ambiguous Cyrillic stays one.
    assert display_width("Ａ") == 2
    assert display_width("👍") == 2
    assert display_width("👍\ufe0f") == 2
    assert display_width("🏋️") == 2
    assert display_width("👨‍👩‍👧") == 2
    assert display_width("🇷🇺") == 2
    assert display_width("👍🏻") == 2


def test_narrow_cyrillic_table_is_aligned_pre():
    raw = (
        "| Упр | кг |\n"
        "|---|---:|\n"
        "| Жим лёжа | 100 |\n"
        "| Тяга | 60 |\n"
    )
    html = coach_html(raw)
    _assert_safe(html)
    assert "<pre>" in html
    assert "|---|" not in html
    lines = _pre_lines(html)
    widths = [display_width(line) for line in lines]
    assert len(set(widths)) == 1
    assert widths[0] <= PRE_MAX_COLS
    # "Жим лёжа" is wider than "Тяга"; the kg column is right-aligned.
    data = [line for line in lines if "100" in line][0]
    assert data.rstrip().endswith("100 |")
    assert "Жим лёжа" in html
    assert "&lt;" not in html or "Жим" in html


def test_emoji_column_aligns_with_cyrillic():
    raw = "| Метка | Статус |\n|---|---|\n| 👍 | ок |\n| Жим | да |\n"
    html = coach_html(raw)
    _assert_safe(html)
    lines = _pre_lines(html)
    assert len({display_width(line) for line in lines}) == 1
    assert all(display_width(line) <= PRE_MAX_COLS for line in lines)
    assert "👍" in html


def test_wide_table_becomes_png_with_header_band():
    headers = [f"Д{i}" for i in range(8)]
    rows = [[f"{r}{c}" for c in range(8)] for r in range(6)]
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "---|" * 8,
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    raw = "Сравнение недели\n\n" + "\n".join(lines)
    segments = render_coach_message(raw, pretty=False, images=True)
    photos = [s for s in segments if isinstance(s, PhotoSegment)]
    texts = [s for s in segments if isinstance(s, TextSegment)]
    assert len(photos) == 1
    assert photos[0].png.startswith(b"\x89PNG")
    assert len(photos[0].png) < 400_000
    assert "<b>" in photos[0].alt_html
    img = Image.open(io.BytesIO(photos[0].png))
    assert img.mode == "RGB"
    assert img.size[0] <= 1100
    assert img.size[1] <= 1800
    header_px = img.getpixel((3, 3))
    assert header_px[1] > header_px[0]
    assert header_px[1] > 60
    body_px = img.getpixel((3, img.size[1] // 2))
    assert body_px != header_px
    # Prose around the table is still HTML, not dropped.
    assert any("Сравнение" in t.html for t in texts)
    assert all(html_is_telegram_safe(t.html) for t in texts)


def test_wide_table_without_image_is_list_not_raw_pipes():
    headers = [f"Д{i}" for i in range(8)]
    rows = [[f"{r}{c}" for c in range(8)] for r in range(6)]
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "---|" * 8,
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    html = coach_html("\n".join(lines))
    _assert_safe(html)
    assert "<pre>" not in html
    assert "|---|" not in html
    assert "<b>" in html


def test_transpose_makes_a_wide_grid_fit_in_pre():
    raw = (
        "| Упр | Понедельник | Вторник | Среда | Четверг | Пятница |\n"
        "|---|---|---|---|---|---|\n"
        "| Жим | 80 | 82 | — | 85 | 90 |\n"
        "| Тяга | — | 60 | 62 | — | 64 |\n"
    )
    segments = render_coach_message(raw, pretty=False, images=True)
    assert segments and all(isinstance(s, TextSegment) for s in segments)
    html = segments[0].html
    _assert_safe(html)
    assert "<pre>" in html
    assert "Понедельник" in html
    lines = _pre_lines(html)
    assert all(display_width(line) <= PRE_MAX_COLS for line in lines)
    assert len({display_width(line) for line in lines}) == 1


def test_long_cells_become_a_list_per_row():
    comment = (
        "Держи лопатки сведёнными и не гонись за весом в этом движении. " * 3
    )
    raw = f"| Тема | Комментарий |\n|---|---|\n| Жим | {comment} |\n"
    segments = render_coach_message(raw, pretty=True, images=True)
    assert segments and all(isinstance(s, TextSegment) for s in segments)
    html = segments[0].html
    _assert_safe(html)
    assert "<pre>" not in html
    assert "|---|" not in html
    assert "<b>Комментарий</b>" in html
    assert "лопатки" in html


def test_markdown_around_table_is_safe_html():
    raw = (
        "## Тема\n\n"
        "**жир** и *курс* и `кг`\n\n"
        "- пункт\n\n"
        "5 < 10 & 11\n\n"
        "```\n"
        "a < b & c\n"
        "```\n\n"
        "| Упр | кг |\n"
        "|---|---|\n"
        "| Жим | 80 |\n"
    )
    html = coach_html(raw)
    _assert_safe(html)
    assert "<b>Тема</b>" in html
    assert "<b>жир</b>" in html
    assert "<i>курс</i>" in html
    assert "<code>кг</code>" in html
    assert "• пункт" in html
    assert "&lt;" in html
    assert "&amp;" in html
    assert "<pre>" in html
    assert "a &lt; b &amp; c" in html
    assert "|---|" not in html
    # A raw "<" only belongs to a tag.
    assert "<" not in _TAG_RE.sub("", html)


def test_pretty_without_table_stays_cards():
    raw = "## Тема\n\n**Жим лёжа**\n- факт: 80×8\n"
    assert coach_pretty_html(raw) == _coach_pretty_body(raw)
    out = coach_pretty_html(raw)
    _assert_safe(out)
    assert "<blockquote>" in out
    assert "<b>Жим лёжа</b>" in out


def test_ampersand_in_cell_is_escaped_inside_pre():
    html = coach_html("| A | B |\n|---|---|\n| a & b | 1 |\n")
    _assert_safe(html)
    assert "&amp;" in html
    assert "<pre>" in html


def test_splitter_keeps_pre_and_tags_intact():
    intro = "Строка про зал и технику.\n\n" * 80
    table = "| Упр | кг |\n|---|---|\n| Жим | 80 |\n| Тяга | 60 |\n"
    html = coach_html(intro + table + "\n\n" + intro)
    _assert_safe(html)
    chunks = chunk_telegram_text(html, limit=500)
    assert chunks
    assert all(len(c) <= 500 for c in chunks)
    for chunk in chunks:
        _assert_safe(chunk)
    owners = [c for c in chunks if "<pre>" in c]
    assert len(owners) == 1
    assert "</pre>" in owners[0]
    assert "Жим" in owners[0] and "80" in owners[0]
    # No chunk ends inside a tag.
    for chunk in chunks:
        assert not re.search(r"<[^>]*$", chunk)


def test_splitter_reopens_bold_and_respects_4096():
    html = "<b>" + " ".join(f"слово{i}" for i in range(400)) + "</b>"
    chunks = chunk_telegram_text(html, limit=300)
    assert all(len(c) <= 300 for c in chunks)
    for chunk in chunks:
        _assert_safe(chunk)
        assert chunk.startswith("<b>")
        assert chunk.endswith("</b>")
    plain = " ".join(re.sub(r"<[^>]+>", "", c) for c in chunks)
    for i in range(400):
        assert f"слово{i}" in plain

    huge = "я" * 5000
    parts = chunk_telegram_text(huge, limit=10_000)
    assert all(len(p) <= TELEGRAM_MESSAGE_LIMIT for p in parts)
    assert sum(len(p) for p in parts) == 5000


def test_splitter_does_not_slice_a_blockquote_that_fits():
    card = "<blockquote>" + ("линия факта\n" * 12) + "</blockquote>"
    assert len(card) < 700
    text = ("абзац описания. " * 40) + "\n\n" + card + "\n\n" + ("хвост сообщения. " * 40)
    chunks = chunk_telegram_text(text, limit=700)
    assert all(len(c) <= 700 for c in chunks)
    owners = [c for c in chunks if "линия факта" in c]
    assert len(owners) == 1
    assert owners[0].count("<blockquote>") == owners[0].count("</blockquote>") == 1
    for chunk in chunks:
        _assert_safe(chunk)


def test_splitter_short_text_unchanged():
    assert chunk_telegram_text("привет", limit=100) == ["привет"]
    assert chunk_telegram_text("", limit=100) == []
    assert chunk_telegram_text("   \n\n", limit=50) == []


def test_expand_outbound_puts_photo_between_text():
    headers = [f"Д{i}" for i in range(8)]
    rows = [[f"{r}{c}" for c in range(8)] for r in range(6)]
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * 8]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    raw = "До таблицы.\n\n" + "\n".join(lines) + "\n\nПосле таблицы."
    parts = expand_outbound(render_coach_message(raw, pretty=False, images=True), limit=4096)
    kinds = [type(p) for p in parts]
    assert kinds[0] is TextSegment
    assert PhotoSegment in kinds
    assert any(isinstance(p, TextSegment) and "После" in p.html for p in parts)
    photo_at = next(i for i, p in enumerate(parts) if isinstance(p, PhotoSegment))
    assert photo_at > 0
    assert isinstance(parts[photo_at - 1], TextSegment)
    assert "До таблицы" in parts[photo_at - 1].html


def test_core_rules_mention_compact_tables():
    assert "таблиц" in CORE_RULES.lower()
    assert "4 колонок" in CORE_RULES
    assert "картинк" in CORE_RULES
    assert "сарказм" not in CORE_RULES.lower()
    assert "Бендер" not in CORE_RULES


def test_pipe_without_separator_is_not_a_table():
    html = coach_html("вес 80 | повтор 10, без таблицы")
    _assert_safe(html)
    assert "<pre>" not in html
    assert "80" in html


def test_unbalanced_markup_falls_back_to_escaped_text():
    from app.services.coach_markdown import ensure_safe_html

    out = ensure_safe_html("<b>нет закрытия", "5 < 6")
    assert out == "5 &lt; 6"
    assert "<" not in out


def test_oversized_pre_is_split_without_dropping_text():
    inner = "Жим лёжа  80×8\n" * 80
    pre = "<pre>" + inner + "</pre>"
    chunks = chunk_telegram_text("вступление\n\n" + pre + "\n\n" + "хвост " * 30, limit=400)
    assert chunks
    assert all(len(c) <= 400 for c in chunks)
    for chunk in chunks:
        _assert_safe(chunk)
    body = "".join(
        c.split("<pre>", 1)[1].split("</pre>", 1)[0] if "<pre>" in c else ""
        for c in chunks
    )
    assert inner.strip() in body.replace("\n</pre>", "\n") or inner[:40] in body
    assert body.count("Жим лёжа") == inner.count("Жим лёжа")


def test_plain_fallback_has_no_tags():
    raw = "**жир** и <b>уже тег</b>"
    plain = coach_plain(coach_html(raw))
    assert "<b>" not in plain
    assert "жир" in plain
