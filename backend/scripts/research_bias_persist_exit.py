"""Local-only: YAML BIAS book vs persist/time-stop exits.

Uses cached OKX 5m under data/backtest_week/candles_5m. No remote IO.
"""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "backend" / "scripts"))

from research_bias_dca import (  # noqa: E402
    INITIAL,
    aggregate,
    load_5m,
    params_from_yaml,
    parse_ms,
    simulate_shared,
)

OUT = ROOT / "data" / "bias_persist_exit.json"
COINS = ("SOL", "XRP", "ZEC", "PEPE", "DOGE")
WINDOWS = {
    "year": ("2025-11-01 00:00", "2026-12-02 00:00"),
    "sep_dec": ("2026-09-01 00:00", "2026-12-02 00:00"),
    "nov": ("2026-11-01 00:00", "2026-12-02 00:00"),
}


def load_series(start: str, end: str) -> dict[str, tuple[np.ndarray, ...]]:
    w0, w1 = parse_ms(start), parse_ms(end)
    series: dict[str, tuple[np.ndarray, ...]] = {}
    for coin in COINS:
        try:
            bars = load_5m(coin, w0, w1)
        except (FileNotFoundError, RuntimeError) as exc:
            print(f"skip {coin}: {exc}", flush=True)
            continue
        series[coin] = aggregate(*bars, 24)
        print(
            f"load {coin} 5m={len(bars[0])} 2h={len(series[coin][0])} "
            f"{datetime.fromtimestamp(int(series[coin][0][0]) / 1000, tz=UTC):%Y-%m-%d} -> "
            f"{datetime.fromtimestamp(int(series[coin][0][-1]) / 1000, tz=UTC):%Y-%m-%d}",
            flush=True,
        )
    return series


def compact(stats: dict) -> dict:
    return {
        "ret": stats["returnPct"],
        "dd": stats["maxDdPct"],
        "n": stats["trades"],
        "wr": stats["winRate"],
        "liq": stats["liquidations"],
        "end": stats["finalEquity"],
        "fees": stats["fees"],
        "perCoin": {
            coin: {
                "pnl": part["pnl"],
                "n": part["trades"],
                "liq": part["liquidations"],
            }
            for coin, part in stats["perCoin"].items()
        },
    }


def main() -> None:
    base = replace(params_from_yaml(), name="both", both_sides=True, compound=True)
    variants = (
        replace(base, name="baseline", persist_bars=0, max_hold_bars=0),
        replace(base, name="persist_1x2h", persist_bars=1, max_hold_bars=0),
        replace(base, name="persist_2x2h", persist_bars=2, max_hold_bars=0),
        replace(base, name="hold_6x2h", persist_bars=0, max_hold_bars=6),
        replace(base, name="persist1_hold6", persist_bars=1, max_hold_bars=6),
    )
    rows = []
    print(
        f"yaml lev={base.leverage} gap={base.gap_pct} tp={base.tp_pct} "
        f"th={base.bias_th} max={base.max_orders} compound={base.compound}",
        flush=True,
    )
    for window, (start, end) in WINDOWS.items():
        print(f"\n=== {window} {start} -> {end} ===", flush=True)
        series = load_series(start, end)
        if len(series) < 2:
            continue
        for params in variants:
            stats = simulate_shared(series, params)
            row = {"window": window, "variant": params.name, **compact(stats)}
            rows.append(row)
            print(
                f"{params.name:16} ret={stats['returnPct']:+7.2f}% "
                f"dd={stats['maxDdPct']:6.2f}% n={stats['trades']:5} "
                f"wr={stats['winRate']:5.1f}% liq={stats['liquidations']:4} "
                f"end={stats['finalEquity']:.1f}",
                flush=True,
            )
            for coin, part in stats["perCoin"].items():
                print(
                    f"  {coin:4} pnl={part['pnl']:+8.2f} n={part['trades']:4} "
                    f"liq={part['liquidations']}",
                    flush=True,
                )
    payload = {
        "generatedAt": datetime.now(UTC).isoformat(),
        "note": (
            "persist_Nx2h: after entry, if the same-side extreme BIAS is still "
            "on for N completed 2h bars, flatten. 1x2h is the closest analogue "
            "to a 1h persist on this 2h signal. hold_6x2h = 12h time stop."
        ),
        "coins": list(COINS),
        "results": rows,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\nwrote {OUT}", flush=True)


if __name__ == "__main__":
    main()
