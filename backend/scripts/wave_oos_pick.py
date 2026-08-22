from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ["BACKTEST_OFFLINE"] = "1"
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sweep_week import BASE_FIX, evaluate
from backtest_week import load_market, resolve_window

FIX = {
    **BASE_FIX,
    "take_profit_trail_min_levels": 99,
    "time_stop_after_minutes": 0,
    "ranking_skip": 0,
    "ranking_limit": 3,
    "ranking_hold_limit": 10,
    "entry_mode": "pullback_on_rank",
    "pullback_timeout_minutes": 60,
    "max_levels": 2,
    "max_levels_per_instrument": 2,
    "margin_pct_per_level": "1.00",
    "total_margin_pct": "2.00",
}
CANDS = [
    (
        "A 回踩2.5 波差4 TP1.5 SL3 持有15",
        {
            "pullback_pct": "2.50",
            "wave_gap_pct": "4.00",
            "take_profit_target_net_pct": "1.50",
            "take_profit_target_pct": "1.50",
            "take_profit_trail_pct": "1.50",
            "stop_loss_max_avg_drawdown_pct": "3.00",
            "max_hold_minutes": 15,
        },
    ),
    (
        "B 回踩3.0 波差4 TP1.5 SL3 持有15",
        {
            "pullback_pct": "3.00",
            "wave_gap_pct": "4.00",
            "take_profit_target_net_pct": "1.50",
            "take_profit_target_pct": "1.50",
            "take_profit_trail_pct": "1.50",
            "stop_loss_max_avg_drawdown_pct": "3.00",
            "max_hold_minutes": 15,
        },
    ),
    (
        "C 回踩2.5 波差3 TP1.5 SL3 持有15",
        {
            "pullback_pct": "2.50",
            "wave_gap_pct": "3.00",
            "take_profit_target_net_pct": "1.50",
            "take_profit_target_pct": "1.50",
            "take_profit_trail_pct": "1.50",
            "stop_loss_max_avg_drawdown_pct": "3.00",
            "max_hold_minutes": 15,
        },
    ),
    (
        "D 回踩3.0 波差4 TP1.5 SL3 持有30",
        {
            "pullback_pct": "3.00",
            "wave_gap_pct": "4.00",
            "take_profit_target_net_pct": "1.50",
            "take_profit_target_pct": "1.50",
            "take_profit_trail_pct": "1.50",
            "stop_loss_max_avg_drawdown_pct": "3.00",
            "max_hold_minutes": 30,
        },
    ),
]
WEEKS = [
    ("07-17", "2026-07-24 18:15"),
    ("07-24", "2026-07-31 18:15"),
]


def main() -> None:
    ms = {}
    for lab, end in WEEKS:
        s, e = resolve_window(end, 7)
        ms[lab] = load_market(s, e, quiet=True)
    for name, extra in CANDS:
        ov = {**FIX, **extra}
        bits = []
        oos_ok = True
        for lab, _ in WEEKS:
            r = evaluate(ms[lab], lab, "wave", ov)
            bits.append(f"{lab} {r['pnlPct']:+.2f}%/{r['trades']}笔")
            if r["pnlPct"] <= 0:
                oos_ok = False
        print(f"{name}  {' | '.join(bits)}  验证{'过' if oos_ok else '不过'}")


if __name__ == "__main__":
    main()
