from types import SimpleNamespace

from app.services.machine_card import pick_ai_photo


def _ps(w: int, h: int) -> SimpleNamespace:
    return SimpleNamespace(width=w, height=h)


def test_picks_largest_within_limit() -> None:
    sizes = [_ps(90, 67), _ps(320, 240), _ps(800, 600), _ps(1280, 960)]
    assert pick_ai_photo(sizes) is sizes[2]


def test_portrait_uses_long_side() -> None:
    sizes = [_ps(240, 320), _ps(600, 800), _ps(960, 1280)]
    assert pick_ai_photo(sizes) is sizes[1]


def test_falls_back_to_smallest_when_all_large() -> None:
    sizes = [_ps(1280, 960), _ps(2560, 1920)]
    assert pick_ai_photo(sizes) is sizes[0]
