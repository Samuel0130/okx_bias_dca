"""五周完整复跑：短线 / 波差 / 回踩，做多与做空镜像，两套选币。

不改 yaml、不写回测结果到 week_backtest.json。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ["BACKTEST_OFFLINE"] = "1"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.config.loader import STRATEGY_PROFILES, load_strategy_config
from backtest_week import CONFIG, WeekBacktest, load_market, resolve_window

WINDOWS = [
    ("07-17→07-24", "2026-07-24 18:15"),
    ("07-24→07-31", "2026-07-31 18:15"),
    ("07-31→08-07", "2026-08-07 18:15"),
    ("08-07→08-14", "2026-08-14 18:15"),
    ("08-14→08-21", "2026-08-21 18:15"),
]
RANKINGS = [
    ("前3", {"ranking_skip": 0, "ranking_limit": 3, "ranking_hold_limit": 10}),
    ("第4-10", {"ranking_skip": 3, "ranking_limit": 10, "ranking_hold_limit": 10}),
]
SIDES = [("做多", set()), ("做空", {"short", "wave", "pullback"})]
OUT = Path(r"C:/Users/jinto/Desktop/okx_dca/data/five_week_rerun.json")


def run_book(market, ranking_ov: dict, invert: set[str]) -> dict:
    configs = {
        p: load_strategy_config(CONFIG, p).model_copy(update=ranking_ov) for p in STRATEGY_PROFILES
    }
    bt = WeekBacktest(market, configs=configs, quiet=True, invert_profiles=invert)
    return bt.run(write_out=False)


def slim(row: dict) -> dict:
    return {
        "id": row["id"],
        "label": row["label"],
        "pnlPct": round(float(row["pnlPct"]), 2),
        "trades": int(row["trades"]),
        "winRate": round(float(row["winRate"]), 1),
        "maxDd": round(float(row["maxDrawdownPct"]), 2),
        "avgPnl": round(float(row["avgPnl"]), 3),
        "fees": round(float(row["fees"]), 1),
    }


def main() -> None:
    dump = []
    print(
        f"{'窗口':<14}{'榜':<8}{'方向':<6}"
        f"{'短线%':>9}{'波差%':>9}{'回踩%':>9}"
        f"{'短线笔':>8}{'波差笔':>8}{'回踩笔':>8}"
        f"{'短线回撤':>9}{'波差回撤':>9}{'回踩回撤':>9}"
    )
    for wlabel, end in WINDOWS:
        start, end_ms = resolve_window(end, 7)
        market = load_market(start, end_ms, quiet=True)
        for rlabel, rov in RANKINGS:
            for slabel, invert in SIDES:
                result = run_book(market, rov, invert)
                by_id = {row["id"]: slim(row) for row in result["profiles"]}
                rec = {
                    "window": wlabel,
                    "ranking": rlabel,
                    "side": slabel,
                    "bars15": len(market.stamps),
                    "profiles": by_id,
                }
                dump.append(rec)
                s, w, p = by_id["short"], by_id["wave"], by_id["pullback"]
                print(
                    f"{wlabel:<14}{rlabel:<8}{slabel:<6}"
                    f"{s['pnlPct']:>9.2f}{w['pnlPct']:>9.2f}{p['pnlPct']:>9.2f}"
                    f"{s['trades']:>8}{w['trades']:>8}{p['trades']:>8}"
                    f"{s['maxDd']:>9.2f}{w['maxDd']:>9.2f}{p['maxDd']:>9.2f}",
                    flush=True,
                )
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(dump, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n写入 {OUT}")


if __name__ == "__main__":
    main()
