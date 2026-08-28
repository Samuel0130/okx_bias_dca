from app.core.decimal_utils import D
from app.execution.fill_sync import resolve_fill_price_for_position


def test_resolve_fill_price_uses_mark_when_fill_deviates():
    payload = {
        "fillPx": "25.643",
        "fillMarkPx": "8.069",
    }
    px, adjusted = resolve_fill_price_for_position(payload)
    assert adjusted is True
    assert px == D("8.069")


def test_resolve_fill_price_keeps_fill_when_close_to_mark():
    payload = {
        "fillPx": "5.104",
        "fillMarkPx": "5.100",
    }
    px, adjusted = resolve_fill_price_for_position(payload)
    assert adjusted is False
    assert px == D("5.104")


def test_resolve_fill_price_falls_back_to_index():
    payload = {
        "fillPx": "25.643",
        "fillIdxPx": "7.335",
    }
    px, adjusted = resolve_fill_price_for_position(payload)
    assert adjusted is True
    assert px == D("7.335")
