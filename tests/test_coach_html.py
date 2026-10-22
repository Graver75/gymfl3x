"""Coach HTML must not emit crossed Telegram tags."""

from app.ui_copy import coach_html, coach_plain


def test_crossed_markdown_no_mismatched_italic_bold():
    # Classic fail: italic span crosses a bold span → expected </i>, found </b>
    raw = "*foo **bar* baz** and more"
    out = coach_html(raw)
    # Must not produce crossed nesting
    assert not (out.count("<i>") and "</b>" in out[out.find("<i>") : out.find("</i>") + 1] if "</i>" in out else False)
    # Safer: after any <i>, the next close tag should be </i> if we opened i inside b... 
    # Just assert Telegram-style stack never sees </b> while i is open.
    stack: list[str] = []
    i = 0
    while i < len(out):
        if out.startswith("<b>", i):
            stack.append("b")
            i += 3
        elif out.startswith("<i>", i):
            stack.append("i")
            i += 3
        elif out.startswith("</b>", i):
            assert stack and stack[-1] == "b", out
            stack.pop()
            i += 4
        elif out.startswith("</i>", i):
            assert stack and stack[-1] == "i", out
            stack.pop()
            i += 4
        else:
            i += 1
    assert stack == []


def test_coach_plain_strips_tags():
    assert "<b>" not in coach_plain("<b>hi</b> **x**")
    assert "hi" in coach_plain("<b>hi</b>")
