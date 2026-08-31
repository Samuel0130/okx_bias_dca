"""Compare live vs backtest for the same window since ledger reset.

Runs three improvements:
1. Live ranking_snapshots as backtest rank source
2. Probabilistic fill (touch / limit)
3. Pairwise alignment on (profile, inst_id, 15m candle)
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.config.loader import STRATEGY_PROFILES, load_strategy_config

from backtest_week import (
    CONFIG,
    LIMIT_FILL_PROB,
    SLIPPAGE_PCT,
    TOUCH_FILL_PROB,
    WeekBacktest,
    align_15m,
    load_live_rank_cache,
    load_market,
    parse_dt_ms,
    parse_ts,
)

LIVE_RESET = "2026-08-30 06:24:00"
BT_END = "2026-08-31 07:15"
DATA = Path(__file__).resolve().parents[2] / "data"
RANKS_PATH = DATA / "live_ranks_window.json"
CYCLES_PATH = DATA / "live_cycles_window.json"
OUT = DATA / "live_vs_bt_window.json"


def window_ms() -> tuple[int, int]:
    end = parse_ts(BT_END)
    reset_ms = int(
        datetime.strptime(LIVE_RESET, "%Y-%m-%d %H:%M:%S")
        .replace(tzinfo=timezone.utc)
        .timestamp()
        * 1000
    )
    start = align_15m(reset_ms)
    return start, end


def load_live_cycles() -> tuple[list[dict], dict]:
    if not CYCLES_PATH.exists():
        raise FileNotFoundError(f"missing {CYCLES_PATH}; run _tmp_export_live_window.py first")
    payload = json.loads(CYCLES_PATH.read_text(encoding="utf-8"))
    cycles = payload["cycles"]
    snap_candle: dict[str, int] = {}
    if RANKS_PATH.exists():
        ranks = json.loads(RANKS_PATH.read_text(encoding="utf-8"))
        for snap in ranks.get("snapshots") or []:
            snap_candle[snap["id"]] = parse_dt_ms(snap["candle_open_at"])
    stats = summarize_live(cycles)
    return cycles, stats


def summarize_live(cycles: list[dict]) -> dict:
    profiles: dict[str, dict] = {}
    for profile in STRATEGY_PROFILES:
        rows = [c for c in cycles if c["profile"] == profile]
        filled = [c for c in rows if c.get("filled")]
        profiles[profile] = {
            "pnl": round(sum(float(c.get("realized_pnl") or 0) for c in filled), 2),
            "filled": len(filled),
            "created": len(rows),
        }
    totals = Counter(c.get("close_reason") for c in cycles)
    filled_n = sum(1 for c in cycles if c.get("filled"))
    return {
        "window": {"start": LIVE_RESET, "end": "2026-08-31 07:26 UTC"},
        "profiles": profiles,
        "totals": {
            "cycles_created": len(cycles),
            "filled": filled_n,
            "fill_rate_pct": round(filled_n / len(cycles) * 100, 2) if cycles else 0,
            "close_reasons": dict(totals),
        },
    }


def cycle_key(row: dict, snap_candle: dict[str, int] | None = None) -> tuple[str, str, int] | None:
    profile = row.get("profile")
    inst = row.get("inst_id")
    if not profile or not inst:
        return None
    candle_ms = row.get("candle_ms")
    if candle_ms is None and snap_candle and row.get("ranking_snapshot_id"):
        candle_ms = snap_candle.get(row["ranking_snapshot_id"])
    if candle_ms is None:
        started = row.get("started_at") or row.get("watch_ms")
        if started is None:
            return None
        if isinstance(started, int):
            candle_ms = align_15m(started)
        else:
            candle_ms = parse_dt_ms(str(started))
    else:
        candle_ms = align_15m(int(candle_ms))
    return profile, inst, candle_ms


def build_live_keys(cycles: list[dict], snap_candle: dict[str, int]) -> dict[tuple, dict]:
    out: dict[tuple, dict] = {}
    for row in cycles:
        candle_ms = snap_candle.get(row.get("ranking_snapshot_id") or "")
        if candle_ms is None:
            candle_ms = parse_dt_ms(str(row.get("started_at")))
        key = (row["profile"], row["inst_id"], align_15m(candle_ms))
        out[key] = {**row, "candle_ms": align_15m(candle_ms)}
    return out


def build_bt_keys(bt: dict) -> dict[tuple, dict]:
    out: dict[tuple, dict] = {}
    for row in bt.get("cycleRows") or []:
        key = cycle_key(row)
        if key is None:
            continue
        out[key] = row
    return out


def align_cycles(live_keys: dict[tuple, dict], bt_keys: dict[tuple, dict]) -> dict:
    live_set = set(live_keys)
    bt_set = set(bt_keys)
    matched = live_set & bt_set
    live_only = live_set - bt_set
    bt_only = bt_set - live_set

    fill_agree = 0
    fill_mismatch = 0
    mismatch_samples: list[dict] = []
    for key in sorted(matched):
        live_f = bool(live_keys[key].get("filled"))
        bt_f = bool(bt_keys[key].get("filled"))
        if live_f == bt_f:
            fill_agree += 1
        else:
            fill_mismatch += 1
            if len(mismatch_samples) < 30:
                mismatch_samples.append(
                    {
                        "key": {"profile": key[0], "inst_id": key[1], "candle_ms": key[2]},
                        "live_filled": live_f,
                        "bt_filled": bt_f,
                        "live_reason": live_keys[key].get("close_reason"),
                        "bt_reason": bt_keys[key].get("close_reason"),
                        "live_anchor": live_keys[key].get("anchor_price"),
                        "bt_anchor": bt_keys[key].get("anchor_price"),
                    }
                )

    return {
        "matched": len(matched),
        "live_only": len(live_only),
        "bt_only": len(bt_only),
        "fill_agree": fill_agree,
        "fill_mismatch": fill_mismatch,
        "fill_agree_pct": round(fill_agree / len(matched) * 100, 1) if matched else 0,
        "live_only_samples": [
            {"profile": k[0], "inst_id": k[1], "candle_ms": k[2], **{x: live_keys[k].get(x) for x in ("filled", "close_reason", "anchor_price")}}
            for k in sorted(live_only)[:20]
        ],
        "bt_only_samples": [
            {"profile": k[0], "inst_id": k[1], "candle_ms": k[2], **{x: bt_keys[k].get(x) for x in ("filled", "close_reason", "anchor_price")}}
            for k in sorted(bt_only)[:20]
        ],
        "fill_mismatch_samples": mismatch_samples,
    }


def summarize_bt(bt: dict) -> dict:
    rows = []
    total_pnl = 0.0
    total_trades = 0
    for profile in STRATEGY_PROFILES:
        bt_row = next(r for r in bt["profiles"] if r["id"] == profile)
        pnl = float(bt_row["pnl"])
        trades = int(bt_row["trades"])
        total_pnl += pnl
        total_trades += trades
        rows.append(
            {
                "profile": profile,
                "pnl": round(pnl, 2),
                "trades": trades,
                "reasons": bt_row["reasons"],
            }
        )
    cycle_rows = bt.get("cycleRows") or []
    created = len(cycle_rows)
    filled = sum(1 for r in cycle_rows if r.get("filled"))
    timeouts = sum(1 for r in cycle_rows if r.get("close_reason") == "pullback_timeout")
    return {
        "rows": rows,
        "total_pnl": round(total_pnl, 2),
        "total_trades": total_trades,
        "cycles_created": created,
        "filled": filled,
        "fill_rate_pct": round(filled / created * 100, 2) if created else 0,
        "pullback_timeout": timeouts,
        "rank_source": bt.get("rankSource"),
        "touch_fill_prob": bt.get("touchFillProb"),
        "limit_fill_prob": bt.get("limitFillProb"),
        "slippage_pct": bt.get("slippagePct"),
    }


def compare_live_bt(live_stats: dict, bt_summary: dict) -> dict:
    rows = []
    live_total_pnl = 0.0
    bt_total_pnl = 0.0
    live_total_trades = 0
    bt_total_trades = 0
    for profile in STRATEGY_PROFILES:
        live = live_stats["profiles"][profile]
        bt_row = next(r for r in bt_summary["rows"] if r["profile"] == profile)
        live_pnl = float(live["pnl"])
        bt_pnl = float(bt_row["pnl"])
        live_tr = int(live["filled"])
        bt_tr = int(bt_row["trades"])
        live_total_pnl += live_pnl
        bt_total_pnl += bt_pnl
        live_total_trades += live_tr
        bt_total_trades += bt_tr
        rows.append(
            {
                "profile": profile,
                "live_pnl": live_pnl,
                "bt_pnl": bt_pnl,
                "pnl_diff": round(live_pnl - bt_pnl, 2),
                "live_trades": live_tr,
                "bt_trades": bt_tr,
                "trade_diff": live_tr - bt_tr,
                "bt_reasons": bt_row["reasons"],
            }
        )
    return {
        "rows": rows,
        "live_total_pnl": round(live_total_pnl, 2),
        "bt_total_pnl": round(bt_total_pnl, 2),
        "total_pnl_diff": round(live_total_pnl - bt_total_pnl, 2),
        "live_total_trades": live_total_trades,
        "bt_total_trades": bt_total_trades,
        "live_fill_rate": live_stats["totals"]["fill_rate_pct"],
        "bt_fill_rate": bt_summary["fill_rate_pct"],
    }


def run_variant(
    start: int,
    end: int,
    *,
    rank_source: str,
    live_rank_cache=None,
    touch_prob: str | None = None,
    limit_prob: str | None = None,
    slippage: str | None = None,
    entry_order_type: str | None = None,
) -> dict:
    old_touch = os.environ.get("BACKTEST_TOUCH_FILL_PROB")
    old_limit = os.environ.get("BACKTEST_LIMIT_FILL_PROB")
    old_slip = os.environ.get("BACKTEST_SLIPPAGE_PCT")
    try:
        if touch_prob is not None:
            os.environ["BACKTEST_TOUCH_FILL_PROB"] = touch_prob
        if limit_prob is not None:
            os.environ["BACKTEST_LIMIT_FILL_PROB"] = limit_prob
        if slippage is not None:
            os.environ["BACKTEST_SLIPPAGE_PCT"] = slippage

        # Reload module-level constants used at import time in WeekBacktest paths
        import backtest_week as bw

        if touch_prob is not None:
            bw.TOUCH_FILL_PROB = bw.D(touch_prob)
        if limit_prob is not None:
            bw.LIMIT_FILL_PROB = bw.D(limit_prob)
        if slippage is not None:
            bw.SLIPPAGE_PCT = bw.D(slippage)

        market = load_market(
            start,
            end,
            quiet=True,
            rank_cache=live_rank_cache,
            rank_source=rank_source,
        )
        configs = {p: load_strategy_config(CONFIG, p) for p in STRATEGY_PROFILES}
        if entry_order_type:
            for cfg in configs.values():
                cfg.entry_order_type = entry_order_type
        bt = WeekBacktest(market, configs=configs, quiet=True)
        return bt.run(write_out=False)
    finally:
        for key, val in (
            ("BACKTEST_TOUCH_FILL_PROB", old_touch),
            ("BACKTEST_LIMIT_FILL_PROB", old_limit),
            ("BACKTEST_SLIPPAGE_PCT", old_slip),
        ):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


def main() -> None:
    start, end = window_ms()
    print(f"Window: {datetime.fromtimestamp(start/1000, tz=timezone.utc)} -> "
          f"{datetime.fromtimestamp(end/1000, tz=timezone.utc)} UTC")

    live_cycles, live_stats = load_live_cycles()
    snap_candle = {}
    live_rank_cache = None
    if RANKS_PATH.exists():
        live_rank_cache, _ = load_live_rank_cache(RANKS_PATH)
        ranks = json.loads(RANKS_PATH.read_text(encoding="utf-8"))
        for snap in ranks.get("snapshots") or []:
            snap_candle[snap["id"]] = parse_dt_ms(snap["candle_open_at"])
        print(f"Live ranks: {len(live_rank_cache)} snapshots")
    else:
        print("WARN: no live ranks file; live-rank scenarios skipped")

    live_keys = build_live_keys(live_cycles, snap_candle)
    live_fill_rate = live_stats["totals"]["fill_rate_pct"]
    touch_calibrated = f"{max(0.05, min(0.95, live_fill_rate / 100)):.2f}"

    scenarios = [
        {
            "id": "rebuilt_baseline",
            "label": "K线重建榜 + 触价100%",
            "rank_source": "rebuilt",
            "live_rank_cache": None,
        },
        {
            "id": "live_ranks",
            "label": "实盘榜 + 触价100%",
            "rank_source": "live_snapshots",
            "live_rank_cache": live_rank_cache,
        },
        {
            "id": "live_ranks_touch_prob",
            "label": f"实盘榜 + 市价触价概率 {touch_calibrated}",
            "rank_source": "live_snapshots",
            "live_rank_cache": live_rank_cache,
            "touch_prob": touch_calibrated,
        },
        {
            "id": "live_ranks_limit_prob",
            "label": f"实盘榜 + 限价成交概率 {touch_calibrated}",
            "rank_source": "live_snapshots",
            "live_rank_cache": live_rank_cache,
            "limit_prob": touch_calibrated,
            "entry_order_type": "limit",
        },
    ]

    results = []
    for sc in scenarios:
        if sc.get("live_rank_cache") is None and sc["rank_source"] != "rebuilt":
            continue
        print(f"\n>>> {sc['label']}", flush=True)
        bt = run_variant(
            start,
            end,
            rank_source=sc["rank_source"],
            live_rank_cache=sc.get("live_rank_cache"),
            touch_prob=sc.get("touch_prob"),
            limit_prob=sc.get("limit_prob"),
            slippage=os.environ.get("BACKTEST_SLIPPAGE_PCT", "0"),
            entry_order_type=sc.get("entry_order_type"),
        )
        bt_summary = summarize_bt(bt)
        cmp = compare_live_bt(live_stats, bt_summary)
        alignment = align_cycles(live_keys, build_bt_keys(bt))
        row = {
            "id": sc["id"],
            "label": sc["label"],
            "backtest": bt_summary,
            "compare": cmp,
            "alignment": alignment,
        }
        results.append(row)
        print(
            f"  PnL live {cmp['live_total_pnl']:+.1f} vs bt {cmp['bt_total_pnl']:+.1f} "
            f"| trades {cmp['live_total_trades']} vs {cmp['bt_total_trades']} "
            f"| fill% {cmp['live_fill_rate']:.1f} vs {cmp['bt_fill_rate']:.1f}"
        )
        print(
            f"  align matched={alignment['matched']} live_only={alignment['live_only']} "
            f"bt_only={alignment['bt_only']} fill_agree={alignment['fill_agree']} "
            f"({alignment['fill_agree_pct']:.1f}%)"
        )

    payload = {
        "live": live_stats,
        "live_cycle_count": len(live_cycles),
        "env": {
            "slippage_pct": str(SLIPPAGE_PCT),
            "touch_fill_prob_default": str(TOUCH_FILL_PROB),
            "limit_fill_prob_default": str(LIMIT_FILL_PROB),
            "touch_calibrated_from_live": touch_calibrated,
        },
        "scenarios": results,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== 场景对比 ===")
    print(f"{'场景':<28}{'实盘PnL':>9}{'回测PnL':>9}{'笔数L/B':>10}{'转化L/B':>12}{'对齐/一致':>12}")
    for r in results:
        c = r["compare"]
        a = r["alignment"]
        print(
            f"{r['id']:<28}"
            f"{c['live_total_pnl']:>9.1f}{c['bt_total_pnl']:>9.1f}"
            f"{c['live_total_trades']:>4}/{c['bt_total_trades']:<4}"
            f"{c['live_fill_rate']:>5.1f}%/{c['bt_fill_rate']:<5.1f}%"
            f"{a['matched']:>4}/{a['fill_agree']:<4}"
        )
    print(f"\n写入 {OUT}")


if __name__ == "__main__":
    main()
