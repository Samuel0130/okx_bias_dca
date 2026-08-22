"""波差/回踩的空头镜像：等反弹再空，而不是拿满 60 分钟。

做多波差：入榜后回踩 1.5% 开仓，再跌 2% 补一档，反弹止盈。
做空镜像：入榜后反弹 1.5% 开空，再涨 2% 补一档，回落止盈。
持有上限用当前 yaml 的 30 分钟。
"""

from __future__ import annotations

import os
import statistics
import sys
from pathlib import Path

os.environ["BACKTEST_OFFLINE"] = "1"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.ranking.engine import is_liquid_enough
from backtest_week import BAR_15, MIN_QUOTE, load_market, resolve_window

FEE_ONE = 0.07  # maker 开 + taker 平
FEE_TWO = 0.09  # 两档 maker + 一次 taker 平


def path_entries(market, skip: int, take: int, move_pct: float, wait: int, *, short: bool):
    """入榜后等一段位移再入场。short=True 等反弹，False 等回踩。"""
    out = []
    for ts in market.stamps:
        liquid = [r for r in market.rank_cache[ts] if is_liquid_enough(r.quote_volume_est, MIN_QUOTE)]
        for item in liquid[skip:take]:
            bars = market.bars_1.get(item.inst_id)
            if bars is None:
                continue
            i = bars.at(ts + BAR_15)
            if i is None:
                continue
            anchor = float(bars.open[i])
            if short:
                trigger = anchor * (1.0 + move_pct / 100.0)
            else:
                trigger = anchor * (1.0 - move_pct / 100.0)
            entry_idx = None
            entry = trigger
            for j in range(i, min(i + wait, len(bars.ts))):
                if short and float(bars.high[j]) >= trigger:
                    entry_idx = j
                    entry = max(trigger, float(bars.open[j]))
                    break
                if not short and float(bars.low[j]) <= trigger:
                    entry_idx = j
                    entry = min(trigger, float(bars.open[j]))
                    break
            if entry_idx is None or entry <= 0:
                continue
            end = min(entry_idx + 40, len(bars.ts))
            if end <= entry_idx:
                continue
            out.append(
                (
                    entry,
                    [float(x) for x in bars.high[entry_idx:end]],
                    [float(x) for x in bars.low[entry_idx:end]],
                )
            )
    return out


def barrier(entry, highs, lows, tp_pct, sl_pct, hold, fee, *, short: bool) -> float:
    n = min(hold, len(highs))
    for k in range(n):
        hi, lo = highs[k], lows[k]
        if short:
            if hi >= entry * (1.0 + sl_pct / 100.0):
                return -sl_pct - fee
            if lo <= entry * (1.0 - tp_pct / 100.0):
                return tp_pct - fee
        else:
            if lo <= entry * (1.0 - sl_pct / 100.0):
                return -sl_pct - fee
            if hi >= entry * (1.0 + tp_pct / 100.0):
                return tp_pct - fee
    if n == 0:
        return -fee
    mid = (highs[n - 1] + lows[n - 1]) / 2
    pnl = (entry - mid) / entry * 100.0 if short else (mid - entry) / entry * 100.0
    return pnl - fee


def wave(entry, highs, lows, gap_pct, tp_pct, sl_pct, hold, fee_one, fee_two, *, short: bool) -> float:
    """第一档后若再走 gap 补第二档；止盈止损相对均价。同根先止损。"""
    add_px = entry * (1.0 + gap_pct / 100.0) if short else entry * (1.0 - gap_pct / 100.0)
    avg = entry
    fee = fee_one
    n = min(hold, len(highs))
    for k in range(n):
        hi, lo = highs[k], lows[k]
        sl_px = avg * (1.0 + sl_pct / 100.0) if short else avg * (1.0 - sl_pct / 100.0)
        tp_px = avg * (1.0 - tp_pct / 100.0) if short else avg * (1.0 + tp_pct / 100.0)
        if short and hi >= sl_px:
            return -sl_pct - fee
        if not short and lo <= sl_px:
            return -sl_pct - fee
        if fee == fee_one:
            hit_add = (short and hi >= add_px) or (not short and lo <= add_px)
            if hit_add:
                avg = (entry + add_px) / 2.0
                fee = fee_two
                sl_px = avg * (1.0 + sl_pct / 100.0) if short else avg * (1.0 - sl_pct / 100.0)
                tp_px = avg * (1.0 - tp_pct / 100.0) if short else avg * (1.0 + tp_pct / 100.0)
                if short and hi >= sl_px:
                    return -sl_pct - fee
                if not short and lo <= sl_px:
                    return -sl_pct - fee
        if short and lo <= tp_px:
            return tp_pct - fee
        if not short and hi >= tp_px:
            return tp_pct - fee
    if n == 0:
        return -fee
    mid = (highs[n - 1] + lows[n - 1]) / 2
    pnl = (avg - mid) / avg * 100.0 if short else (mid - avg) / avg * 100.0
    return pnl - fee


def summarize(vals: list[float]) -> str:
    if not vals:
        return "n=0"
    wins = sum(1 for v in vals if v > 0)
    return f"n={len(vals):<5} {statistics.mean(vals):>+7.3f}%  胜{wins / len(vals) * 100:4.1f}%"


def main() -> None:
    windows = [
        ("样本外 07-17→07-24", "2026-07-24 18:15"),
        ("样本外 08-07→08-14", "2026-08-14 18:15"),
        ("调参周 08-14→08-21", "2026-08-21 18:15"),
    ]
    buckets = [("前3", 0, 3), ("第4-10", 3, 10)]
    for label, end in windows:
        start, end_ms = resolve_window(end, 7)
        market = load_market(start, end_ms, quiet=True)
        print(f"\n======== {label}  入场等位移，持有30分钟，已扣费 ========")
        print("做多 = 等回踩 1.5%（现策略）    做空 = 等反弹 1.5%（镜像）")
        print(
            f"{'方向':<6}{'桶':<8}{'触发率':>8}  "
            f"{'单档 TP1.5 SL2.0':<28}{'波差 补2% TP2 SL2.5'}"
        )
        signals = len(market.stamps)
        for short in (False, True):
            side = "做空" if short else "做多"
            for name, skip, take in buckets:
                entries = path_entries(market, skip, take, 1.5, 60, short=short)
                possible = signals * (take - skip)
                rate = len(entries) / possible * 100 if possible else 0
                pull = [
                    barrier(e, h, l, 1.5, 2.0, 30, FEE_ONE, short=short)
                    for e, h, l in entries
                ]
                wav = [
                    wave(e, h, l, 2.0, 2.0, 2.5, 30, FEE_ONE, FEE_TWO, short=short)
                    for e, h, l in entries
                ]
                print(f"{side:<6}{name:<8}{rate:7.1f}%  {summarize(pull):<28}{summarize(wav)}")


if __name__ == "__main__":
    main()
