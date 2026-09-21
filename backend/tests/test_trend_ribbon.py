from app.strategy.trend_ribbon import (
    RibbonParams,
    ribbon_lock_stop,
    ribbon_params_from_overlay,
    scan_ribbon_last_bar,
)


def _ohlc_from_close(close: list[float]) -> tuple[list[float], list[float], list[float], list[float]]:
    high = [px * 1.001 for px in close]
    low = [px * 0.999 for px in close]
    return close[:], high, low, close


def test_ribbon_lock_stop_waits_for_one_r():
    assert ribbon_lock_stop(direction="long", entry=100, stop=98, market=101.9, mark=101.9) is None
    assert ribbon_lock_stop(direction="long", entry=100, stop=98, market=102, mark=101) == 102
    assert ribbon_lock_stop(direction="short", entry=100, stop=102, market=98, mark=99) == 98
    assert ribbon_lock_stop(direction="short", entry=100, stop=102, market=98.1, mark=98.1) is None


def test_ribbon_params_read_nested_overlay():
    params = ribbon_params_from_overlay({"ribbon": {"alma_len": 13, "dev_mult": 0.5}})
    assert params.alma_len == 13
    assert params.dev_mult == 0.5
    assert params.slope_min == RibbonParams().slope_min


def test_scan_ribbon_emits_only_on_last_bar_flip():
    close = [100.0] * 60
    close[-1] = 130.0
    o, h, l, c = _ohlc_from_close(close)
    h[-1] = 131.0
    l[-1] = 128.0
    signals = scan_ribbon_last_bar(o, h, l, c, tick=0.01)
    assert len(signals) == 1
    assert signals[0].kind == "ribbon_long"
    assert signals[0].direction == "long"
    assert signals[0].stop < signals[0].entry < signals[0].target

    close.append(131.0)
    o, h, l, c = _ohlc_from_close(close)
    assert scan_ribbon_last_bar(o, h, l, c, tick=0.01) == []


def test_scan_ribbon_bear_flip_on_last_bar():
    close = [80.0 + i * 0.8 for i in range(50)]
    for _ in range(4):
        close.append(close[-1] * 0.92)
    o, h, l, c = _ohlc_from_close(close)
    signals = scan_ribbon_last_bar(o, h, l, c, tick=0.01)
    assert len(signals) == 1
    assert signals[0].kind == "ribbon_short"
    assert signals[0].direction == "short"
    assert signals[0].target < signals[0].entry < signals[0].stop
