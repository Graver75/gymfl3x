"""Empty / length-cut retry policy and chat_group token cap."""

from app.services.llm_retry import (
    agent_max_tokens,
    is_length_cut,
    should_retry_empty_or_length,
)
from app.services.nn_client import request_coach_detailed
import inspect


def test_agent_max_tokens_chat_group():
    assert agent_max_tokens("chat_group") == 3072
    assert agent_max_tokens("chat") == 2048
    assert agent_max_tokens(None) == 2048


def test_retry_on_empty_choices():
    assert should_retry_empty_or_length(error="empty choices")
    assert should_retry_empty_or_length(
        status="error",
        error="empty choices",
        finish_reason="length",
        output_tokens=2048,
        max_tokens=2048,
    )


def test_retry_on_length_cut_without_content():
    assert is_length_cut("length", 2048, 2048)
    assert should_retry_empty_or_length(
        status="error",
        finish_reason="length",
        text="",
        tool_calls=None,
        output_tokens=2048,
        max_tokens=2048,
    )


def test_no_retry_when_tool_calls_or_text_present():
    assert not should_retry_empty_or_length(
        status="ok",
        finish_reason="length",
        text="hello",
        output_tokens=2048,
        max_tokens=2048,
    )
    assert not should_retry_empty_or_length(
        status="ok",
        finish_reason="stop",
        text="ok",
        tool_calls=[{"name": "x"}],
    )


def test_nn_client_includes_chat_group_in_3072_set():
    src = inspect.getsource(request_coach_detailed)
    assert '"chat_group"' in src
    # 3072 branch must list chat_group
    assert "chat_group" in src[src.find("tokens = 3072") - 400 : src.find("tokens = 3072") + 20]
