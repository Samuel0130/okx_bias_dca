from app.strategy.mnq_structure import (
    confirmed_ohlc,
    pick_structure_signal,
    resolve_structure_action,
    scan_last_bar,
    suggested_structure_stop,
)


def _up_bar(px: float, step: float = 0.8) -> tuple[float, float, float, float, float]:
    open_ = px
    close = px + step
    return open_, close + 0.05, open_ - 0.04, close, close


def _down_bar(px: float, step: float = 0.6) -> tuple[float, float, float, float, float]:
    open_ = px
    close = px - step
    return open_, open_ + 0.04, close - 0.05, close, close


def _append(o, h, l, c, bar) -> float:
    o.append(bar[0])
    h.append(bar[1])
    l.append(bar[2])
    c.append(bar[3])
    return bar[4]


def _h2_series() -> tuple[list[float], list[float], list[float], list[float]]:
    o, h, l, c = [], [], [], []
    px = 100.0
    for _ in range(50):
        px = _append(o, h, l, c, _up_bar(px, 0.7))
    prev_low = l[-1]
    pull_open = px
    o.append(pull_open)
    h.append(pull_open)
    l.append(prev_low - 0.35)
    c.append(pull_open - 0.40)
    h1_open = c[-1]
    o.append(h1_open)
    h.append(h1_open + 0.55)
    l.append(h1_open - 0.08)
    c.append(h1_open + 0.45)
    pause_open = c[-1]
    o.append(pause_open)
    h.append(pause_open + 0.02)
    l.append(pause_open - 0.18)
    c.append(pause_open - 0.05)
    h2_open = c[-1]
    o.append(h2_open)
    h.append(h2_open + 0.60)
    l.append(h2_open - 0.08)
    c.append(h2_open + 0.48)
    return o, h, l, c


def _l2_series() -> tuple[list[float], list[float], list[float], list[float]]:
    o, h, l, c = [], [], [], []
    px = 140.0
    for _ in range(50):
        px = _append(o, h, l, c, _down_bar(px, 0.7))
    prev_high = h[-1]
    rally_open = px
    o.append(rally_open)
    h.append(prev_high + 0.35)
    l.append(rally_open)
    c.append(rally_open + 0.40)
    l1_open = c[-1]
    o.append(l1_open)
    h.append(l1_open + 0.08)
    l.append(l1_open - 0.55)
    c.append(l1_open - 0.45)
    pause_open = c[-1]
    o.append(pause_open)
    h.append(pause_open + 0.18)
    l.append(pause_open - 0.02)
    c.append(pause_open + 0.05)
    l2_open = c[-1]
    o.append(l2_open)
    h.append(l2_open + 0.08)
    l.append(l2_open - 0.60)
    c.append(l2_open - 0.48)
    return o, h, l, c


def test_confirmed_ohlc_skips_unclosed_and_reverses():
    rows = [
        ["3", "10", "11", "9", "10.5", "0", "0", "0", "0"],
        ["2", "9", "10", "8", "9.5", "0", "0", "0", "1"],
        ["1", "8", "9", "7", "8.5", "0", "0", "0", "1"],
    ]
    o, h, l, c = confirmed_ohlc(rows)
    assert c == [8.5, 9.5]
    assert o == [8.0, 9.0]
    assert h == [9.0, 10.0]
    assert l == [7.0, 8.0]


def test_short_history_returns_no_signal():
    o = h = l = c = [1.0, 1.1, 1.2]
    assert scan_last_bar(o, h, l, c, tick=0.01, enable_h2l2=True, enable_scalp=False) == []


def test_h2_fires_on_second_bull_attempt():
    o, h, l, c = _h2_series()
    signals = scan_last_bar(o, h, l, c, tick=0.01, enable_h2l2=True, enable_scalp=False)
    sig = next(s for s in signals if s.kind == "h2")
    assert sig.direction == "long"
    assert sig.stop < sig.entry < sig.target
    assert pick_structure_signal(signals).kind == "h2"


def test_l2_fires_on_second_bear_attempt():
    o, h, l, c = _l2_series()
    signals = scan_last_bar(o, h, l, c, tick=0.01, enable_h2l2=True, enable_scalp=False)
    sig = next(s for s in signals if s.kind == "l2")
    assert sig.direction == "short"
    assert sig.target < sig.entry < sig.stop
    assert pick_structure_signal(signals).kind == "l2"


def test_h2l2_disabled_skips_h2():
    o, h, l, c = _h2_series()
    assert scan_last_bar(o, h, l, c, tick=0.01, enable_h2l2=False, enable_scalp=True) == []


def test_third_fail_long_on_second_counter_bar():
    o, h, l, c = [], [], [], []
    px = 100.0
    for _ in range(50):
        px = _append(o, h, l, c, _up_bar(px, 0.7))
    px = _append(o, h, l, c, _down_bar(px, 0.15))
    _append(o, h, l, c, _down_bar(px, 0.15))
    signals = scan_last_bar(
        o, h, l, c, tick=0.01, enable_h2l2=False, enable_scalp=False, enable_always=True
    )
    kinds = {s.kind for s in signals}
    assert "third_fail_long" in kinds
    sig = next(s for s in signals if s.kind == "third_fail_long")
    assert sig.direction == "long"
    assert sig.order_style == "market"
    assert sig.stop < sig.entry


def test_resolve_structure_action_reverse_flattens_first():
    assert resolve_structure_action(
        has_cycle=False, cycle_direction="long", has_position=False, signal_direction="short"
    ) == "create"
    assert resolve_structure_action(
        has_cycle=True, cycle_direction="short", has_position=True, signal_direction="short"
    ) == "skip"
    assert resolve_structure_action(
        has_cycle=True, cycle_direction="short", has_position=True, signal_direction="long"
    ) == "reverse_close"
    assert resolve_structure_action(
        has_cycle=True, cycle_direction="short", has_position=False, signal_direction="long"
    ) == "replace_watch"


def test_suggested_stop_tightens_after_three_counter_bars():
    o = [100.0, 99.6, 99.2, 98.8]
    h = [100.2, 99.7, 99.3, 98.9]
    l = [99.8, 99.4, 99.0, 98.5]
    c = [99.9, 99.5, 99.1, 98.6]
    new_stop = suggested_structure_stop(
        direction="long",
        current_stop=97.0,
        kind="h2",
        o=o,
        h=h,
        l=l,
        c=c,
        tick=0.01,
    )
    assert new_stop is not None
    assert new_stop == 98.5 - 0.01
    assert suggested_structure_stop(
        direction="long",
        current_stop=99.0,
        kind="h2",
        o=o,
        h=h,
        l=l,
        c=c,
        tick=0.01,
    ) is None
