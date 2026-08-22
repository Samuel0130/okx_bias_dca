"""确认短线/回踩候选的样本外，并补扫波差（TP1.5、持有15、前3）。"""

from __future__ import annotations

import itertools
import os
import sys
from pathlib import Path

os.environ["BACKTEST_OFFLINE"] = "1"
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sweep_week import BASE_FIX, evaluate
from backtest_week import load_market, resolve_window

TUNE = [
    ("07-31", "2026-08-07 18:15"),
    ("08-07", "2026-08-14 18:15"),
    ("08-14", "2026-08-21 18:15"),
]
OOS = [
    ("07-17", "2026-07-24 18:15"),
    ("07-24", "2026-07-31 18:15"),
]
RANK = {"ranking_skip": 0, "ranking_limit": 3, "ranking_hold_limit": 10}
FIX = {**BASE_FIX, "take_profit_trail_min_levels": 99, "time_stop_after_minutes": 0, **RANK}

CANDIDATES = {
    "short": {
        "entry_mode": "pullback_on_rank",
        "pullback_pct": "2.50",
        "pullback_timeout_minutes": 60,
        "take_profit_target_net_pct": "1.50",
        "take_profit_target_pct": "1.50",
        "take_profit_trail_pct": "1.50",
        "stop_loss_max_avg_drawdown_pct": "3.00",
        "max_hold_minutes": 15,
        "max_levels": 1,
        "max_levels_per_instrument": 1,
        "margin_pct_per_level": "2.00",
        "total_margin_pct": "2.00",
        **FIX,
    },
    "pullback": {
        "entry_mode": "pullback_on_rank",
        "pullback_pct": "3.00",
        "pullback_timeout_minutes": 60,
        "take_profit_target_net_pct": "2.00",
        "take_profit_target_pct": "2.00",
        "take_profit_trail_pct": "2.00",
        "stop_loss_max_avg_drawdown_pct": "3.00",
        "max_hold_minutes": 15,
        "max_levels": 1,
        "max_levels_per_instrument": 1,
        "margin_pct_per_level": "2.00",
        "total_margin_pct": "2.00",
        **FIX,
    },
}

_markets = {}


def mkt(end):
    if end not in _markets:
        s, e = resolve_window(end, 7)
        _markets[end] = load_market(s, e, quiet=True)
    return _markets[end]


def show(profile, ov, weeks):
    parts = []
    ok = True
    for label, end in weeks:
        r = evaluate(mkt(end), label, profile, ov)
        parts.append(f"{label} {r['pnlPct']:+.2f}%/{r['trades']}笔/回撤{r['maxDd']:.1f}")
        if r["pnlPct"] <= 0:
            ok = False
    print(f"{profile:<8} {' | '.join(parts)}  {'过' if ok else '不过'}")
    return ok


def main() -> None:
    print("=== 分化后的短线/回踩 ===")
    for p, ov in CANDIDATES.items():
        print("-- 调参 --")
        show(p, ov, TUNE)
        print("-- 验证 --")
        show(p, ov, OOS)

    print("\n=== 波差补扫 前3 TP1.5/2.0 持有15/30 ===")
    best = None
    for pb, gap, tp, sl, hold in itertools.product(
        ("2.50", "3.00"),
        ("2.00", "3.00", "4.00"),
        ("1.50", "2.00"),
        ("3.00", "4.00"),
        (15, 30),
    ):
        ov = {
            **FIX,
            "entry_mode": "pullback_on_rank",
            "pullback_pct": pb,
            "pullback_timeout_minutes": 60,
            "take_profit_target_net_pct": tp,
            "take_profit_target_pct": tp,
            "take_profit_trail_pct": tp,
            "stop_loss_max_avg_drawdown_pct": sl,
            "max_hold_minutes": hold,
            "max_levels": 2,
            "max_levels_per_instrument": 2,
            "margin_pct_per_level": "1.00",
            "total_margin_pct": "2.00",
            "wave_gap_pct": gap,
        }
        pnls = []
        trades = []
        for label, end in TUNE:
            r = evaluate(mkt(end), label, "wave", ov)
            pnls.append(r["pnlPct"])
            trades.append(r["trades"])
        rec = {
            "name": f"回踩{pb} 波差{gap} TP{tp} SL{sl} 持有{hold}",
            "ov": ov,
            "pnls": pnls,
            "min": min(pnls),
            "all": all(p > 0 for p in pnls),
            "trades": trades,
        }
        if rec["all"] or rec["min"] > (best["min"] if best else -999):
            if rec["all"] or best is None or rec["min"] > best["min"]:
                best = rec
        if rec["all"]:
            print(
                f"OK {rec['name']}  {pnls[0]:+.2f} {pnls[1]:+.2f} {pnls[2]:+.2f}",
                flush=True,
            )
    print("\n波差最佳", best["name"] if best else None, best["pnls"] if best else None, "全正" if best and best["all"] else "")
    if best:
        print("-- 波差验证 --")
        show("wave", best["ov"], OOS)


if __name__ == "__main__":
    main()
