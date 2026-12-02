"""Markdown coach replies → safe Telegram HTML, with tables as <pre> or PNG.

Telegram does not render GitHub tables. Narrow ones become an aligned monospace
block (Cyrillic is one column, emoji two, so padding matches a phone). Wide
ones become a small PNG, or a list-per-row when the cells are long prose.
Every other character is escaped; the only tags we emit are ones Telegram
accepts, and each tag is closed.
"""

from __future__ import annotations

import io
import logging
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from app.ui_copy import esc, sanitize_coach_user_text

logger = logging.getLogger("gymflex.coach")

# Telegram mobile <pre> wraps around 32–38 monospace columns. Stay at 34 so
# a narrow phone does not wrap a row and break the alignment.
PRE_MAX_COLS = 34
MAX_WRAP_LINES = 4
_TELEGRAM_MESSAGE_LIMIT = 4096

_FONT_DIR = Path(__file__).resolve().parent.parent / "data" / "fonts"
_FONT_REGULAR = _FONT_DIR / "DejaVuSans.ttf"
_FONT_BOLD = _FONT_DIR / "DejaVuSans-Bold.ttf"

# Bitstream Vera / DejaVu license ships next to the files (DejaVu-LICENSE.txt).

_ZERO_WIDTH = frozenset(
    {
        0x200B,
        0x200C,
        0x200D,
        0x2060,
        0xFE0E,
        0xFE0F,
        0xFEFF,
    }
)
_MOD_ZERO = _ZERO_WIDTH - {0x200D}

_SEP_CELL = re.compile(r"^:?-+:?$")
_NUM_CELL = re.compile(r"^[\d.,+\-–—×xXхХ%/·• ]+$")
_TAG_RE = re.compile(r"<(/?)([a-zA-Z][\w-]*)([^>]*)>")
_ALLOWED_TAGS = frozenset(
    {
        "b",
        "strong",
        "i",
        "em",
        "u",
        "s",
        "code",
        "pre",
        "a",
        "blockquote",
        "tg-spoiler",
    }
)

_BG = (28, 31, 36)
_ZEBRA = (37, 42, 49)
_HEADER_BG = (36, 92, 74)
_HEADER_FG = (255, 255, 255)
_FG = (232, 234, 237)
_GRID = (58, 64, 72)


@dataclass
class TextSegment:
    html: str
    plain: str


@dataclass
class PhotoSegment:
    png: bytes
    alt_html: str
    alt_plain: str


Segment = TextSegment | PhotoSegment


@dataclass
class _Table:
    headers: list[str]
    rows: list[list[str]]
    aligns: list[str]  # left | right | center, from the separator row


def _is_skin(cp: int) -> bool:
    return 0x1F3FB <= cp <= 0x1F3FF


def _is_emoji_cp(cp: int) -> bool:
    if 0x1F300 <= cp <= 0x1FAFF:
        return True
    if 0x1F1E6 <= cp <= 0x1F1FF:
        return True
    if 0x2600 <= cp <= 0x27BF:
        return True
    if 0x231A <= cp <= 0x231B or 0x23E9 <= cp <= 0x23FA:
        return True
    if cp in {0x2764, 0x2B50, 0x2B55, 0x3030, 0x303D, 0x3297, 0x3299}:
        return True
    return False


def _is_wide_char(ch: str) -> bool:
    """One column for Cyrillic (Unicode 'ambiguous'), two for emoji and fullwidth."""
    eaw = unicodedata.east_asian_width(ch)
    if eaw in {"W", "F"}:
        return True
    return _is_emoji_cp(ord(ch))


def _consume_modifiers(s: str, i: int) -> int:
    n = len(s)
    while i < n:
        cp = ord(s[i])
        if cp == 0x200D:
            break
        if unicodedata.combining(s[i]) or cp in _MOD_ZERO or _is_skin(cp):
            i += 1
            continue
        break
    return i


def iter_glyphs(text: str):
    """Yield (cluster, column_width). Emoji and ZWJ sequences count as one glyph."""
    s = text or ""
    i = 0
    n = len(s)
    while i < n:
        start = i
        ch = s[i]
        cp = ord(ch)
        if unicodedata.combining(ch) or cp in _ZERO_WIDTH or _is_skin(cp):
            i += 1
            yield s[start:i], 0
            continue
        if 0x1F1E6 <= cp <= 0x1F1FF:
            i += 1
            if i < n and 0x1F1E6 <= ord(s[i]) <= 0x1F1FF:
                i += 1
            i = _consume_modifiers(s, i)
            yield s[start:i], 2
            continue
        wide = _is_wide_char(ch)
        i += 1
        while i < n:
            ncp = ord(s[i])
            if ncp == 0xFE0F:
                wide = True
                i += 1
                continue
            if ncp == 0x200D:
                i += 1
                if i < n and not (
                    unicodedata.combining(s[i]) or ord(s[i]) in _ZERO_WIDTH
                ):
                    i += 1
                i = _consume_modifiers(s, i)
                wide = True
                continue
            if unicodedata.combining(s[i]) or ncp in _MOD_ZERO or _is_skin(ncp):
                i += 1
                continue
            break
        yield s[start:i], 2 if wide else 1


def display_width(text: str) -> int:
    """Columns in Telegram monospace: Cyrillic = 1, emoji = 2, combining = 0."""
    return sum(w for _, w in iter_glyphs(text))


def _truncate(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    if width == 1:
        return "…"
    budget = width - 1
    out: list[str] = []
    acc = 0
    for cluster, w in iter_glyphs(text):
        if acc + w > budget:
            break
        out.append(cluster)
        acc += w
    return "".join(out) + "…"


def _pad(text: str, width: int, align: str) -> str:
    text = _truncate(text, width)
    gap = max(0, width - display_width(text))
    if align == "right":
        return (" " * gap) + text
    if align == "center":
        left = gap // 2
        return (" " * left) + text + (" " * (gap - left))
    return text + (" " * gap)


def _wrap_cols(text: str, width: int) -> list[str]:
    if width <= 0:
        return [""]
    words = (text or "").split()
    if not words:
        return [""]
    lines: list[str] = []
    cur = ""

    def _break_token(token: str) -> list[str]:
        parts: list[str] = []
        buf = ""
        for cluster, _w in iter_glyphs(token):
            if display_width(buf + cluster) > width and buf:
                parts.append(buf)
                buf = cluster
            else:
                buf += cluster
        if buf:
            parts.append(buf)
        return parts or [""]

    for word in words:
        if display_width(word) > width:
            if cur:
                lines.append(cur)
                cur = ""
            bits = _break_token(word)
            if len(bits) > 1:
                lines.extend(bits[:-1])
            cur = bits[-1]
            continue
        trial = word if not cur else f"{cur} {word}"
        if display_width(trial) <= width:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines or [""]


def html_to_plain(html: str) -> str:
    import html as html_lib

    text = _TAG_RE.sub("", html or "")
    return html_lib.unescape(text).strip()


def html_is_telegram_safe(html: str) -> bool:
    """Balanced allowed tags, and no raw ``<`` / ``>`` outside them."""
    stack: list[str] = []
    last = 0
    for match in _TAG_RE.finditer(html or ""):
        between = html[last : match.start()]
        if "<" in between or ">" in between:
            return False
        last = match.end()
        name = match.group(2).lower()
        if name not in _ALLOWED_TAGS:
            return False
        raw = match.group(0)
        if raw.endswith("/>") or name == "br":
            continue
        if match.group(1):
            if not stack or stack[-1] != name:
                return False
            stack.pop()
        else:
            stack.append(name)
    tail = (html or "")[last:]
    if "<" in tail or ">" in tail:
        return False
    return not stack


def ensure_safe_html(html: str, source: str) -> str:
    if html and html_is_telegram_safe(html):
        return html
    return esc(sanitize_coach_user_text(source))


def _cell_plain(raw: str) -> str:
    text = (raw or "").replace("\\|", "|").strip()
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"(?<!\*)\*(?!\*)([^*\n]+)\*(?!\*)", r"\1", text)
    text = re.sub(r"(?<!_)_(?!_)([^_\n]+)_(?!_)", r"\1", text)
    return text.strip()


def _split_row(line: str) -> list[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    cells: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "|":
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    cells.append("".join(buf).strip())
    return cells


def _is_separator(line: str) -> bool:
    cells = _split_row(line)
    if len(cells) < 2:
        return False
    return all(_SEP_CELL.fullmatch(c.replace(" ", "")) for c in cells)


def _alignment(cell: str) -> str:
    token = cell.replace(" ", "")
    if token.startswith(":") and token.endswith(":") and len(token) > 2:
        return "center"
    if token.endswith(":"):
        return "right"
    return "left"


def _parse_table(lines: list[str]) -> _Table | None:
    if len(lines) < 2 or not _is_separator(lines[1]):
        return None
    header_cells = [_cell_plain(c) for c in _split_row(lines[0])]
    sep_cells = _split_row(lines[1])
    ncols = max(len(header_cells), len(sep_cells))
    if ncols < 2:
        return None
    while len(header_cells) < ncols:
        header_cells.append("")
    header_cells = header_cells[:ncols]
    aligns = [_alignment(sep_cells[i]) if i < len(sep_cells) else "left" for i in range(ncols)]
    rows: list[list[str]] = []
    for line in lines[2:]:
        if not line.strip() or "|" not in line:
            break
        cells = [_cell_plain(c) for c in _split_row(line)]
        if len(cells) < ncols:
            cells.extend([""] * (ncols - len(cells)))
        rows.append(cells[:ncols])
    # Numeric columns default to the right when the separator didn't say.
    for j in range(ncols):
        if aligns[j] != "left":
            continue
        body = [row[j] for row in rows if row[j].strip()]
        if body and all(_NUM_CELL.fullmatch(c.strip()) for c in body):
            aligns[j] = "right"
    return _Table(headers=header_cells, rows=rows, aligns=aligns)


def _line_width(widths: list[int]) -> int:
    if not widths:
        return 0
    # "| " + cells joined by " | " + " |"
    return sum(widths) + 3 * len(widths) + 1


def _fmt_row(cells: list[str], widths: list[int], aligns: list[str]) -> str:
    padded = [_pad(c, w, a) for c, w, a in zip(cells, widths, aligns)]
    return "| " + " | ".join(padded) + " |"


def _sep_line(widths: list[int], aligns: list[str]) -> str:
    bits: list[str] = []
    for w, align in zip(widths, aligns):
        if w <= 0:
            bits.append("")
        elif align == "right" and w >= 2:
            bits.append("-" * (w - 1) + ":")
        elif align == "center" and w >= 3:
            bits.append(":" + "-" * (w - 2) + ":")
        else:
            bits.append("-" * w)
    return "| " + " | ".join(bits) + " |"


def _natural_widths(table: _Table) -> list[int]:
    widths = [max(1, display_width(h)) for h in table.headers]
    for row in table.rows:
        for j, cell in enumerate(row):
            widths[j] = max(widths[j], display_width(cell), 1)
    return widths


def _gentle(natural: list[int], fitted: list[int]) -> bool:
    """True when trimming hides only a little of a long cell.

    Short tokens (a day, a weight, an emoji) stay whole — chopping them down
    to an ellipsis is worse than switching to a picture or a list.
    """
    for src, dst in zip(natural, fitted):
        if dst >= src:
            continue
        if src <= 6 or dst < 6 or src - dst > 8:
            return False
    return True


def _shrink_to(natural: list[int], avail: int, floor: int) -> list[int] | None:
    if avail <= 0:
        return None
    widths = natural[:]
    if sum(widths) <= avail:
        return widths
    guard = sum(widths) + 2
    while sum(widths) > avail and guard > 0:
        guard -= 1
        idx = max(range(len(widths)), key=lambda k: widths[k])
        if widths[idx] <= floor:
            return None
        widths[idx] -= 1
    if sum(widths) > avail:
        return None
    return widths


def _render_pre_text(table: _Table) -> str | None:
    ncols = len(table.headers)
    if ncols < 2:
        return None
    natural = _natural_widths(table)
    overhead = 3 * ncols + 1
    avail = PRE_MAX_COLS - overhead
    if avail < ncols:
        return None

    def _single(widths: list[int]) -> str:
        lines = [_fmt_row(table.headers, widths, table.aligns), _sep_line(widths, table.aligns)]
        for row in table.rows:
            lines.append(_fmt_row(row, widths, table.aligns))
        return "\n".join(lines)

    if _line_width(natural) <= PRE_MAX_COLS:
        return _single(natural)

    fitted = _shrink_to(natural, avail, floor=1)
    if fitted is not None and _gentle(natural, fitted):
        return _single(fitted)

    if not 2 <= ncols <= 4:
        return None
    wrapped = _shrink_to(natural, avail, floor=4)
    if wrapped is None:
        return None
    # Don't wrap a column that didn't need it into a huge paragraph.
    max_lines = 1
    wrapped_rows: list[list[list[str]]] = []
    head_lines = [_wrap_cols(h, w) for h, w in zip(table.headers, wrapped)]
    max_lines = max(max_lines, max(len(x) for x in head_lines))
    for row in table.rows:
        cells = [_wrap_cols(c, w) for c, w in zip(row, wrapped)]
        max_lines = max(max_lines, max(len(x) for x in cells))
        wrapped_rows.append(cells)
        if max_lines > MAX_WRAP_LINES:
            return None
    if max_lines > MAX_WRAP_LINES:
        return None

    lines = []
    height = max(len(c) for c in head_lines)
    for i in range(height):
        band = [c[i] if i < len(c) else "" for c in head_lines]
        lines.append(_fmt_row(band, wrapped, table.aligns))
    lines.append(_sep_line(wrapped, table.aligns))
    for cells in wrapped_rows:
        height = max(len(c) for c in cells)
        for i in range(height):
            band = [c[i] if i < len(c) else "" for c in cells]
            lines.append(_fmt_row(band, wrapped, table.aligns))
    text = "\n".join(lines)
    if any(display_width(line) > PRE_MAX_COLS for line in lines):
        return None
    return text


def _transpose(table: _Table) -> _Table | None:
    if len(table.headers) < 3 or not table.rows:
        return None
    if len(table.headers) < 5 and len(table.headers) <= len(table.rows):
        return None
    new_headers = [table.headers[0]] + [row[0] for row in table.rows]
    new_rows: list[list[str]] = []
    for j in range(1, len(table.headers)):
        new_rows.append([table.headers[j]] + [row[j] for row in table.rows])
    aligns = ["left"] * len(new_headers)
    return _Table(headers=new_headers, rows=new_rows, aligns=aligns)


def _is_prose_table(table: _Table) -> bool:
    if len(table.headers) > 3:
        return False
    cells = [display_width(c) for row in table.rows for c in row]
    if not cells:
        return False
    return (sum(cells) / len(cells)) >= 22


def _render_list(table: _Table) -> str:
    blocks: list[str] = []
    for row in table.rows:
        lines: list[str] = []
        for header, cell in zip(table.headers, row):
            if not cell:
                continue
            label = header.strip()
            if label:
                lines.append(f"<b>{esc(label)}</b>: {esc(cell)}")
            else:
                lines.append(esc(cell))
        if lines:
            blocks.append("\n".join(lines))
    if blocks:
        return "\n\n".join(blocks)
    head = " · ".join(esc(h) for h in table.headers if h)
    return head


def _list_plain(table: _Table) -> str:
    return html_to_plain(_render_list(table))


def _wrap_px(text: str, font, max_px: int) -> list[str]:
    if max_px < 8:
        max_px = 8
    words = (text or "").split()
    if not words:
        return [""]

    def width(s: str) -> float:
        return float(font.getlength(s)) if s else 0.0

    lines: list[str] = []
    cur = ""
    for word in words:
        if width(word) > max_px:
            if cur:
                lines.append(cur)
                cur = ""
            buf = ""
            for cluster, _w in iter_glyphs(word):
                if width(buf + cluster) > max_px and buf:
                    lines.append(buf)
                    buf = cluster
                else:
                    buf += cluster
            cur = buf
            continue
        trial = word if not cur else f"{cur} {word}"
        if width(trial) <= max_px:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines or [""]


def render_table_png(table: _Table) -> bytes | None:
    """Small dark table image. None when Pillow or the Cyrillic font is missing."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        logger.warning("Pillow is not installed; wide table stays text")
        return None
    if not _FONT_REGULAR.is_file() or not _FONT_BOLD.is_file():
        logger.warning("Cyrillic font missing in %s", _FONT_DIR)
        return None

    headers = table.headers[:12]
    aligns = table.aligns[: len(headers)]
    rows = [row[: len(headers)] for row in table.rows[:40]]
    truncated = len(table.headers) > 12 or len(table.rows) > 40
    if not headers:
        return None

    try:
        font = ImageFont.truetype(str(_FONT_REGULAR), 16)
        font_b = ImageFont.truetype(str(_FONT_BOLD), 16)
    except Exception:
        logger.warning("Could not load DejaVu font", exc_info=True)
        return None

    pad_x, pad_y = 10, 7
    line_h = 20
    max_table_w = 960
    max_col = 240
    min_col = 36

    def col_natural(idx: int, use_font) -> int:
        samples = [headers[idx]] + [row[idx] for row in rows if idx < len(row)]
        widest = 0
        for sample in samples:
            for line in _wrap_px(sample, use_font, max_col - 2 * pad_x):
                widest = max(widest, int(use_font.getlength(line)))
        return max(min_col, min(max_col, widest + 2 * pad_x))

    col_w = [col_natural(i, font_b if i == 0 else font) for i in range(len(headers))]
    # Header text may be bolder/wider than the body measure above.
    for i, header in enumerate(headers):
        for line in _wrap_px(header, font_b, max_col - 2 * pad_x):
            col_w[i] = max(col_w[i], min(max_col, int(font_b.getlength(line)) + 2 * pad_x))
    scale = 1.0
    total = sum(col_w) + 1
    if total > max_table_w:
        scale = max_table_w / total
        col_w = [max(min_col, int(w * scale)) for w in col_w]

    def cell_lines(text: str, width: int, use_font) -> list[str]:
        return _wrap_px(text or "", use_font, max(8, width - 2 * pad_x))

    header_lines = [cell_lines(h, col_w[i], font_b) for i, h in enumerate(headers)]
    header_h = pad_y * 2 + line_h * max(1, max(len(x) for x in header_lines))
    row_heights: list[int] = []
    body_lines: list[list[list[str]]] = []
    for row in rows:
        lines = [
            cell_lines(row[i] if i < len(row) else "", col_w[i], font)
            for i in range(len(headers))
        ]
        body_lines.append(lines)
        row_heights.append(pad_y * 2 + line_h * max(1, max(len(x) for x in lines)))
    if truncated:
        row_heights.append(pad_y * 2 + line_h)
    height = header_h + sum(row_heights) + 1
    width = sum(col_w) + 1
    if width > 1100 or height > 1800:
        logger.info("Table image capped (%sx%s)", width, height)
        return None

    img = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, width - 1, header_h - 1), fill=_HEADER_BG)
    y = header_h
    for r, rh in enumerate(row_heights):
        if r % 2 == 1 and not (truncated and r == len(row_heights) - 1 and not rows):
            draw.rectangle((0, y, width - 1, y + rh - 1), fill=_ZEBRA)
        y += rh

    def _draw_lines(lines: list[str], x: int, y0: int, col_width: int, use_font, fill, align: str) -> None:
        for li, line in enumerate(lines):
            tw = float(use_font.getlength(line)) if line else 0.0
            if align == "right":
                tx = x + col_width - pad_x - tw
            elif align == "center":
                tx = x + (col_width - tw) / 2
            else:
                tx = x + pad_x
            tx = max(x + 2, min(tx, x + col_width - 2))
            draw.text((tx, y0 + pad_y + li * line_h), line, font=use_font, fill=fill)

    x = 0
    for i, lines in enumerate(header_lines):
        _draw_lines(lines, x, 0, col_w[i], font_b, _HEADER_FG, "left")
        x += col_w[i]
    y = header_h
    for r, lines in enumerate(body_lines):
        x = 0
        for i, cell in enumerate(lines):
            _draw_lines(cell, x, y, col_w[i], font, _FG, aligns[i] if i < len(aligns) else "left")
            x += col_w[i]
        y += row_heights[r]
    if truncated:
        draw.text((pad_x, y + pad_y), "…", font=font, fill=_FG)

    # Grid on top of fills.
    x = 0
    for w in col_w[:-1]:
        x += w
        draw.line((x, 0, x, height - 1), fill=_GRID)
    y = header_h
    draw.line((0, header_h, width - 1, header_h), fill=_GRID)
    for rh in row_heights[:-1]:
        y += rh
        draw.line((0, y, width - 1, y), fill=_GRID)
    draw.rectangle((0, 0, width - 1, height - 1), outline=_GRID)

    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=3)
    data = buf.getvalue()
    img.close()
    return data


def _render_table(table: _Table, *, images: bool) -> Segment:
    pre = _render_pre_text(table)
    if pre is None:
        flipped = _transpose(table)
        if flipped is not None:
            pre = _render_pre_text(flipped)
    if pre is not None:
        return TextSegment(f"<pre>{esc(pre)}</pre>", pre)
    alt_html = _render_list(table)
    alt_plain = html_to_plain(alt_html)
    if images and not _is_prose_table(table):
        png = render_table_png(table)
        if png:
            return PhotoSegment(png=png, alt_html=alt_html, alt_plain=alt_plain)
    return TextSegment(alt_html, alt_plain)


_FENCE_OPEN = re.compile(r"^```")


def _parse_blocks(text: str) -> list[tuple[str, object]]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[tuple[str, object]] = []
    prose: list[str] = []
    i = 0

    def flush() -> None:
        if prose and any(line.strip() for line in prose):
            blocks.append(("prose", "\n".join(prose).strip("\n")))
        prose.clear()

    while i < len(lines):
        line = lines[i]
        if _FENCE_OPEN.match(line.strip()):
            flush()
            i += 1
            body: list[str] = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                body.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            blocks.append(("fence", "\n".join(body)))
            continue
        if (
            i + 1 < len(lines)
            and "|" in line
            and _is_separator(lines[i + 1])
        ):
            flush()
            chunk = [line, lines[i + 1]]
            i += 2
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                if _is_separator(lines[i]):
                    break
                chunk.append(lines[i])
                i += 1
            table = _parse_table(chunk)
            if table is not None:
                blocks.append(("table", table))
            else:
                prose.extend(chunk)
            continue
        prose.append(line)
        i += 1
    flush()
    return blocks


_CODE_SLOT = re.compile("\ufdd0(\\d+)\ufdd1")


def _format_prose(text: str, *, pretty: bool) -> str:
    from app.ui_copy import _coach_html_body, _coach_pretty_body

    slots: list[str] = []

    def _hold(match: re.Match[str]) -> str:
        slots.append(match.group(1))
        return f"\ufdd0{len(slots) - 1}\ufdd1"

    protected = re.sub(r"`([^`\n]+)`", _hold, text)
    html = _coach_pretty_body(protected) if pretty else _coach_html_body(protected)

    def _restore(match: re.Match[str]) -> str:
        return f"<code>{esc(slots[int(match.group(1))])}</code>"

    html = _CODE_SLOT.sub(_restore, html)
    return ensure_safe_html(html, text)


def render_coach_message(
    text: str,
    *,
    pretty: bool,
    images: bool = True,
) -> list[Segment]:
    """Split a coach reply into text HTML and optional table photos."""
    raw = sanitize_coach_user_text(str(text or ""))
    if not raw:
        return []
    segments: list[Segment] = []
    for kind, payload in _parse_blocks(raw):
        if kind == "prose":
            html = _format_prose(str(payload), pretty=pretty)
            plain = html_to_plain(html) or sanitize_coach_user_text(str(payload))
            segments.append(TextSegment(html, plain))
        elif kind == "fence":
            body = str(payload).strip("\n")
            html = f"<pre>{esc(body)}</pre>" if body else ""
            if html:
                segments.append(TextSegment(html, body))
        elif kind == "table":
            segments.append(_render_table(payload, images=images))  # type: ignore[arg-type]
    return _coalesce(segments)


def _coalesce(segments: list[Segment]) -> list[Segment]:
    out: list[Segment] = []
    for seg in segments:
        if (
            isinstance(seg, TextSegment)
            and out
            and isinstance(out[-1], TextSegment)
        ):
            prev = out[-1]
            prev.html = f"{prev.html}\n\n{seg.html}".strip() if prev.html else seg.html
            prev.plain = f"{prev.plain}\n\n{seg.plain}".strip() if prev.plain else seg.plain
        elif isinstance(seg, TextSegment) and not seg.html.strip():
            continue
        else:
            out.append(seg)
    return out


def render_plain_html(text: str, *, pretty: bool) -> str:
    """Table-aware HTML with no photos (digests, coach_html / coach_pretty_html)."""
    parts: list[str] = []
    for seg in render_coach_message(text, pretty=pretty, images=False):
        if isinstance(seg, TextSegment) and seg.html:
            parts.append(seg.html)
        elif isinstance(seg, PhotoSegment) and seg.alt_html:
            parts.append(seg.alt_html)
    return "\n\n".join(parts).strip()


def append_text(segments: list[Segment], html: str, plain: str) -> None:
    html = (html or "").strip()
    if not html:
        return
    plain = plain if plain is not None else html_to_plain(html)
    if segments and isinstance(segments[-1], TextSegment):
        prev = segments[-1]
        prev.html = f"{prev.html}\n\n{html}" if prev.html else html
        prev.plain = f"{prev.plain}\n\n{plain}" if prev.plain else plain
    else:
        segments.append(TextSegment(html, plain))


def prepend_text(segments: list[Segment], html: str, plain: str) -> None:
    html = (html or "").strip()
    if not html:
        return
    plain = plain if plain is not None else html_to_plain(html)
    for seg in segments:
        if isinstance(seg, TextSegment):
            seg.html = f"{html}\n\n{seg.html}" if seg.html else html
            seg.plain = f"{plain}\n\n{seg.plain}" if seg.plain else plain
            return
    segments.insert(0, TextSegment(html, plain))


def expand_outbound(
    segments: list[Segment],
    *,
    limit: int = _TELEGRAM_MESSAGE_LIMIT,
) -> list[Segment]:
    """Chunk text under the Telegram limit. A photo stays one piece."""
    from app.services.telegram_safe import chunk_telegram_text

    out: list[Segment] = []
    for seg in segments:
        if isinstance(seg, PhotoSegment):
            out.append(seg)
            continue
        chunks = chunk_telegram_text(seg.html, limit=limit)
        if not chunks and seg.html:
            chunks = [seg.html[:limit]]
        for chunk in chunks:
            out.append(TextSegment(chunk, html_to_plain(chunk)))
    return out
