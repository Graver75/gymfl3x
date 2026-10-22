"""Tool schema converters."""

from app.services.agent.tools import (
    all_tools,
    gemini_function_declarations,
    openai_tools_schema,
    tools_text_catalog,
)


def test_openai_schema():
    tools = openai_tools_schema()
    assert tools
    assert tools[0]["type"] == "function"
    names = {t["function"]["name"] for t in tools}
    assert "get_profile" in names
    assert "submit_draft" in names
    assert "add_exercise" in names
    assert "set_superset" in names
    assert "clear_superset" in names


def test_gemini_decls():
    decls = gemini_function_declarations()
    assert decls[0]["name"]
    assert "parameters" in decls[0]


def test_text_catalog():
    text = tools_text_catalog()
    assert "GF_ACTION" in text
    assert "open_draft" in text


def test_registry_unique():
    names = [t.name for t in all_tools()]
    assert len(names) == len(set(names))
