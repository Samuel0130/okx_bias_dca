"""Trend Target Ribbon (BOSWaves) scanner for live structure cycles.

Tuned 2026-09: 2h ALMA 18/0.75/6, deviation 0.40, slope 6×0.12,
structure stop lookback 12 clamped to ATR×[0.75, 3], lock +1R then TP +2R.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from app.strategy.mnq_structure import StructureSignal

RIBBON_KINDS = frozenset({"ribbon_long", "ribbon_short"})


def is_ribbon_kind(kind: str | None) -> bool:
    return str(kind or "") in RIBBON_KINDS


@dataclass(frozen=True)
class RibbonParams:
    alma_len: int = 18
    alma_offset: float = 0.75
    alma_sigma: float = 6.0
    dev_len: int = 18
    dev_mult: float = 0.40
    slope_len: int = 6
    slope_min: float = 0.12
    atr_len: int = 14
    stop_lookback: int = 12
    min_stop_atr: float = 0.75
    max_stop_atr: float = 3.0


def ribbon_params_from_overlay(overlay: dict | None) -> RibbonParams:
    raw = (overlay or {}).get("ribbon") or {}
    base = RibbonParams()

    def _int(name: str, default: int) -> int:
        try:
            return int(raw.get(name, default))
        except (TypeError, ValueError):
            return default

    def _float(name: str, default: float) -> float:
        try:
            return float(raw.get(name, default))
        except (TypeError, ValueError):
            return default

    return RibbonParams(
        alma_len=_int("alma_len", base.alma_len),
        alma_offset=_float("alma_offset", base.alma_offset),
        alma_sigma=_float("alma_sigma", base.alma_sigma),
        dev_len=_int("dev_len", base.dev_len),
        dev_mult=_float("dev_mult", base.dev_mult),
        slope_len=_int("slope_len", base.slope_len),
        slope_min=_float("slope_min", base.slope_min),
        atr_len=_int("atr_len", base.atr_len),
        stop_lookback=_int("stop_lookback", base.stop_lookback),
        min_stop_atr=_float("min_stop_atr", base.min_stop_atr),
        max_stop_atr=_float("max_stop_atr", base.max_stop_atr),
    )


def _alma(series: list[float], length: int, offset: float, sigma: float) -> list[float]:
    n = len(series)
    out = [float("nan")] * n
    if n < length or length < 2 or sigma <= 0:
        return out
    m = offset * (length - 1)
    s = length / sigma
    weights = [((i - m) ** 2) for i in range(length)]
    w = [math.exp(-x / (2.0 * s * s)) for x in weights]
    w_sum = sum(w) or 1.0
    for i in range(length - 1, n):
        acc = 0.0
        window = series[i - length + 1 : i + 1]
        for j, px in enumerate(window):
            acc += px * w[j]
        out[i] = acc / w_sum
    return out


def _stdev(series: list[float], length: int) -> list[float]:
    n = len(series)
    out = [float("nan")] * n
    if n < length or length < 2:
        return out
    for i in range(length - 1, n):
        window = series[i - length + 1 : i + 1]
        mean = sum(window) / length
        var = max(sum((x - mean) ** 2 for x in window) / length, 0.0)
        out[i] = var ** 0.5
    return out


def _atr(high: list[float], low: list[float], close: list[float], length: int) -> list[float]:
    n = len(close)
    tr = [high[0] - low[0]]
    for i in range(1, n):
        tr.append(
            max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
        )
    out = [float("nan")] * n
    if n < length or length < 1:
        return out
    seed = sum(tr[:length]) / length
    out[length - 1] = seed
    for i in range(length, n):
        out[i] = (out[i - 1] * (length - 1) + tr[i]) / length
    return out


def _finite(value: float) -> bool:
    return value == value and value != float("inf") and value != float("-inf")


def scan_ribbon_last_bar(
    _o: list[float],
    h: list[float],
    l: list[float],
    c: list[float],
    *,
    tick: float,
    params: RibbonParams | None = None,
) -> list[StructureSignal]:
    """Replay ALMA trend state; emit a signal only if the last bar flipped."""
    p = params or RibbonParams()
    n = len(c)
    start = max(p.alma_len, p.dev_len, p.atr_len, p.stop_lookback + 2, p.slope_len + 2)
    if n < start + 1:
        return []
    alma = _alma(c, p.alma_len, p.alma_offset, p.alma_sigma)
    dev = _stdev(c, p.dev_len)
    atr = _atr(h, l, c, p.atr_len)
    trend = 0
    last_i = -1
    last_dir = 0
    for i in range(start, n):
        a, d, av = alma[i], dev[i], atr[i]
        if not (_finite(a) and _finite(d) and _finite(av) and av > 0):
            continue
        prev = alma[i - p.slope_len]
        if not _finite(prev):
            continue
        slope = (a - prev) / av
        bull_setup = slope > p.slope_min and c[i] > a + d * p.dev_mult
        bear_setup = slope < -p.slope_min and c[i] < a - d * p.dev_mult
        bull_flip = trend != 1 and bull_setup
        bear_flip = trend != -1 and bear_setup
        if bull_flip:
            trend = 1
            last_i, last_dir = i, 1
        elif bear_flip:
            trend = -1
            last_i, last_dir = i, -1
    if last_i != n - 1 or last_dir == 0:
        return []
    i = last_i
    av = atr[i]
    look = p.stop_lookback
    if last_dir == 1:
        structure = min(l[i - look : i]) if i >= look else min(l[:i] or [l[i]])
        raw = c[i] - structure
    else:
        structure = max(h[i - look : i]) if i >= look else max(h[:i] or [h[i]])
        raw = structure - c[i]
    mn, mx = av * p.min_stop_atr, av * p.max_stop_atr
    risk = min(max(raw if raw > 0 else mn, mn), mx)
    if tick > 0:
        risk = max(risk, tick * 4)
    stop = c[i] - last_dir * risk
    target = c[i] + last_dir * risk * 2.0
    long = last_dir == 1
    return [
        StructureSignal(
            kind="ribbon_long" if long else "ribbon_short",
            direction="long" if long else "short",
            entry=c[i],
            stop=stop,
            target=target,
            reason="ALMA 趋势翻转做多" if long else "ALMA 趋势翻转做空",
            order_style="market",
        )
    ]


def ribbon_lock_stop(
    *,
    direction: str,
    entry: float,
    stop: float,
    market: float,
    mark: float,
) -> float | None:
    """If price has reached +1R, return the lock price; else None."""
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    is_long = (direction or "long").lower() != "short"
    lock_px = entry + risk if is_long else entry - risk
    high = max(market, mark)
    low = min(market, mark)
    if is_long and high >= lock_px:
        return lock_px
    if (not is_long) and low <= lock_px:
        return lock_px
    return None
