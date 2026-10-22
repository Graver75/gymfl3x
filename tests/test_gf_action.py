"""GF_ACTION parser tests."""

from app.services.agent.gf_action import parse_gf_actions


def test_parse_single_action():
    text = 'Привет!\nGF_ACTION: {"name": "get_profile", "args": {}}\nГотово.'
    clean, actions = parse_gf_actions(text)
    assert "Привет!" in clean
    assert "Готово." in clean
    assert "GF_ACTION" not in clean
    assert len(actions) == 1
    assert actions[0]["name"] == "get_profile"


def test_parse_flat_args():
    text = 'GF_ACTION: {"name": "add_day", "name_arg": "wrong", "args": {"name": "Грудь"}}'
    clean, actions = parse_gf_actions(text)
    assert clean == ""
    assert actions[0]["args"]["name"] == "Грудь"


def test_parse_multiple():
    text = (
        'GF_ACTION: {"name": "open_draft", "args": {"new_program_name": "Solo"}}\n'
        'GF_ACTION: {"name": "add_day", "args": {"name": "Ноги"}}\n'
        "Готово."
    )
    clean, actions = parse_gf_actions(text)
    assert clean == "Готово."
    assert [a["name"] for a in actions] == ["open_draft", "add_day"]


def test_invalid_json_skipped():
    clean, actions = parse_gf_actions("GF_ACTION: not-json\nОк")
    assert clean == "Ок"
    assert actions == []
