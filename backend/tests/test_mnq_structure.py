from app.strategy.mnq_structure import confirmed_ohlc, scan_last_bar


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
    assert len(signals) == 1
    sig = signals[0]
    assert sig.kind == "h2"
    assert sig.direction == "long"
    assert sig.stop < sig.entry < sig.target


def test_l2_fires_on_second_bear_attempt():
    o, h, l, c = _l2_series()
    signals = scan_last_bar(o, h, l, c, tick=0.01, enable_h2l2=True, enable_scalp=False)
    assert len(signals) == 1
    sig = signals[0]
    assert sig.kind == "l2"
    assert sig.direction == "short"
    assert sig.target < sig.entry < sig.stop


def test_h2l2_disabled_skips_h2():
    o, h, l, c = _h2_series()
    assert scan_last_bar(o, h, l, c, tick=0.01, enable_h2l2=False, enable_scalp=True) == []
