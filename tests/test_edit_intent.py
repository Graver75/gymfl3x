"""Edit vs advice intent — advice must not resurrect old program builds."""

from app.services.agent.loop import _edit_intent


def test_advice_questions_are_not_edits():
    assert not _edit_intent("как тебе такая программа на день ног?")
    assert not _edit_intent("что думаешь про присед + жим платформы?")
    assert not _edit_intent("норм день спины?")
    assert not _edit_intent("сегодня что треним")


def test_edit_questions_detected():
    assert _edit_intent("убери хаммер плечи из дня спины")
    assert _edit_intent("добавь махи гантелями")
    assert _edit_intent("составь программу фуллбади")
    assert _edit_intent("создай новую программу на 3 дня")
    assert _edit_intent("замени жим на хаммер")
