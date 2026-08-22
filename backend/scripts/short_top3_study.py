"""做空涨幅榜前三：方向对不对、扣费后还剩多少。离线。"""

from __future__ import annotations

import os
import statistics
import sys
from pathlib import Path

os.environ["BACKTEST_OFFLINE"] = "1"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from edge_study import FEE_ROUNDTRIP_PCT, barrier_outcome, collect, describe
from backtest_week import load_market, resolve_window

MAKER_RT = 0.07


def short_forward(sample, minutes: int) -> float | None:
    long_px = sample.forward_pct(minutes)
    if long_px is None:
        return None
    return -long_px


def main() -> None:
    windows = [
        ("样本外 07-17→07-24", "2026-07-24 18:15"),
        ("样本外 08-07→08-14", "2026-08-14 18:15"),
        ("调参周 08-14→08-21", "2026-08-21 18:15"),
    ]
    for label, end in windows:
        start, end_ms = resolve_window(end, 7)
        market = load_market(start, end_ms, quiet=True)
        top3 = collect(market, 3, pullback_pct=0.0)
        mid = [s for s in collect(market, 10, pullback_pct=0.0) if s.rank >= 4]
        for name, samples in (("立即做空前三", top3), ("立即做空第4-10（不动前三）", mid)):
            print(f"\n======== {label}  {name}  n={len(samples)} ========")
            print("前向收益（未扣费，做空 = 做多取反）")
            for m in (15, 30, 60, 120):
                vals = [v for s in samples if (v := short_forward(s, m)) is not None]
                describe(f"空 {m}分钟", vals)
            describe("60m 最大浮盈(下跌)", [-s.mae_pct(60) for s in samples])
            describe("60m 最大浮亏(上涨)", [-s.mfe_pct(60) for s in samples])
            print("做空止盈/止损网格 60 分钟，已扣 taker 往返 0.10%")
            tps = (0.5, 1.0, 1.5, 2.0, 3.0)
            sls = (0.5, 1.0, 1.5, 2.0, 3.0)
            header = "  TP\\SL " + "".join(f"{sl:>8.1f}%" for sl in sls)
            print(header)
            best = (-999.0, None, None)
            for tp in tps:
                row = f"{tp:>6.1f}%"
                for sl in sls:
                    vals = [barrier_outcome(s, tp, sl, 60, short=True) for s in samples]
                    exp = statistics.mean(vals) if vals else 0.0
                    row += f"{exp:>8.3f}"
                    if exp > best[0]:
                        best = (exp, tp, sl)
                print(row)
            hold60 = [v for s in samples if (v := short_forward(s, 60)) is not None]
            hold120 = [v for s in samples if (v := short_forward(s, 120)) is not None]
            h60 = statistics.mean(hold60) - FEE_ROUNDTRIP_PCT if hold60 else 0.0
            h120 = statistics.mean(hold120) - FEE_ROUNDTRIP_PCT if hold120 else 0.0
            print(f"  最好一格 TP{best[1]} / SL{best[2]} = {best[0]:+.3f}% 名义")
            print(f"  无止损拿60m扣费后 {h60:+.3f}%  拿120m扣费后 {h120:+.3f}%")
            print(f"  10x×2%保证金下最好一格约 {best[0] * 0.2:+.3f}% 权益/笔，一周 {len(samples)} 笔")


if __name__ == "__main__":
    main()
