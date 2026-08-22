"""比较「前三过热」vs「第 4～20 名」的前向收益。只用已有缓存，离线跑。"""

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

FEE = 0.07  # maker 入 + taker 出，约 0.07% 名义


def mean(xs: list[float]) -> float | None:
    return statistics.mean(xs) if xs else None


def fmt(xs: list[float]) -> str:
    if not xs:
        return f"{'n=0':>7} {'—':>8} {'—':>6}"
    wins = sum(1 for v in xs if v > 0)
    return f"n={len(xs):<5} {statistics.mean(xs):>+7.3f}%  胜{wins / len(xs) * 100:4.1f}%"


def forward_15m(market, skip: int, take: int, bars_ahead: int) -> list[float]:
    """榜上第 skip+1 到 take 名，下一根 15m 开盘买入，持有 bars_ahead 根。未扣费。"""
    out: list[float] = []
    for ts in market.stamps:
        liquid = [r for r in market.rank_cache[ts] if is_liquid_enough(r.quote_volume_est, MIN_QUOTE)]
        for item in liquid[skip:take]:
            bars = market.bars_15.get(item.inst_id)
            if bars is None:
                continue
            i = bars.at(ts + BAR_15)
            if i is None or i + bars_ahead >= len(bars.ts):
                continue
            entry = float(bars.open[i])
            exit_px = float(bars.close[i + bars_ahead - 1])
            if entry <= 0:
                continue
            out.append((exit_px / entry - 1.0) * 100.0)
    return out


def pullback_1m(market, skip: int, take: int, pb: float, wait: int, hold: int) -> list[float]:
    """1m 上回踩入场，持有 hold 分钟按收盘离场。未扣费。缺 1m 的样本自动跳过。"""
    out: list[float] = []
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
            trigger = anchor * (1.0 - pb / 100.0)
            entry_idx = None
            entry = anchor
            for j in range(i, min(i + wait, len(bars.ts))):
                if float(bars.low[j]) <= trigger:
                    entry_idx = j
                    entry = min(trigger, float(bars.open[j]))
                    break
            if entry_idx is None or entry <= 0:
                continue
            if entry_idx + hold > len(bars.ts):
                continue
            exit_px = float(bars.close[entry_idx + hold - 1])
            out.append((exit_px / entry - 1.0) * 100.0)
    return out


def main() -> None:
    buckets = [
        ("前3（过热）", 0, 3),
        ("第4-10", 3, 10),
        ("第11-20", 10, 20),
        ("第4-20 跳过前3", 3, 20),
        ("前20全做", 0, 20),
    ]
    windows = [
        ("样本外 07-17→07-24", "2026-07-24 18:15", 7),
        ("样本外 08-07→08-14", "2026-08-14 18:15", 7),
        ("调参周 08-14→08-21", "2026-08-21 18:15", 7),
    ]
    for wlabel, end, days in windows:
        start, end_ms = resolve_window(end, days)
        market = load_market(start, end_ms, quiet=True)
        print(f"\n======== {wlabel}  {len(market.stamps)} 根 15m  1m币={len(market.bars_1)} ========")
        print("15m 持有（未扣费；扣 0.07% 后看均值是否仍为正）")
        print(f"{'桶':<16}{'15分钟':<28}{'60分钟':<28}{'扣费后60m均值'}")
        for name, skip, take in buckets:
            a = forward_15m(market, skip, take, 1)
            b = forward_15m(market, skip, take, 4)
            net = mean(b)
            net_s = f"{net - FEE:+.3f}%" if net is not None else "—"
            print(f"{name:<16}{fmt(a):<28}{fmt(b):<28}{net_s}")
        print("1m 回踩 1.5%/等60分钟，持有30分钟（未扣费；11-20 很多没有1m）")
        print(f"{'桶':<16}{'回踩后30m':<28}{'扣费后均值'}")
        for name, skip, take in buckets:
            xs = pullback_1m(market, skip, take, 1.5, 60, 30)
            net = mean(xs)
            net_s = f"{net - FEE:+.3f}%" if net is not None else "—"
            print(f"{name:<16}{fmt(xs):<28}{net_s}")


if __name__ == "__main__":
    main()
