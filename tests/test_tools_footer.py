from app.services.agent.tools_footer import (
    format_agent_tools_footer,
    format_agent_tools_footer_plain,
)


def test_footer_empty():
    assert format_agent_tools_footer([]) == ""
    assert format_agent_tools_footer(None) == ""


def test_footer_counts_and_fail():
    html = format_agent_tools_footer(
        [
            {"name": "get_progress_summary", "ok": True},
            {"name": "get_exercise_history", "ok": True},
            {"name": "get_exercise_history", "ok": False},
            {"name": "get_exercise_history", "ok": True},
        ]
    )
    assert "<blockquote>" in html
    assert "<code>get_progress_summary</code>" in html
    assert "<code>get_exercise_history</code>×3" in html
    assert "✗" in html
    plain = format_agent_tools_footer_plain(
        [{"name": "get_program", "ok": True}]
    )
    assert "get_program" in plain
    assert "<" not in plain
