"""program_review multi-crew summary must not report 0 chars when advice exists."""

from __future__ import annotations

from app.services.program_review import format_program_review_summary


def test_summary_single_crew():
    s = format_program_review_summary(
        {
            "ok": True,
            "fingerprint": "abcdef1234567890",
            "advice": "x" * 100,
            "alarm_level": 3,
        }
    )
    assert "100 симв" in s
    assert "abcdef123456" in s


def test_summary_multi_crew_uses_per_crew_advice():
    s = format_program_review_summary(
        {
            "ok": True,
            "fingerprint": None,
            "advice": None,
            "crews": [
                {"ok": True, "crew_id": 1, "advice": "a" * 50, "alarm_level": 3},
                {"ok": True, "crew_id": 2, "advice": "b" * 20, "alarm_level": 1},
                {"ok": False, "crew_id": 3, "error": "llm_empty"},
            ],
        }
    )
    assert "0 симв" not in s
    assert "c1:50симв" in s
    assert "c2:20симв" in s
    assert "c3:err" in s
    assert "3 тус" in s
