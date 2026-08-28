"""未参与调参的两周（07-17 / 07-24）严格复跑：含手续费、不含资金费。"""
from __future__ import annotations

import math
import os
import statistics
import sys
from collections import defaultdict
from pathlib import Path

os.environ["BACKTEST_OFFLINE"] = "1"
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from backtest_week import MAX_ABS_CHG, MIN_QUOTE, SLIPPAGE_PCT, WeekBacktest, load_market, resolve_window

WEEKS = [
    ("07-17", "2026-07-24 18:15"),
    ("07-24", "2026-07-31 18:15"),
]


def daily_returns(curve: list[dict]) -> list[float]:
    by_day: dict[str, float] = {}
    for pt in curve:
        day = str(pt["t"])[:10]
        by_day[day] = float(pt["equity"])
    days = sorted(by_day)
    rets = []
    for i in range(1, len(days)):
        prev = by_day[days[i - 1]]
        cur = by_day[days[i]]
        if prev > 0:
            rets.append(cur / prev - 1.0)
    return rets


def sharpe(rets: list[float], periods_per_year: float = 365.0) -> float | None:
    if len(rets) < 2:
        return None
    mu = statistics.mean(rets)
    sd = statistics.stdev(rets)
    if sd <= 0:
        return None
    return (mu / sd) * math.sqrt(periods_per_year)


def main() -> None:
    from app.config.loader import load_strategy_config
    from pathlib import Path

    gate = load_strategy_config(
        Path(__file__).resolve().parents[2] / "config" / "strategy.demo.yaml", "short"
    ).max_slippage_pct
    print("=== 严格 OOS：07-17 / 07-24（未参与调参）===")
    print(f"过滤: min_quote={MIN_QUOTE} USDT, max_|chg|={MAX_ABS_CHG}%")
    print(f"滑点: 市价开平仓固定不利 {SLIPPAGE_PCT}%；闸门 max_slippage_pct={gate}%（对齐线上）")
    print("费用: 开平仓扣 taker/maker；不含资金费 funding")
    print()
    print(
        f"{'周':<8}{'账本':<10}{'收益%':>9}{'笔数':>7}{'胜率%':>8}"
        f"{'手续费U':>10}{'日夏普':>9}{'均笔U':>9}"
    )
    all_rets: dict[str, list[float]] = defaultdict(list)
    all_wins: dict[str, int] = defaultdict(int)
    all_n: dict[str, int] = defaultdict(int)
    all_pnl: dict[str, float] = defaultdict(float)
    all_fees: dict[str, float] = defaultdict(float)

    for label, end in WEEKS:
        start, end_dt = resolve_window(end, 7.0)
        market = load_market(start, end_dt)
        bt = WeekBacktest(market, quiet=True)
        result = bt.run(write_out=False)
        for row in result["profiles"]:
            profile = row["id"]
            wr = float(row["winRate"])
            pnl = float(row["pnlPct"])
            n = int(row["trades"])
            fees = float(row.get("fees") or 0)
            wins = int(round(wr / 100.0 * n)) if n else 0
            curve = []
            for led in bt.ledgers.values():
                if led.profile == profile:
                    curve = led.curve
                    break
            rets = daily_returns(curve)
            sh = sharpe(rets)
            all_rets[profile].extend(rets)
            all_wins[profile] += wins
            all_n[profile] += n
            all_pnl[profile] += pnl
            all_fees[profile] += fees
            sh_txt = f"{sh:.2f}" if sh is not None else "n/a"
            print(
                f"{label:<8}{profile:<10}{pnl:>9.2f}{n:>7}{wr:>8.1f}"
                f"{fees:>10.2f}{sh_txt:>9}{float(row['avgPnl']):>9.3f}"
            )
        print()

    print("=== 两周合计 ===")
    print(f"{'账本':<10}{'合计收益%':>10}{'总笔数':>8}{'胜率%':>8}{'手续费U':>10}{'日夏普':>10}")
    for profile in ("short", "wave", "pullback", "scalp_a", "scalp_b", "scalp_c"):
        n = all_n[profile]
        if n == 0 and profile.startswith("scalp"):
            continue
        wr = (all_wins[profile] / n * 100.0) if n else 0.0
        sh = sharpe(all_rets[profile])
        sh_txt = f"{sh:.2f}" if sh is not None else "n/a"
        print(
            f"{profile:<10}{all_pnl[profile]:>10.2f}{n:>8}{wr:>8.1f}"
            f"{all_fees[profile]:>10.2f}{sh_txt:>10}"
        )


if __name__ == "__main__":
    main()
