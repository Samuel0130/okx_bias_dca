"""MNQ H2/L2 + range/wedge scalp, ported from the Pine v6 overlay.

Replay is strictly on confirmed bars. Crypto is 24h, so there is no RTH filter.
Signals are attributed to the last bar in the series.
"""
from __future__ import annotations

from dataclasses import dataclass


def _ema(values: list[float], length: int) -> list[float]:
    n = len(values)
    out = [0.0] * n
    if n == 0 or length <= 0:
        return out
    alpha = 2.0 / (length + 1)
    seed_n = min(length, n)
    seed = sum(values[:seed_n]) / seed_n
    for i in range(seed_n):
        out[i] = seed
    for i in range(seed_n, n):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def _rma(values: list[float], length: int) -> list[float]:
    n = len(values)
    out = [0.0] * n
    if n == 0 or length <= 0:
        return out
    seed_n = min(length, n)
    seed = sum(values[:seed_n]) / seed_n
    for i in range(seed_n):
        out[i] = seed
    alpha = 1.0 / length
    for i in range(seed_n, n):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def _true_range(h: list[float], l: list[float], c: list[float]) -> list[float]:
    out = [h[0] - l[0]]
    for i in range(1, len(c)):
        out.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    return out


def _atr(h: list[float], l: list[float], c: list[float], length: int) -> list[float]:
    return _rma(_true_range(h, l, c), length)


def _window_max(values: list[float], end: int, lookback: int) -> float:
    start = max(0, end - lookback + 1)
    return max(values[start : end + 1])


def _window_min(values: list[float], end: int, lookback: int) -> float:
    start = max(0, end - lookback + 1)
    return min(values[start : end + 1])


def _sum_bool(flags: list[bool], end: int, lookback: int) -> float:
    start = max(0, end - lookback + 1)
    return float(sum(1 for i in range(start, end + 1) if flags[i]))


@dataclass(frozen=True)
class StructureParams:
    ema_length: int = 20
    ema_slope_bars: int = 3
    atr_length: int = 14
    max_pullback_bars: int = 12
    invalid_atr_distance: float = 0.5
    trend_strength_bars: int = 8
    trend_bar_ratio: float = 0.625
    narrow_channel_atr: float = 0.35
    breakout_lookback: int = 10
    range_lookback: int = 24
    range_flat_bars: int = 6
    range_flat_atr: float = 0.20
    range_min_width_atr: float = 1.5
    range_max_width_atr: float = 5.0
    range_touch_atr: float = 0.15
    range_stop_atr: float = 0.75
    range_reversal_close: float = 0.60
    range_cooldown: int = 8
    pivot_left: int = 3
    pivot_right: int = 2
    wedge_distance_tolerance: float = 0.60
    wedge_min_spacing: int = 3
    wedge_max_spacing: int = 30
    wide_channel_lookback: int = 30
    wide_channel_min_span_atr: float = 3.0
    wide_slope_min_atr: float = 0.08
    wide_slope_max_atr: float = 1.25
    wedge_stop_atr: float = 0.80
    wedge_cooldown: int = 10


@dataclass(frozen=True)
class StructureSignal:
    kind: str
    direction: str
    entry: float
    stop: float
    target: float
    reason: str


def min_bars(params: StructureParams | None = None) -> int:
    p = params or StructureParams()
    return max(
        p.ema_length,
        p.atr_length,
        p.trend_strength_bars,
        p.range_lookback + 2,
        p.wide_channel_lookback,
        p.pivot_left + p.pivot_right + 8,
        40,
    )


def scan_last_bar(
    o: list[float],
    h: list[float],
    l: list[float],
    c: list[float],
    *,
    tick: float,
    enable_h2l2: bool,
    enable_scalp: bool,
    params: StructureParams | None = None,
) -> list[StructureSignal]:
    """Return signals that fire on the last confirmed bar."""
    p = params or StructureParams()
    n = len(c)
    if n < min_bars(p) or tick <= 0:
        return []
    ema = _ema(c, p.ema_length)
    atr = _atr(h, l, c, p.atr_length)
    bull_bar = [c[i] > o[i] for i in range(n)]
    bear_bar = [c[i] < o[i] for i in range(n)]

    bull_active = False
    bear_active = False
    bull_attempts = 0
    bear_attempts = 0
    bull_age = 0
    bear_age = 0
    strong_bull_prev = False
    strong_bear_prev = False

    prev_high2: float | None = None
    prev_high1: float | None = None
    prev_high_bar2: int | None = None
    prev_high_bar1: int | None = None
    prev_low2: float | None = None
    prev_low1: float | None = None
    prev_low_bar2: int | None = None
    prev_low_bar1: int | None = None
    last_wedge_short: int | None = None
    last_wedge_long: int | None = None
    last_range_long: int | None = None
    last_range_short: int | None = None

    last_signals: list[StructureSignal] = []

    def cooldown_ok(last: int | None, bar: int, wait: int) -> bool:
        return last is None or bar - last >= wait

    for i in range(n):
        if atr[i] <= 0:
            continue
        last_bar = i == n - 1
        slope_i = i - p.ema_slope_bars
        bull_trend = c[i] > ema[i] and slope_i >= 0 and ema[i] > ema[slope_i]
        bear_trend = c[i] < ema[i] and slope_i >= 0 and ema[i] < ema[slope_i]
        bull_pct = _sum_bool(bull_bar, i, p.trend_strength_bars) / p.trend_strength_bars
        bear_pct = _sum_bool(bear_bar, i, p.trend_strength_bars) / p.trend_strength_bars
        prev_high = _window_max(h, i - 1, p.breakout_lookback) if i >= 1 else h[i]
        prev_low = _window_min(l, i - 1, p.breakout_lookback) if i >= 1 else l[i]
        trend_low = _window_min(l, i, p.trend_strength_bars)
        trend_high = _window_max(h, i, p.trend_strength_bars)
        bar_range = max(h[i] - l[i], tick)
        body_ratio = abs(c[i] - o[i]) / bar_range
        close_pos = (c[i] - l[i]) / bar_range
        bull_breakout = c[i] > prev_high and c[i] > o[i] and body_ratio >= 0.50
        bear_breakout = c[i] < prev_low and c[i] < o[i] and body_ratio >= 0.50
        bull_narrow = (
            bull_trend
            and bull_pct >= p.trend_bar_ratio
            and trend_low > ema[i] - atr[i] * p.narrow_channel_atr
        )
        bear_narrow = (
            bear_trend
            and bear_pct >= p.trend_bar_ratio
            and trend_high < ema[i] + atr[i] * p.narrow_channel_atr
        )
        strong_bull = bull_trend and (bull_breakout or bull_narrow or bull_pct >= p.trend_bar_ratio)
        strong_bear = bear_trend and (bear_breakout or bear_narrow or bear_pct >= p.trend_bar_ratio)
        three_bear = i >= 2 and all(c[j] < o[j] for j in (i, i - 1, i - 2))
        three_bull = i >= 2 and all(c[j] > o[j] for j in (i, i - 1, i - 2))

        if enable_h2l2 and i >= 2:
            new_bull_pb = strong_bull_prev and c[i] < c[i - 1] and l[i] < l[i - 1]
            new_bear_pb = strong_bear_prev and c[i] > c[i - 1] and h[i] > h[i - 1]
            bull_attempt = h[i] > h[i - 1] and h[i - 1] <= h[i - 2]
            bear_attempt = l[i] < l[i - 1] and l[i - 1] >= l[i - 2]
            if (not bull_active) and new_bull_pb:
                bull_active, bull_attempts, bull_age = True, 0, 0
                bear_active, bear_attempts, bear_age = False, 0, 0
            if (not bear_active) and new_bear_pb:
                bear_active, bear_attempts, bear_age = True, 0, 0
                bull_active, bull_attempts, bull_age = False, 0, 0
            if bull_active:
                bull_age += 1
                invalid = (
                    bull_age > p.max_pullback_bars
                    or c[i] < ema[i] - atr[i] * p.invalid_atr_distance
                    or three_bear
                )
                if invalid:
                    bull_active, bull_attempts, bull_age = False, 0, 0
                elif bull_attempt:
                    bull_attempts += 1
                    if bull_attempts == 2:
                        if c[i] > o[i] and last_bar:
                            entry = h[i] + tick
                            stop = l[i] - tick
                            risk = max(entry - stop, tick)
                            last_signals.append(
                                StructureSignal(
                                    kind="h2",
                                    direction="long",
                                    entry=entry,
                                    stop=stop,
                                    target=entry + risk,
                                    reason="H2 两段回调完成，阳线确认",
                                )
                            )
                        bull_active, bull_attempts, bull_age = False, 0, 0
            if bear_active:
                bear_age += 1
                invalid = (
                    bear_age > p.max_pullback_bars
                    or c[i] > ema[i] + atr[i] * p.invalid_atr_distance
                    or three_bull
                )
                if invalid:
                    bear_active, bear_attempts, bear_age = False, 0, 0
                elif bear_attempt:
                    bear_attempts += 1
                    if bear_attempts == 2:
                        if c[i] < o[i] and last_bar:
                            entry = l[i] - tick
                            stop = h[i] + tick
                            risk = max(stop - entry, tick)
                            last_signals.append(
                                StructureSignal(
                                    kind="l2",
                                    direction="short",
                                    entry=entry,
                                    stop=stop,
                                    target=entry - risk,
                                    reason="L2 两段反弹完成，阴线确认",
                                )
                            )
                        bear_active, bear_attempts, bear_age = False, 0, 0

        if enable_scalp and i >= p.range_lookback + 1:
            range_high = _window_max(h, i - 1, p.range_lookback)
            range_low = _window_min(l, i - 1, p.range_lookback)
            width = range_high - range_low
            flat_i = i - p.range_flat_bars
            ema_flat = flat_i >= 0 and abs(ema[i] - ema[flat_i]) <= atr[i] * p.range_flat_atr
            valid_w = (
                width >= atr[i] * p.range_min_width_atr
                and width <= atr[i] * p.range_max_width_atr
            )
            range_bg = ema_flat and valid_w and not strong_bull and not strong_bear
            long_touch = range_bg and l[i] <= range_low + atr[i] * p.range_touch_atr
            short_touch = range_bg and h[i] >= range_high - atr[i] * p.range_touch_atr
            bull_rev = c[i] > o[i] and close_pos >= p.range_reversal_close
            bear_rev = c[i] < o[i] and close_pos <= 1.0 - p.range_reversal_close
            if long_touch and bull_rev and cooldown_ok(last_range_long, i, p.range_cooldown):
                last_range_long = i
                if last_bar:
                    risk = max(atr[i] * p.range_stop_atr, tick * 4)
                    last_signals.append(
                        StructureSignal(
                            kind="range_long",
                            direction="long",
                            entry=range_low,
                            stop=range_low - risk,
                            target=range_low + risk,
                            reason="震荡区间低位反转K确认",
                        )
                    )
            if short_touch and bear_rev and cooldown_ok(last_range_short, i, p.range_cooldown):
                last_range_short = i
                if last_bar:
                    risk = max(atr[i] * p.range_stop_atr, tick * 4)
                    last_signals.append(
                        StructureSignal(
                            kind="range_short",
                            direction="short",
                            entry=range_high,
                            stop=range_high + risk,
                            target=range_high - risk,
                            reason="震荡区间高位反转K确认",
                        )
                    )

            pl, pr = p.pivot_left, p.pivot_right
            pivot_i = i - pr

            def _wide_at(idx: int) -> tuple[bool, bool]:
                if idx < p.ema_slope_bars or idx < 0 or atr[idx] <= 0:
                    return False, False
                sidx = idx - p.ema_slope_bars
                span_i = _window_max(h, idx, p.wide_channel_lookback) - _window_min(
                    l, idx, p.wide_channel_lookback
                )
                slope = abs(ema[idx] - ema[sidx]) / atr[idx]
                if not (p.wide_slope_min_atr <= slope <= p.wide_slope_max_atr):
                    return False, False
                if span_i < atr[idx] * p.wide_channel_min_span_atr:
                    return False, False
                return ema[idx] > ema[sidx], ema[idx] < ema[sidx]

            wide_up, wide_down = _wide_at(pivot_i if pivot_i >= 0 else i)
            if pivot_i - pl >= 0:
                left_h = h[pivot_i - pl : pivot_i]
                right_h = h[pivot_i + 1 : pivot_i + pr + 1]
                left_l = l[pivot_i - pl : pivot_i]
                right_l = l[pivot_i + 1 : pivot_i + pr + 1]
                is_pivot_high = left_h and right_h and h[pivot_i] >= max(left_h) and h[pivot_i] >= max(right_h)
                is_pivot_low = left_l and right_l and l[pivot_i] <= min(left_l) and l[pivot_i] <= min(right_l)
                if is_pivot_high:
                    if (
                        prev_high2 is not None
                        and prev_high1 is not None
                        and prev_high_bar2 is not None
                        and prev_high_bar1 is not None
                    ):
                        d1 = prev_high1 - prev_high2
                        d2 = h[pivot_i] - prev_high1
                        ratio = d2 / d1 if d1 > 0 else None
                        sp1 = prev_high_bar1 - prev_high_bar2
                        sp2 = pivot_i - prev_high_bar1
                        rising = prev_high2 < prev_high1 < h[pivot_i]
                        similar = (
                            d1 > 0
                            and d2 > 0
                            and ratio is not None
                            and 1.0 - p.wedge_distance_tolerance
                            <= ratio
                            <= 1.0 + p.wedge_distance_tolerance
                        )
                        spacing_ok = (
                            p.wedge_min_spacing <= sp1 <= p.wedge_max_spacing
                            and p.wedge_min_spacing <= sp2 <= p.wedge_max_spacing
                        )
                        cd = cooldown_ok(last_wedge_short, pivot_i, p.wedge_cooldown)
                        if wide_up and rising and similar and spacing_ok and cd:
                            last_wedge_short = pivot_i
                            if last_bar:
                                risk = max(atr[pivot_i] * p.wedge_stop_atr, tick * 4)
                                last_signals.append(
                                    StructureSignal(
                                        kind="wedge_short",
                                        direction="short",
                                        entry=h[pivot_i],
                                        stop=h[pivot_i] + risk,
                                        target=h[pivot_i] - risk,
                                        reason="宽通道三推高点确认做空",
                                    )
                                )
                    prev_high2, prev_high_bar2 = prev_high1, prev_high_bar1
                    prev_high1, prev_high_bar1 = h[pivot_i], pivot_i
                if is_pivot_low:
                    if (
                        prev_low2 is not None
                        and prev_low1 is not None
                        and prev_low_bar2 is not None
                        and prev_low_bar1 is not None
                    ):
                        d1 = prev_low2 - prev_low1
                        d2 = prev_low1 - l[pivot_i]
                        ratio = d2 / d1 if d1 > 0 else None
                        sp1 = prev_low_bar1 - prev_low_bar2
                        sp2 = pivot_i - prev_low_bar1
                        falling = prev_low2 > prev_low1 > l[pivot_i]
                        similar = (
                            d1 > 0
                            and d2 > 0
                            and ratio is not None
                            and 1.0 - p.wedge_distance_tolerance
                            <= ratio
                            <= 1.0 + p.wedge_distance_tolerance
                        )
                        spacing_ok = (
                            p.wedge_min_spacing <= sp1 <= p.wedge_max_spacing
                            and p.wedge_min_spacing <= sp2 <= p.wedge_max_spacing
                        )
                        cd = cooldown_ok(last_wedge_long, pivot_i, p.wedge_cooldown)
                        if wide_down and falling and similar and spacing_ok and cd:
                            last_wedge_long = pivot_i
                            if last_bar:
                                risk = max(atr[pivot_i] * p.wedge_stop_atr, tick * 4)
                                last_signals.append(
                                    StructureSignal(
                                        kind="wedge_long",
                                        direction="long",
                                        entry=l[pivot_i],
                                        stop=l[pivot_i] - risk,
                                        target=l[pivot_i] + risk,
                                        reason="宽通道三推低点确认做多",
                                    )
                                )
                    prev_low2, prev_low_bar2 = prev_low1, prev_low_bar1
                    prev_low1, prev_low_bar1 = l[pivot_i], pivot_i

        strong_bull_prev = strong_bull
        strong_bear_prev = strong_bear

    return last_signals


def confirmed_ohlc(rows: list) -> tuple[list[float], list[float], list[float], list[float]]:
    """OKX candles are newest-first: [ts, o, h, l, c, ..., confirm]. Skip unconfirmed."""
    chronological = list(reversed(rows or []))
    o: list[float] = []
    h: list[float] = []
    l: list[float] = []
    c: list[float] = []
    for row in chronological:
        if not row or len(row) < 5:
            continue
        confirm = str(row[8]) if len(row) > 8 else "1"
        if confirm == "0":
            continue
        try:
            o.append(float(row[1]))
            h.append(float(row[2]))
            l.append(float(row[3]))
            c.append(float(row[4]))
        except (TypeError, ValueError):
            continue
    return o, h, l, c
