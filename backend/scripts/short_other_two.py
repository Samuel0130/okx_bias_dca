"""把短线、回踩换成做空镜像，波差可保持做多。走完整引擎（trail、掉榜、强平、手续费）。

做空实现：1m 路径绕入榜价翻转，现有做多引擎变成「等反弹再空」。
不改 yaml、不碰模拟盘。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ["BACKTEST_OFFLINE"] = "1"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.config.loader import STRATEGY_PROFILES, load_strategy_config
from backtest_week import CONFIG, WeekBacktest, load_market, resolve_window

RANKINGS = [
    ("前3（校准榜）", {"ranking_skip": 0, "ranking_limit": 3, "ranking_hold_limit": 10}),
    ("yaml 第4-10", {"ranking_skip": 3, "ranking_limit": 10, "ranking_hold_limit": 10}),
]

BOOKS = [
    ("三套都做多", set()),
    ("短线+回踩做空，波差仍多", {"short", "pullback"}),
    ("三套都做空", {"short", "wave", "pullback"}),
]


def fmt(row: dict) -> str:
    return (
        f"{float(row['pnlPct']):>+8.2f}%  "
        f"笔{int(row['trades']):>4}  "
        f"胜{float(row['winRate']):>5.1f}%  "
        f"回撤{float(row['maxDrawdownPct']):>6.2f}%  "
        f"均笔{float(row['avgPnl']):>+7.3f}U"
    )


def run_book(market, ranking_ov: dict, invert: set[str]) -> dict:
    configs = {}
    for profile in STRATEGY_PROFILES:
        configs[profile] = load_strategy_config(CONFIG, profile).model_copy(update=ranking_ov)
    bt = WeekBacktest(market, configs=configs, quiet=True, invert_profiles=invert)
    return bt.run(write_out=False)


def main() -> None:
    windows = [
        ("样本外 07-17→07-24", "2026-07-24 18:15"),
        ("样本外 08-07→08-14", "2026-08-14 18:15"),
        ("调参周 08-14→08-21", "2026-08-21 18:15"),
    ]
    for wlabel, end in windows:
        start, end_ms = resolve_window(end, 7)
        market = load_market(start, end_ms, quiet=True)
        print(f"\n======== {wlabel}  {len(market.stamps)} 根 15m ========")
        for rlabel, rov in RANKINGS:
            print(f"\n--- 选币 {rlabel} ---")
            print(f"{'组合':<28}{'短线':<48}{'波差':<48}{'回踩'}")
            for blabel, invert in BOOKS:
                result = run_book(market, rov, invert)
                by_id = {row["id"]: row for row in result["profiles"]}
                cells = [fmt(by_id[p]) for p in STRATEGY_PROFILES]
                print(f"{blabel:<28}{cells[0]:<48}{cells[1]:<48}{cells[2]}")


if __name__ == "__main__":
    main()
