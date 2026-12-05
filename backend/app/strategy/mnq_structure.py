"""结构策略扫描：手册顺势 / 逆势剥头皮 / Always-in。

回放只在已确认 K 线上进行。加密货币 24h，无纽约 RTH 过滤。
信号归属最后一根已确认 K。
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


def _run_len(flags: list[bool], end: int) -> int:
    n = 0
    for j in range(end, -1, -1):
        if flags[j]:
            n += 1
        else:
            break
    return n


def _target_1r(entry: float, stop: float, direction: str) -> float:
    risk = abs(entry - stop)
    if risk <= 0:
        return entry
    return entry - risk if direction == "short" else entry + risk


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
    impulse_lookback: int = 24
    fib_shallow: float = 0.295
    fib_deep: float = 0.382
    inv1_cooldown: int = 10
    trend_break_cooldown: int = 8


@dataclass(frozen=True)
class StructureSignal:
    kind: str
    direction: str
    entry: float
    stop: float
    target: float
    reason: str
    order_style: str = "market"


SIGNAL_PRIORITY = (
    "h2",
    "l2",
    "fail_fail_long",
    "fail_fail_short",
    "trend_break_long",
    "trend_break_short",
    "mid50_long",
    "mid50_short",
    "discount_long",
    "discount_short",
    "ema_fill_long",
    "ema_fill_short",
    "inv1_long",
    "inv1_short",
    "third_fail_long",
    "third_fail_short",
    "range_long",
    "range_short",
    "wedge_long",
    "wedge_short",
)


def pick_structure_signal(signals: list[StructureSignal]) -> StructureSignal | None:
    if not signals:
        return None
    rank = {kind: idx for idx, kind in enumerate(SIGNAL_PRIORITY)}
    return min(signals, key=lambda sig: rank.get(sig.kind, 99))


def resolve_structure_action(
    *,
    has_cycle: bool,
    cycle_direction: str,
    has_position: bool,
    signal_direction: str,
) -> str:
    """同一币：同向跳过；反向有仓先平；反向无仓撤挂单再开。"""
    if not has_cycle:
        return "create"
    same = (cycle_direction or "long").lower() == (signal_direction or "long").lower()
    if same:
        return "skip"
    if has_position:
        return "reverse_close"
    return "replace_watch"


def suggested_structure_stop(
    *,
    direction: str,
    current_stop: float,
    kind: str,
    o: list[float],
    h: list[float],
    l: list[float],
    c: list[float],
    tick: float,
) -> float | None:
    """持仓后按手册收紧止损：连续 3 根逆势 K，或剥头皮的突破 K+跟随 K。"""
    n = len(c)
    if n < 3 or tick <= 0:
        return None
    i = n - 1
    is_long = (direction or "long").lower() != "short"
    three_counter = all((c[j] < o[j] if is_long else c[j] > o[j]) for j in (i, i - 1, i - 2))
    scalp = kind.startswith("range") or kind.startswith("wedge")
    follow_break = False
    if scalp and n >= 3:
        brk, fol = i - 1, i
        if is_long:
            follow_break = c[brk] < o[brk] and c[fol] < o[fol] and c[brk] < min(o[brk - 1], c[brk - 1])
        else:
            follow_break = c[brk] > o[brk] and c[fol] > o[fol] and c[brk] > max(o[brk - 1], c[brk - 1])
    if not three_counter and not follow_break:
        return None
    if follow_break and not three_counter:
        extreme = l[i] if is_long else h[i]
    else:
        extreme = min(l[i], l[i - 1], l[i - 2]) if is_long else max(h[i], h[i - 1], h[i - 2])
    new_stop = extreme - tick if is_long else extreme + tick
    if is_long and new_stop > current_stop:
        return new_stop
    if (not is_long) and new_stop < current_stop:
        return new_stop
    return None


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


def _impulse_indices(
    h: list[float], l: list[float], i: int, lookback: int, *, bull: bool
) -> tuple[int, int]:
    start = max(0, i - lookback)
    if bull:
        hi = max(range(start, i + 1), key=lambda j: (h[j], j))
        lo = min(range(start, hi + 1), key=lambda j: (l[j], j))
        return lo, hi
    lo = min(range(start, i + 1), key=lambda j: (l[j], j))
    hi = max(range(start, lo + 1), key=lambda j: (h[j], j))
    return hi, lo


def _gap_price_in_zone(
    h: list[float],
    l: list[float],
    o: list[float],
    c: list[float],
    i: int,
    zone_lo: float,
    zone_hi: float,
    *,
    bull: bool,
) -> float | None:
    """优先影线缺口（未回补前一根实体），其次真缺口。"""
    found: list[tuple[int, float]] = []
    for j in range(max(1, i - 8), i + 1):
        prev_body_high = max(o[j - 1], c[j - 1])
        prev_body_low = min(o[j - 1], c[j - 1])
        if bull:
            wick = l[j] > prev_body_high
            true_gap = l[j] > h[j - 1]
            px = l[j]
        else:
            wick = h[j] < prev_body_low
            true_gap = h[j] < l[j - 1]
            px = h[j]
        if not (wick or true_gap):
            continue
        if zone_lo <= px <= zone_hi:
            found.append((0 if wick else 1, px))
    if not found:
        return None
    found.sort()
    return found[0][1]


def _sig(
    kind: str,
    direction: str,
    entry: float,
    stop: float,
    reason: str,
    order_style: str = "market",
) -> StructureSignal:
    return StructureSignal(
        kind=kind,
        direction=direction,
        entry=entry,
        stop=stop,
        target=_target_1r(entry, stop, direction),
        reason=reason,
        order_style=order_style,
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
    enable_always: bool = False,
    params: StructureParams | None = None,
    collect_series: bool = False,
) -> list[StructureSignal] | list[list[StructureSignal]]:
    """Return signals that fire on the last confirmed bar.

    ``collect_series`` is used by the offline research runner.  When enabled,
    the same state machine is walked once and a list of signals is returned
    for every bar, which avoids repeatedly rescanning an ever-growing prefix.
    The default remains the live-scan API (a flat list for the final bar).
    """
    p = params or StructureParams()
    n = len(c)
    if n < min_bars(p) or tick <= 0:
        return ([[] for _ in range(n)] if collect_series else [])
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
    bull_tries = 0
    bear_tries = 0
    bull_ema_done = False
    bear_ema_done = False
    last_inv1: int | None = None
    last_trend_break: int | None = None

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
    series_signals: list[list[StructureSignal]] | None = (
        [[] for _ in range(n)] if collect_series else None
    )

    def cooldown_ok(last: int | None, bar: int, wait: int) -> bool:
        return last is None or bar - last >= wait

    def wide_flags(idx: int) -> tuple[bool, bool]:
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

    for i in range(n):
        emitted_before = len(last_signals)
        if atr[i] <= 0:
            if series_signals is not None:
                series_signals[i] = []
            continue
        # Do not emit signals during the indicator warm-up portion when
        # collecting a historical series.  The ordinary live call only ever
        # evaluates its final (already warmed-up) bar.
        ready = i >= min_bars(p) - 1
        last_bar = i == n - 1 or (collect_series and ready)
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
        wide_up, wide_down = wide_flags(i)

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
                            last_signals.append(
                                _sig(
                                    "h2",
                                    "long",
                                    entry,
                                    stop,
                                    "H2 两段回调完成，阳线确认",
                                    "stop",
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
                            last_signals.append(
                                _sig(
                                    "l2",
                                    "short",
                                    entry,
                                    stop,
                                    "L2 两段反弹完成，阴线确认",
                                    "stop",
                                )
                            )
                        bear_active, bear_attempts, bear_age = False, 0, 0

        if enable_h2l2 and last_bar and i >= p.impulse_lookback:
            if wide_up and bull_trend and (not bull_narrow) and (not three_bear):
                lo_i, hi_i = _impulse_indices(h, l, i, p.impulse_lookback, bull=True)
                swing_lo, swing_hi = l[lo_i], h[hi_i]
                span = swing_hi - swing_lo
                if span > tick * 8:
                    fib295 = swing_hi - p.fib_shallow * span
                    fib382 = swing_hi - p.fib_deep * span
                    zone_lo, zone_hi = min(fib382, fib295), max(fib382, fib295)
                    if l[i] <= zone_hi and h[i] >= zone_lo:
                        gap_px = _gap_price_in_zone(h, l, o, c, i, zone_lo, zone_hi, bull=True)
                        if gap_px is not None:
                            entry = fib382 if abs(gap_px - fib382) <= abs(gap_px - fib295) else fib295
                            stop = swing_lo - tick
                            last_signals.append(
                                _sig(
                                    "discount_long",
                                    "long",
                                    entry,
                                    stop,
                                    "弱趋势回调，折扣区缺口限价",
                                    "limit",
                                )
                            )
            if wide_down and bear_trend and (not bear_narrow) and (not three_bull):
                hi_i, lo_i = _impulse_indices(h, l, i, p.impulse_lookback, bull=False)
                swing_hi, swing_lo = h[hi_i], l[lo_i]
                span = swing_hi - swing_lo
                if span > tick * 8:
                    fib295 = swing_lo + p.fib_shallow * span
                    fib382 = swing_lo + p.fib_deep * span
                    zone_lo, zone_hi = min(fib295, fib382), max(fib295, fib382)
                    if l[i] <= zone_hi and h[i] >= zone_lo:
                        gap_px = _gap_price_in_zone(h, l, o, c, i, zone_lo, zone_hi, bull=False)
                        if gap_px is not None:
                            entry = fib382 if abs(gap_px - fib382) <= abs(gap_px - fib295) else fib295
                            stop = swing_hi + tick
                            last_signals.append(
                                _sig(
                                    "discount_short",
                                    "short",
                                    entry,
                                    stop,
                                    "弱趋势回调，折扣区缺口限价",
                                    "limit",
                                )
                            )

            end = i
            while end >= 0 and not bull_bar[end]:
                end -= 1
            run = _run_len(bull_bar, end) if end >= 0 else 0
            if (
                strong_bull_prev
                and run >= 3
                and end >= 0
                and _run_len(bear_bar, i) < 3
                and i > end
            ):
                start = end - run + 1
                mid = (o[start] + c[end]) / 2.0
                if l[i] <= mid <= h[i]:
                    stop = l[start] - tick
                    last_signals.append(
                        _sig(
                            "mid50_long",
                            "long",
                            mid,
                            stop,
                            "强趋势推进段 50% 限价",
                            "limit",
                        )
                    )
            end = i
            while end >= 0 and not bear_bar[end]:
                end -= 1
            run = _run_len(bear_bar, end) if end >= 0 else 0
            if (
                strong_bear_prev
                and run >= 3
                and end >= 0
                and _run_len(bull_bar, i) < 3
                and i > end
            ):
                start = end - run + 1
                mid = (o[start] + c[end]) / 2.0
                if l[i] <= mid <= h[i]:
                    stop = h[start] + tick
                    last_signals.append(
                        _sig(
                            "mid50_short",
                            "short",
                            mid,
                            stop,
                            "强趋势推进段 50% 限价",
                            "limit",
                        )
                    )

            if i >= 3:
                key_hi = _window_max(h, i - 3, p.breakout_lookback)
                key_lo = _window_min(l, i - 3, p.breakout_lookback)
                b0, b1, b2 = i - 2, i - 1, i
                if (
                    min(o[b0], c[b0]) > key_hi
                    and c[b1] < key_hi
                    and min(o[b2], c[b2]) > key_hi
                ):
                    entry = h[b2] + tick
                    stop = min(l[b0], l[b1], l[b2]) - tick
                    last_signals.append(
                        _sig(
                            "fail_fail_long",
                            "long",
                            entry,
                            stop,
                            "突破-失败-再失败，第二次突破",
                            "stop",
                        )
                    )
                if (
                    max(o[b0], c[b0]) < key_lo
                    and c[b1] > key_lo
                    and max(o[b2], c[b2]) < key_lo
                ):
                    entry = l[b2] - tick
                    stop = max(h[b0], h[b1], h[b2]) + tick
                    last_signals.append(
                        _sig(
                            "fail_fail_short",
                            "short",
                            entry,
                            stop,
                            "突破-失败-再失败，第二次突破",
                            "stop",
                        )
                    )

        if enable_always:
            if strong_bull:
                if not strong_bull_prev:
                    bull_tries = 0
                    bull_ema_done = False
                if (not bull_ema_done) and l[i] <= ema[i] <= h[i]:
                    if last_bar:
                        stop = min(l[i], ema[i] - atr[i] * 0.75) - tick
                        last_signals.append(
                            _sig(
                                "ema_fill_long",
                                "long",
                                ema[i],
                                stop,
                                "强趋势首次回补 EMA20",
                                "limit",
                            )
                        )
                    bull_ema_done = True
                if (
                    _run_len(bear_bar, i) == 2
                    and i >= 1
                    and _run_len(bear_bar, i - 1) == 1
                    and bull_tries < 2
                ):
                    stop = l[i - 2] - tick
                    if last_bar and stop < c[i]:
                        last_signals.append(
                            _sig(
                                "third_fail_long",
                                "long",
                                c[i],
                                stop,
                                "第二根逆势 K 收盘反手，赌收不出第三根",
                                "market",
                            )
                        )
                    bull_tries += 1
                if last_bar and (not three_bear) and bull_bar[i] and body_ratio >= 0.50:
                    if cooldown_ok(last_inv1, i, p.inv1_cooldown):
                        stop = (l[i - 1] if i >= 1 and bull_bar[i - 1] else l[i]) - tick
                        last_signals.append(
                            _sig(
                                "inv1_long",
                                "long",
                                l[i],
                                stop,
                                "跟随 K 低点挂限价，等低 1",
                                "limit",
                            )
                        )
                        last_inv1 = i
                if (
                    last_bar
                    and bull_bar[i]
                    and close_pos >= 0.50
                    and (bull_breakout or bull_narrow)
                    and cooldown_ok(last_trend_break, i, p.trend_break_cooldown)
                ):
                    stop = (l[i - 1] if i >= 1 and bull_bar[i - 1] else l[i]) - tick
                    last_signals.append(
                        _sig(
                            "trend_break_long",
                            "long",
                            h[i] + tick,
                            stop,
                            "顺势突破，趋势 K 极值外 1 tick",
                            "stop",
                        )
                    )
                    last_trend_break = i
            else:
                bull_ema_done = False

            if strong_bear:
                if not strong_bear_prev:
                    bear_tries = 0
                    bear_ema_done = False
                if (not bear_ema_done) and l[i] <= ema[i] <= h[i]:
                    if last_bar:
                        stop = max(h[i], ema[i] + atr[i] * 0.75) + tick
                        last_signals.append(
                            _sig(
                                "ema_fill_short",
                                "short",
                                ema[i],
                                stop,
                                "强趋势首次回补 EMA20",
                                "limit",
                            )
                        )
                    bear_ema_done = True
                if (
                    _run_len(bull_bar, i) == 2
                    and i >= 1
                    and _run_len(bull_bar, i - 1) == 1
                    and bear_tries < 2
                ):
                    stop = h[i - 2] + tick
                    if last_bar and stop > c[i]:
                        last_signals.append(
                            _sig(
                                "third_fail_short",
                                "short",
                                c[i],
                                stop,
                                "第二根逆势 K 收盘反手，赌收不出第三根",
                                "market",
                            )
                        )
                    bear_tries += 1
                if last_bar and (not three_bull) and bear_bar[i] and body_ratio >= 0.50:
                    if cooldown_ok(last_inv1, i, p.inv1_cooldown):
                        stop = (h[i - 1] if i >= 1 and bear_bar[i - 1] else h[i]) + tick
                        last_signals.append(
                            _sig(
                                "inv1_short",
                                "short",
                                h[i],
                                stop,
                                "跟随 K 高点挂限价，等高 1",
                                "limit",
                            )
                        )
                        last_inv1 = i
                if (
                    last_bar
                    and bear_bar[i]
                    and close_pos <= 0.50
                    and (bear_breakout or bear_narrow)
                    and cooldown_ok(last_trend_break, i, p.trend_break_cooldown)
                ):
                    stop = (h[i - 1] if i >= 1 and bear_bar[i - 1] else h[i]) + tick
                    last_signals.append(
                        _sig(
                            "trend_break_short",
                            "short",
                            l[i] - tick,
                            stop,
                            "顺势突破，趋势 K 极值外 1 tick",
                            "stop",
                        )
                    )
                    last_trend_break = i
            else:
                bear_ema_done = False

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
            if long_touch and cooldown_ok(last_range_long, i, p.range_cooldown):
                last_range_long = i
                if last_bar:
                    risk = max(atr[i] * p.range_stop_atr, tick * 4)
                    last_signals.append(
                        _sig(
                            "range_long",
                            "long",
                            range_low,
                            range_low - risk,
                            "震荡区间前低挂多",
                            "limit",
                        )
                    )
            if short_touch and cooldown_ok(last_range_short, i, p.range_cooldown):
                last_range_short = i
                if last_bar:
                    risk = max(atr[i] * p.range_stop_atr, tick * 4)
                    last_signals.append(
                        _sig(
                            "range_short",
                            "short",
                            range_high,
                            range_high + risk,
                            "震荡区间前高挂空",
                            "limit",
                        )
                    )

            pl, pr = p.pivot_left, p.pivot_right
            pivot_i = i - pr
            wide_up_p, wide_down_p = wide_flags(pivot_i if pivot_i >= 0 else i)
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
                        if wide_up_p and rising and similar and spacing_ok and cd:
                            last_wedge_short = pivot_i
                            if last_bar:
                                risk = max(atr[pivot_i] * p.wedge_stop_atr, tick * 4)
                                last_signals.append(
                                    _sig(
                                        "wedge_short",
                                        "short",
                                        h[pivot_i],
                                        h[pivot_i] + risk,
                                        "宽通道三推位置限价做空",
                                        "limit",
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
                        if wide_down_p and falling and similar and spacing_ok and cd:
                            last_wedge_long = pivot_i
                            if last_bar:
                                risk = max(atr[pivot_i] * p.wedge_stop_atr, tick * 4)
                                last_signals.append(
                                    _sig(
                                        "wedge_long",
                                        "long",
                                        l[pivot_i],
                                        l[pivot_i] - risk,
                                        "宽通道三推位置限价做多",
                                        "limit",
                                    )
                                )
                    prev_low2, prev_low_bar2 = prev_low1, prev_low_bar1
                    prev_low1, prev_low_bar1 = l[pivot_i], pivot_i

        strong_bull_prev = strong_bull
        strong_bear_prev = strong_bear

        if series_signals is not None:
            series_signals[i] = last_signals[emitted_before:]

    return series_signals if series_signals is not None else last_signals


def scan_series(
    o: list[float],
    h: list[float],
    l: list[float],
    c: list[float],
    *,
    tick: float,
    enable_h2l2: bool,
    enable_scalp: bool,
    enable_always: bool = False,
    params: StructureParams | None = None,
) -> list[list[StructureSignal]]:
    """Walk the structure state machine once and return per-bar signals."""
    result = scan_last_bar(
        o,
        h,
        l,
        c,
        tick=tick,
        enable_h2l2=enable_h2l2,
        enable_scalp=enable_scalp,
        enable_always=enable_always,
        params=params,
        collect_series=True,
    )
    # ``collect_series=True`` makes this branch deterministic; keep the
    # assertion local so callers get a simple, strongly shaped result.
    assert isinstance(result, list)
    return result  # type: ignore[return-value]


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
