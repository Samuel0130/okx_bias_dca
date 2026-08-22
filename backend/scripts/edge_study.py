"""涨幅榜信号的原始边际研究，不涉及仓位管理。

对每根已收盘 15m 重建涨幅榜，取前 10 名，从随后 1m 的开盘价入场，
沿 1m 路径统计前向收益、最大有利/不利偏移，并对 (止盈, 止损) 网格做
先到先得模拟。同一根 1m 内先判止损再判止盈，保证不使用未来信息。

用法（需要 data/backtest_week 已有缓存）：
    BACKTEST_OFFLINE=1 python backend/scripts/edge_study.py --end "2026-08-21 18:15"
"""
from __future__ import annotations

import argparse
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.ranking.engine import is_liquid_enough

from backtest_week import BAR_15, MIN_QUOTE, iso, load_market, resolve_window

FEE_ROUNDTRIP_PCT = 0.10  # 0.05% taker × 2
HORIZONS = (15, 30, 60, 120, 240)
MAX_MINUTES = 240


@dataclass
class Sample:
    inst_id: str
    ts_open: int
    rank: int
    change_24h: float
    entry: float
    highs: list[float]
    lows: list[float]
    closes: list[float]

    def forward_pct(self, minutes: int) -> float | None:
        if len(self.closes) < minutes:
            return None
        return (self.closes[minutes - 1] / self.entry - 1.0) * 100.0

    def mfe_pct(self, minutes: int) -> float:
        window = self.highs[:minutes]
        return (max(window) / self.entry - 1.0) * 100.0 if window else 0.0

    def mae_pct(self, minutes: int) -> float:
        window = self.lows[:minutes]
        return (min(window) / self.entry - 1.0) * 100.0 if window else 0.0


def collect(
    market,
    top_n: int = 10,
    pullback_pct: float = 0.0,
    wait_minutes: int = 15,
) -> list[Sample]:
    """pullback_pct > 0 表示要求价格先回踩这么多个百分点才算入场。

    wait_minutes 是允许等待回踩的分钟数，超时放弃这次信号。
    """
    out: list[Sample] = []
    for ts_open in market.stamps:
        ranked = market.rank_cache[ts_open]
        liquid = [r for r in ranked if is_liquid_enough(r.quote_volume_est, MIN_QUOTE)]
        for rank, item in enumerate(liquid[:top_n], start=1):
            bars = market.bars_1.get(item.inst_id)
            if bars is None:
                continue
            i = bars.at(ts_open + BAR_15)
            if i is None or i + MAX_MINUTES > len(bars.ts):
                continue
            anchor = float(bars.open[i])
            entry_idx = i
            entry = anchor
            if pullback_pct > 0:
                trigger = anchor * (1.0 - pullback_pct / 100.0)
                entry_idx = None
                for j in range(i, min(i + wait_minutes, len(bars.ts))):
                    if float(bars.low[j]) <= trigger:
                        entry_idx = j
                        entry = min(trigger, float(bars.open[j]))
                        break
                if entry_idx is None:
                    continue
            if entry <= 0 or entry_idx + MAX_MINUTES > len(bars.ts):
                continue
            sl = slice(entry_idx, entry_idx + MAX_MINUTES)
            out.append(
                Sample(
                    inst_id=item.inst_id,
                    ts_open=ts_open,
                    rank=rank,
                    change_24h=float(item.change_24h),
                    entry=entry,
                    highs=[float(x) for x in bars.high[sl]],
                    lows=[float(x) for x in bars.low[sl]],
                    closes=[float(x) for x in bars.close[sl]],
                )
            )
    return out


def barrier_outcome(
    sample: Sample,
    tp_pct: float,
    sl_pct: float,
    minutes: int,
    short: bool = False,
) -> float:
    """返回扣费后的名义收益百分比。同一根内先判不利方向，偏保守。"""
    sign = -1.0 if short else 1.0
    tp = sample.entry * (1.0 + sign * tp_pct / 100.0)
    sl = sample.entry * (1.0 - sign * sl_pct / 100.0)
    n = min(minutes, len(sample.closes))
    for k in range(n):
        hi, lo = sample.highs[k], sample.lows[k]
        if short:
            if hi >= sl:
                return -sl_pct - FEE_ROUNDTRIP_PCT
            if lo <= tp:
                return tp_pct - FEE_ROUNDTRIP_PCT
        else:
            if lo <= sl:
                return -sl_pct - FEE_ROUNDTRIP_PCT
            if hi >= tp:
                return tp_pct - FEE_ROUNDTRIP_PCT
    exit_px = sample.closes[n - 1]
    return sign * (exit_px / sample.entry - 1.0) * 100.0 - FEE_ROUNDTRIP_PCT


def describe(name: str, values: list[float]) -> None:
    if not values:
        print(f"{name:<22} 无样本")
        return
    wins = sum(1 for v in values if v > 0)
    print(
        f"{name:<22} n={len(values):>5}  均值={statistics.mean(values):>7.3f}%  "
        f"中位={statistics.median(values):>7.3f}%  胜率={wins / len(values) * 100:>5.1f}%"
    )


def report_forward(samples: list[Sample], label: str) -> None:
    print(f"\n=== {label}：入场后前向收益（未扣费，单位 %） ===")
    for m in HORIZONS:
        vals = [s.forward_pct(m) for s in samples]
        vals = [v for v in vals if v is not None]
        describe(f"{m}分钟收益", vals)
    print(f"--- {label}：路径极值 ---")
    for m in (30, 60, 240):
        describe(f"{m}分钟最大浮盈", [s.mfe_pct(m) for s in samples])
        describe(f"{m}分钟最大浮亏", [s.mae_pct(m) for s in samples])


def report_by_rank(samples: list[Sample]) -> None:
    print("\n=== 按榜内排名拆分（60 分钟收益，未扣费） ===")
    buckets = {"rank1": [1], "rank2": [2], "rank3": [3], "rank4-6": [4, 5, 6], "rank7-10": [7, 8, 9, 10]}
    for name, ranks in buckets.items():
        vals = [s.forward_pct(60) for s in samples if s.rank in ranks]
        describe(name, [v for v in vals if v is not None])


def report_grid(samples: list[Sample], short: bool, minutes: int) -> None:
    side = "做空" if short else "做多"
    print(f"\n=== {side} 止盈/止损网格：{minutes} 分钟内先到先得，已扣 {FEE_ROUNDTRIP_PCT}% 手续费 ===")
    tps = (0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0)
    sls = (0.5, 1.0, 1.5, 2.0, 3.0, 5.0)
    header = "  TP\\SL " + "".join(f"{sl:>9.1f}%" for sl in sls)
    print(header)
    for tp in tps:
        row = f"{tp:>6.1f}%"
        for sl in sls:
            vals = [barrier_outcome(s, tp, sl, minutes, short) for s in samples]
            row += f"{statistics.mean(vals):>9.3f}"
        print(row)
    print("  （单元格为每笔平均名义收益 %，乘 leverage×margin_pct 才是权益影响）")


def report_pullback_sweep(market, top_n: int) -> None:
    print(f"\n=== 回踩参数扫描（前 {top_n} 名，每笔平均名义收益 %，已扣费） ===")
    print(f"{'回踩%':>6}{'等待min':>8}{'TP%':>6}{'SL%':>6}{'持有min':>8}{'样本':>7}{'触发率':>8}{'期望%':>9}{'胜率':>7}")
    rows = []
    for pb in (1.0, 1.5, 2.0, 2.5, 3.0):
        for wait in (15, 30, 60):
            samples = collect(market, top_n, pullback_pct=pb, wait_minutes=wait)
            signals = len(market.stamps) * top_n
            for tp in (1.0, 1.5, 2.0, 2.5):
                for sl in (1.5, 2.0, 3.0, 4.0):
                    for hold in (60, 120):
                        vals = [barrier_outcome(s, tp, sl, hold) for s in samples]
                        if not vals:
                            continue
                        exp = statistics.mean(vals)
                        win = sum(1 for v in vals if v > 0) / len(vals) * 100
                        rows.append((exp, pb, wait, tp, sl, hold, len(vals), len(vals) / signals * 100, win))
    rows.sort(reverse=True)
    for exp, pb, wait, tp, sl, hold, n, trig, win in rows[:20]:
        print(f"{pb:>6.1f}{wait:>8}{tp:>6.1f}{sl:>6.1f}{hold:>8}{n:>7}{trig:>7.1f}%{exp:>9.3f}{win:>6.1f}%")


def report_daily_stability(market, pb: float, wait: int, tp: float, sl: float, hold: int, top_n: int) -> None:
    samples = collect(market, top_n, pullback_pct=pb, wait_minutes=wait)
    print(
        f"\n=== 逐日稳定性：回踩{pb}% 等待{wait}min TP{tp}% SL{sl}% 持有{hold}min 前{top_n} ==="
    )
    by_day: dict[str, list[float]] = {}
    for s in samples:
        day = iso(s.ts_open)[:10]
        by_day.setdefault(day, []).append(barrier_outcome(s, tp, sl, hold))
    for day in sorted(by_day):
        vals = by_day[day]
        wins = sum(1 for v in vals if v > 0)
        print(
            f"  {day}  n={len(vals):>4}  期望={statistics.mean(vals):>7.3f}%  "
            f"合计={sum(vals):>8.2f}%  胜率={wins / len(vals) * 100:>5.1f}%"
        )
    allv = [v for vals in by_day.values() for v in vals]
    pos_days = sum(1 for vals in by_day.values() if statistics.mean(vals) > 0)
    print(
        f"  全窗口 n={len(allv)} 期望={statistics.mean(allv):.3f}% "
        f"正期望天数={pos_days}/{len(by_day)}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="涨幅榜信号边际研究")
    parser.add_argument("--end", help="窗口结束 UTC，如 '2026-08-21 18:15'")
    parser.add_argument("--days", type=float, default=7.0)
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--sweep", action="store_true", help="只跑回踩参数扫描")
    args = parser.parse_args()

    start, end = resolve_window(args.end, args.days)
    market = load_market(start, end, quiet=True)
    print(f"窗口 {len(market.stamps)} 根 15m，币池 {len(market.bars_15)}，1m 覆盖 {len(market.bars_1)}")

    if args.sweep:
        report_pullback_sweep(market, args.top)
        for pb, wait, tp, sl, hold in (
            (2.0, 30, 1.5, 3.0, 120),
            (2.0, 15, 1.5, 3.0, 60),
            (1.5, 30, 1.5, 3.0, 120),
        ):
            report_daily_stability(market, pb, wait, tp, sl, hold, args.top)
        return

    immediate = collect(market, args.top, pullback_pct=0.0)
    report_forward(immediate, "立即入场（前十）")
    report_by_rank(immediate)

    top3 = [s for s in immediate if s.rank <= 3]
    report_forward(top3, "立即入场（前三）")
    report_grid(top3, short=False, minutes=60)
    report_grid(top3, short=True, minutes=60)
    report_grid(top3, short=False, minutes=240)

    for pb in (1.0, 2.0):
        pulled = collect(market, 3, pullback_pct=pb)
        report_forward(pulled, f"回踩 {pb}% 入场（前三）")
        report_grid(pulled, short=False, minutes=60)


if __name__ == "__main__":
    main()
