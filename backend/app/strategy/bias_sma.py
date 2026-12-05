"""2h BIAS SMA 入场：超卖做多、超买做空，持仓跟均价止盈、几何加档、极端持续平仓。"""
from __future__ import annotations

from dataclasses import dataclass


BIAS_KINDS = frozenset({"bias_long", "bias_short"})
BIAS_PERSIST_CLOSE = "bias_persist"


def is_bias_kind(kind: str | None) -> bool:
    return str(kind or "") in BIAS_KINDS


@dataclass(frozen=True)
class BiasParams:
    sma_len: int = 20
    threshold: float = 2.0
    compound: bool = True
    dual_hold: bool = False
    filter_timeframe: str = ""
    persist_bars: int = 0


@dataclass(frozen=True)
class BiasReading:
    close: float
    sma: float
    bias_pct: float
    direction: str | None
    kind: str
    reason: str


def bias_params_from_overlay(overlay: dict | None) -> BiasParams:
    raw = (overlay or {}).get("bias") or {}
    base = BiasParams()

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

    return BiasParams(
        sma_len=max(2, _int("sma_len", base.sma_len)),
        threshold=max(0.0, _float("threshold", base.threshold)),
        compound=bool(raw.get("compound", base.compound)),
        dual_hold=bool(raw.get("dual_hold", base.dual_hold)),
        filter_timeframe=str(raw.get("filter_timeframe") or base.filter_timeframe),
        persist_bars=max(0, _int("persist_bars", base.persist_bars)),
    )


def same_side_extreme(direction: str, bias_pct: float, threshold: float) -> bool:
    side = (direction or "").strip().lower()
    if side in {"long", "buy", "net"}:
        return bias_pct <= -threshold
    if side in {"short", "sell"}:
        return bias_pct >= threshold
    return False


def last_confirmed_bar_ts(rows: list) -> int:
    best = 0
    for row in rows or []:
        if not row:
            continue
        confirm = str(row[8]) if len(row) > 8 else "1"
        if confirm == "0":
            continue
        try:
            ts = int(row[0])
        except (TypeError, ValueError):
            continue
        if ts > best:
            best = ts
    return best


def step_persist_exit(
    *,
    bar_ts: int,
    opened_bar_ts: int,
    last_bar_ts: int,
    streak: int,
    extreme: bool,
    persist_bars: int,
) -> tuple[int, int, bool]:
    """Count completed 2h bars after the entry bar. Returns (streak, last_bar_ts, exit)."""
    if persist_bars <= 0 or bar_ts <= 0:
        return 0, last_bar_ts, False
    if opened_bar_ts and bar_ts <= opened_bar_ts:
        return streak, last_bar_ts, False
    if last_bar_ts:
        if bar_ts == last_bar_ts:
            return streak, last_bar_ts, streak >= persist_bars
        if bar_ts < last_bar_ts:
            return streak, last_bar_ts, False
    new_streak = streak + 1 if extreme else 0
    return new_streak, bar_ts, new_streak >= persist_bars


def _sma(series: list[float], length: int) -> list[float]:
    n = len(series)
    out = [float("nan")] * n
    if n < length or length < 1:
        return out
    window = 0.0
    for i, px in enumerate(series):
        window += px
        if i >= length:
            window -= series[i - length]
        if i >= length - 1:
            out[i] = window / length
    return out


def scan_bias_last_bar(
    closes: list[float],
    *,
    params: BiasParams | None = None,
    both_sides: bool = True,
) -> BiasReading | None:
    """只看最后一根已确认收盘。返回读数；未达阈值时 direction 为 None。"""
    cfg = params or BiasParams()
    if len(closes) < cfg.sma_len:
        return None
    ma = _sma(closes, cfg.sma_len)
    close = closes[-1]
    sma = ma[-1]
    if sma != sma or sma == 0 or close <= 0:
        return None
    bias_pct = (close / sma - 1.0) * 100.0
    direction: str | None = None
    kind = ""
    reason = f"2h BIAS {bias_pct:+.2f}% · SMA{cfg.sma_len}={sma:.6g}"
    if bias_pct <= -cfg.threshold:
        direction = "long"
        kind = "bias_long"
        reason = f"2h BIAS {bias_pct:.2f}% ≤ -{cfg.threshold:.2f}%，超卖做多"
    elif both_sides and bias_pct >= cfg.threshold:
        direction = "short"
        kind = "bias_short"
        reason = f"2h BIAS {bias_pct:.2f}% ≥ {cfg.threshold:.2f}%，超买做空"
    return BiasReading(
        close=close,
        sma=sma,
        bias_pct=bias_pct,
        direction=direction,
        kind=kind,
        reason=reason,
    )
