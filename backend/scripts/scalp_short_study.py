"""剥头皮做空回测：涨幅榜前三，反弹后开空，短持有。

镜像现有做多引擎（invert_profiles）：
  做多回踩 X% → 做空等反弹 X%
  做多止盈/止损/超时 → 空头对称

候选：
  A 紧剥头皮：反弹 1.5%，止盈 0.8%，止损 1.5%，持有 5m
  B 中剥头皮：反弹 2.0%，止盈 1.0%，止损 2.0%，持有 10m
  C 对齐现参镜像：反弹 2.5%，止盈 1.5%，止损 3.0%，持有 15m
  D 立刻空（无反弹）：止盈 1.0%，止损 2.0%，持有 10m
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ["BACKTEST_OFFLINE"] = "1"
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.config.loader import load_strategy_config
from backtest_week import CONFIG, WeekBacktest, load_market, resolve_window

WEEKS = [
    ("07-17", "2026-07-24 18:15"),
    ("07-24", "2026-07-31 18:15"),
    ("07-31", "2026-08-07 18:15"),
    ("08-07", "2026-08-14 18:15"),
    ("08-14", "2026-08-21 18:15"),
]

RANK = {"ranking_skip": 0, "ranking_limit": 3, "ranking_hold_limit": 10}
BASE = {
    **RANK,
    "entry_order_type": "market",
    "take_profit_trail_min_levels": 99,
    "time_stop_after_minutes": 0,
    "stop_loss_after_last_level_pct": "0",
    "max_levels": 1,
    "max_levels_per_instrument": 1,
    "margin_pct_per_level": "2.00",
    "total_margin_pct": "2.00",
    "pullback_timeout_minutes": 60,
}

CANDIDATES = {
    "A紧5m": {
        **BASE,
        "entry_mode": "pullback_on_rank",
        "pullback_pct": "1.50",
        "take_profit_target_net_pct": "0.80",
        "take_profit_target_pct": "0.80",
        "take_profit_trail_pct": "0.80",
        "stop_loss_max_avg_drawdown_pct": "1.50",
        "max_hold_minutes": 5,
    },
    "B中10m": {
        **BASE,
        "entry_mode": "pullback_on_rank",
        "pullback_pct": "2.00",
        "take_profit_target_net_pct": "1.00",
        "take_profit_target_pct": "1.00",
        "take_profit_trail_pct": "1.00",
        "stop_loss_max_avg_drawdown_pct": "2.00",
        "max_hold_minutes": 10,
    },
    "C镜像15m": {
        **BASE,
        "entry_mode": "pullback_on_rank",
        "pullback_pct": "2.50",
        "take_profit_target_net_pct": "1.50",
        "take_profit_target_pct": "1.50",
        "take_profit_trail_pct": "1.50",
        "stop_loss_max_avg_drawdown_pct": "3.00",
        "max_hold_minutes": 15,
    },
    "D立刻空": {
        **BASE,
        "entry_mode": "immediate_on_rank",
        "pullback_pct": "0",
        "pullback_timeout_minutes": 0,
        "take_profit_target_net_pct": "1.00",
        "take_profit_target_pct": "1.00",
        "take_profit_trail_pct": "1.00",
        "stop_loss_max_avg_drawdown_pct": "2.00",
        "max_hold_minutes": 10,
    },
}


def evaluate(market, ov: dict) -> dict:
    config = load_strategy_config(CONFIG, "short").model_copy(update=ov)
    bt = WeekBacktest(
        market,
        configs={"short": config},
        quiet=True,
        invert_profiles={"short"},
    )
    row = bt.run(write_out=False)["profiles"][0]
    return {
        "pnlPct": float(row["pnlPct"]),
        "trades": int(row["trades"]),
        "winRate": float(row["winRate"]),
        "maxDd": float(row["maxDrawdownPct"]),
        "fees": float(row["fees"]),
        "avg": float(row["avgPnl"]),
        "reasons": row["reasons"],
    }


def main() -> None:
    print(
        f"{'周':<8}{'方案':<10}{'收益%':>9}{'笔数':>7}{'胜率%':>8}"
        f"{'回撤%':>8}{'费U':>8}{'均笔U':>9}"
    )
    totals: dict[str, list[float]] = {k: [] for k in CANDIDATES}
    wins: dict[str, list[float]] = {k: [] for k in CANDIDATES}
    trades: dict[str, list[int]] = {k: [] for k in CANDIDATES}

    for label, end in WEEKS:
        start, end_dt = resolve_window(end, 7.0)
        market = load_market(start, end_dt)
        for name, ov in CANDIDATES.items():
            r = evaluate(market, ov)
            totals[name].append(r["pnlPct"])
            wins[name].append(r["winRate"])
            trades[name].append(r["trades"])
            print(
                f"{label:<8}{name:<10}{r['pnlPct']:>9.2f}{r['trades']:>7}"
                f"{r['winRate']:>8.1f}{r['maxDd']:>8.2f}{r['fees']:>8.1f}{r['avg']:>9.3f}"
            )
            print(f"         退出 {r['reasons']}")
        print()

    print("=== 五周合计（剥头皮做空 · 前3 · 市价）===")
    print(f"{'方案':<10}{'合计%':>9}{'均周%':>9}{'均胜率':>8}{'总笔数':>8}{'正周数':>8}")
    for name in CANDIDATES:
        s = sum(totals[name])
        avg = s / len(totals[name])
        wr = sum(wins[name]) / len(wins[name])
        t = sum(trades[name])
        green = sum(1 for x in totals[name] if x > 0)
        print(f"{name:<10}{s:>9.2f}{avg:>9.2f}{wr:>8.1f}{t:>8}{green:>8}/5")

    print("\n=== 分周收益% ===")
    print(f"{'方案':<10}", end="")
    for label, _ in WEEKS:
        print(f"{label:>9}", end="")
    print(f"{'合计':>9}")
    for name in CANDIDATES:
        print(f"{name:<10}", end="")
        for v in totals[name]:
            print(f"{v:>+9.2f}", end="")
        print(f"{sum(totals[name]):>+9.2f}")


if __name__ == "__main__":
    main()
