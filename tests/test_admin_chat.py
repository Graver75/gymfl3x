"""Admin AI chat: tools registry, presets, keyboards, followup merge, drafts."""

from __future__ import annotations

from app import ui_copy as ui
from app.keyboards import main_menu
from app.services.agent.admin_chat_kb import (
    ADMIN_CHAT_PRESETS,
    FOLLOWUP_MAX,
    admin_chat_home_kb,
    admin_chat_reply_kb,
    heuristic_admin_buttons,
    merge_admin_followups,
    panel_from_tools,
    preset_question,
)
from app.services.agent.admin_ops import MUTATING_ACTIONS
from app.services.agent.admin_tools import ADMIN_TOOL_NAMES, ADMIN_TOOLS
from app.services.agent.tools import _filtered_tools, tool_progress_label
from app.services.program_proposal import cancel_proposal_id, force_close_proposal


def test_admin_tools_registered_and_filtered():
    assert len(ADMIN_TOOLS) >= 20
    assert "admin_overview" in ADMIN_TOOL_NAMES
    assert "admin_force_vote" in ADMIN_TOOL_NAMES
    assert "admin_get_session" in ADMIN_TOOL_NAMES
    assert "admin_ping_voters" in ADMIN_TOOL_NAMES
    assert "admin_edit_program" in ADMIN_TOOL_NAMES
    assert "admin_list_errors" in ADMIN_TOOL_NAMES
    assert "admin_get_error" in ADMIN_TOOL_NAMES
    assert "admin_quota_status" in ADMIN_TOOL_NAMES
    assert "admin_set_quota_limit" in ADMIN_TOOL_NAMES
    assert "admin_grant_quota_pack" in ADMIN_TOOL_NAMES
    filtered = _filtered_tools(ADMIN_TOOL_NAMES)
    names = {t.name for t in filtered}
    assert names == set(ADMIN_TOOL_NAMES)
    assert tool_progress_label("admin_overview") == "сводка"
    assert tool_progress_label("admin_get_session") == "открываю сессию"
    assert tool_progress_label("admin_list_errors") == "ошибки бота"


def test_admin_presets_and_home_kb():
    assert preset_question("overview")
    assert preset_question("votes")
    assert preset_question("errors")
    assert preset_question("nope") is None
    kb = admin_chat_home_kb()
    data = [b.callback_data for r in kb.inline_keyboard for b in r]
    assert "adm:achat:q:overview" in data
    assert "adm:achat:q:errors" in data
    assert "adm:achat:find" in data
    assert "adm:achat:clear" in data
    assert "adm:home" in data
    for slug in ADMIN_CHAT_PRESETS:
        assert f"adm:achat:q:{slug}" in data


def test_superadmin_reply_menu_has_admin_chat():
    class _U:
        is_admin = True
        is_program_admin = False

    labels = [b.text for row in main_menu(user=_U()).keyboard for b in row]
    assert ui.BTN_ADMIN in labels
    assert ui.BTN_ADM_CHAT_MENU in labels

    class _P:
        is_admin = False
        is_program_admin = True

    labels_p = [b.text for row in main_menu(user=_P()).keyboard for b in row]
    assert ui.BTN_SETTINGS in labels_p
    assert ui.BTN_ADM_CHAT_MENU not in labels_p


def test_admin_reply_kb_merges_quick_sticky_and_draft():
    from aiogram.types import InlineKeyboardButton

    quick = [
        [InlineKeyboardButton(text="A", callback_data="ag:qb:1")],
        [InlineKeyboardButton(text="B", callback_data="ag:qb:2")],
        [InlineKeyboardButton(text="C", callback_data="ag:qb:3")],
    ]
    kb = admin_chat_reply_kb(
        quick, panel="sessions", op_draft_id=42, op_summary="Форс #7"
    )
    flat = [b.callback_data for r in kb.inline_keyboard for b in r]
    assert "ag:qb:1" in flat
    assert "adm:op:ok:42" in flat
    assert "adm:op:no:42" in flat
    assert "adm:achat:q:sessions" in flat
    assert "adm:achat:clear" in flat


def test_merge_followups_tool_first_limit():
    tools = [{"t": f"T{i}", "q": f"q{i}"} for i in range(5)]
    model = [{"t": "M", "q": "q0"}, {"t": "M2", "q": "qm"}]
    merged = merge_admin_followups(
        tool_followups=tools, model_btns=model, heuristic=[{"t": "H", "q": "qh"}]
    )
    assert merged[0]["q"] == "q0"
    assert any(b["q"] == "qm" for b in merged)
    assert len(merged) <= FOLLOWUP_MAX


def test_panel_from_tools():
    assert (
        panel_from_tools([{"name": "admin_active_sessions", "ok": True}]) == "sessions"
    )
    assert panel_from_tools([{"name": "admin_list_proposals", "ok": True}]) == "votes"
    assert panel_from_tools([{"name": "admin_list_errors", "ok": True}]) == "errors"
    assert panel_from_tools(None, explicit="user") == "user"


def test_heuristic_admin_buttons_votes():
    btns = heuristic_admin_buttons(
        reply_text="Открыто голосование #12, ждут трое",
        question="покажи голосования",
    )
    assert any("голоснул" in b["t"].lower() or "пинг" in b["t"].lower() for b in btns)
    assert len(btns) <= FOLLOWUP_MAX


def test_mutating_actions_and_helpers_exported():
    assert "force_vote" in MUTATING_ACTIONS
    assert "move_member" in MUTATING_ACTIONS
    assert "program_access" in MUTATING_ACTIONS
    assert "set_active_program" in MUTATING_ACTIONS
    assert "admin_set_program_access" in ADMIN_TOOL_NAMES
    assert "admin_set_active_program" in ADMIN_TOOL_NAMES
    assert callable(force_close_proposal)
    assert callable(cancel_proposal_id)
