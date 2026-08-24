"""对照当前调参：入场限价 vs 市价，五周全跑。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ["BACKTEST_OFFLINE"] = "1"
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sweep_week import evaluate
from backtest_week import load_market, resolve_window

WEEKS = [
    ("07-17", "2026-07-24 18:15"),
    ("07-24", "2026-07-31 18:15"),
    ("07-31", "2026-08-07 18:15"),
    ("08-07", "2026-08-14 18:15"),
    ("08-14", "2026-08-21 18:15"),
]
PROFILES = ("short", "wave", "pullback")


def main() -> None:
    print(f"{'周':<8}{'账本':<10}{'入场':<6}{'收益%':>9}{'笔数':>7}{'胜率%':>8}{'回撤%':>8}{'费U':>9}{'均笔U':>9}")
    totals: dict[tuple[str, str], list[float]] = {}
    trades: dict[tuple[str, str], list[int]] = {}
    fees: dict[tuple[str, str], list[float]] = {}
    for label, end in WEEKS:
        start, end_dt = resolve_window(end, 7.0)
        market = load_market(start, end_dt)
        for profile in PROFILES:
            for mode_label, ov in (
                ("限价", {"entry_order_type": "limit"}),
                ("市价", {"entry_order_type": "market"}),
            ):
                r = evaluate(market, profile, profile, ov)
                key = (profile, mode_label)
                totals.setdefault(key, []).append(r["pnlPct"])
                trades.setdefault(key, []).append(r["trades"])
                fees.setdefault(key, []).append(r["fees"])
                print(
                    f"{label:<8}{profile:<10}{mode_label:<6}"
                    f"{r['pnlPct']:>9.2f}{r['trades']:>7}{r['winRate']:>8.1f}"
                    f"{r['maxDd']:>8.2f}{r['fees']:>9.1f}{r['avg']:>9.3f}"
                )
        print()

    print("=== 五周合计 ===")
    print(f"{'账本':<10}{'入场':<6}{'合计%':>9}{'均周%':>9}{'总笔数':>8}{'总费U':>9}")
    for profile in PROFILES:
        for mode_label in ("限价", "市价"):
            key = (profile, mode_label)
            s = sum(totals[key])
            avg = s / len(totals[key])
            t = sum(trades[key])
            f = sum(fees[key])
            print(f"{profile:<10}{mode_label:<6}{s:>9.2f}{avg:>9.2f}{t:>8}{f:>9.1f}")

    print("\n=== 市价相对限价的差额（百分点）===")
    print(f"{'账本':<10}", end="")
    for label, _ in WEEKS:
        print(f"{label:>9}", end="")
    print(f"{'合计':>9}")
    for profile in PROFILES:
        print(f"{profile:<10}", end="")
        diffs = []
        for i, _ in enumerate(WEEKS):
            d = totals[(profile, "市价")][i] - totals[(profile, "限价")][i]
            diffs.append(d)
            print(f"{d:>+9.2f}", end="")
        print(f"{sum(diffs):>+9.2f}")


if __name__ == "__main__":
    main()
