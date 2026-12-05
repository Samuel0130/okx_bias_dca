"""Quant stats for YAML BIAS both-sides on OKX / Gate / Bybit."""
from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "backend" / "scripts"))

from research_bias_dca import INITIAL, params_from_yaml, parse_ms, replace, simulate_shared  # noqa: E402
from research_bias_dual_venues import (  # noqa: E402
    gate_funding,
    gate_series,
    load_universe,
    okx_funding,
    okx_series,
)
from research_bias_multi_year import slice_series  # noqa: E402

OUT = ROOT / "data" / "bias_dca_metrics.json"
WINDOWS = {
    "y2025": ("2025-01-01 00:00", "2026-01-01 00:00"),
    "y2026": ("2026-01-01 00:00", "2026-12-03 00:00"),
    "last2y": ("2024-12-05 00:00", "2026-12-03 00:00"),
}
BARS_YEAR = 365.25 * 12
DAYS_YEAR = 365.25


def curve_stats(ts: list[int], eq: list[float], initial: float) -> dict:
    ts_a = np.asarray(ts, dtype=np.int64)
    eq_a = np.asarray(eq, dtype=float)
    if len(eq_a) < 3:
        return {}
    peak = np.maximum.accumulate(eq_a)
    dd = np.divide(peak - eq_a, peak, out=np.zeros_like(eq_a), where=peak > 0)
    max_dd = float(np.max(dd))
    max_dd_abs = float(np.max(peak - eq_a))
    net = float(eq_a[-1] - initial)
    years = max((ts_a[-1] - ts_a[0]) / (DAYS_YEAR * 86_400_000), 1e-9)
    ann = float((eq_a[-1] / initial) ** (1.0 / years) - 1.0) if eq_a[-1] > 0 else 0.0
    r2h = np.diff(eq_a) / eq_a[:-1]
    r2h = r2h[np.isfinite(r2h)]
    sharpe_2h = 0.0
    if len(r2h) > 2 and float(np.std(r2h, ddof=1)) > 0:
        sharpe_2h = float(np.mean(r2h) / np.std(r2h, ddof=1) * np.sqrt(BARS_YEAR))
    last_by_day: dict[str, float] = {}
    for t, e in zip(ts_a, eq_a, strict=True):
        last_by_day[datetime.fromtimestamp(int(t) / 1000, tz=UTC).strftime("%Y-%m-%d")] = float(e)
    day_eq = np.asarray([last_by_day[k] for k in sorted(last_by_day)], dtype=float)
    dr = np.diff(day_eq) / day_eq[:-1]
    dr = dr[np.isfinite(dr)]
    sharpe_d = 0.0
    sortino_d = 0.0
    vol_d = 0.0
    if len(dr) > 2:
        vol_d = float(np.std(dr, ddof=1) * np.sqrt(DAYS_YEAR))
        if vol_d > 0:
            sharpe_d = float(np.mean(dr) / np.std(dr, ddof=1) * np.sqrt(DAYS_YEAR))
        down = dr[dr < 0]
        if len(down) > 1 and float(np.std(down, ddof=1)) > 0:
            sortino_d = float(np.mean(dr) / np.std(down, ddof=1) * np.sqrt(DAYS_YEAR))
    underwater = dd > 1e-12
    longest = cur = 0
    for flag in underwater:
        cur = cur + 1 if flag else 0
        longest = max(longest, cur)
    return {
        "years": round(years, 4),
        "annReturnPct": round(ann * 100, 2),
        "maxDdPct": round(max_dd * 100, 2),
        "maxDdUsdt": round(max_dd_abs, 2),
        "netProfitUsdt": round(net, 2),
        "recoveryFactor": round(net / max_dd_abs, 3) if max_dd_abs > 0 else 0.0,
        "calmar": round(ann / max_dd, 3) if max_dd > 0 else 0.0,
        "sharpe2h": round(sharpe_2h, 3),
        "sharpeDaily": round(sharpe_d, 3),
        "sortinoDaily": round(sortino_d, 3),
        "volDailyPct": round(vol_d * 100, 2),
        "maxDdBars": int(longest),
        "maxDdDays": round(longest * 2 / 24, 1),
        "days": int(len(day_eq)),
    }


def main() -> None:
    start_ms = parse_ms("2023-12-01 00:00")
    end_ms = parse_ms("2026-12-03 00:00")
    okx_u = load_universe(ROOT / "data" / "bias_dca_multi_year.json")
    gate_u = load_universe(ROOT / "data" / "bias_dca_gate.json")
    coins = {
        coin
        for universe in (okx_u, gate_u)
        for month, names in universe.items()
        if month >= "2024-12"
        for coin in names
    }
    SIZE_CAP = {"okx": 50_000.0, "gate": 15_000.0}
    base = replace(params_from_yaml(), name="both", both_sides=True, dual_hold=False, filter_tf="")
    print(
        f"params persist_bars={base.persist_bars} compound={base.compound} "
        f"lev={base.leverage} th={base.bias_th} tp={base.tp_pct} gap={base.gap_pct} "
        f"size_cap={SIZE_CAP}",
        flush=True,
    )
    print("load caches", flush=True)
    packs = [
        ("okx", okx_series(coins, start_ms, end_ms), okx_u, okx_funding),
        ("gate", gate_series(coins, start_ms, end_ms), gate_u, gate_funding),
    ]
    rows = []
    for name, data, universe, fund_fn in packs:
        print(f"{name} series={len(data)}", flush=True)
        funding = fund_fn(set(data), start_ms, end_ms)
        for window_name, (w_start, w_end) in WINDOWS.items():
            w0, w1 = parse_ms(w_start), parse_ms(w_end)
            series = slice_series(data, w0, w1)
            if len(series) < 2:
                print(f"skip {name} {window_name}", flush=True)
                continue
            params = replace(base, size_equity_cap=SIZE_CAP[name])
            stats = simulate_shared(
                series, params, record_curve=True, universe_by_month=universe, funding=funding
            )
            curve = curve_stats(stats.pop("curveTs"), stats.pop("curveEq"), INITIAL)
            stats.pop("perCoin", None)
            row = {
                "venue": name,
                "window": window_name,
                "variant": "both",
                "sizeEquityCap": SIZE_CAP[name],
                **stats,
                **curve,
            }
            # curve_stats overwrites maxDdPct from MTM path; keep simulate's if present
            row["maxDdPct"] = curve.get("maxDdPct", stats.get("maxDdPct"))
            rows.append(row)
            print(
                f"{name:5} {window_name:10} ret={row['returnPct']:+8.2f}% "
                f"ann={row.get('annReturnPct', 0):+8.2f}% dd={row['maxDdPct']:6.2f}% "
                f"pf={row.get('profitFactor', 0):5.2f} payoff={row.get('payoff', 0):5.2f} "
                f"sharpeD={row.get('sharpeDaily', 0):6.2f} rec={row.get('recoveryFactor', 0):6.2f} "
                f"calmar={row.get('calmar', 0):6.2f} n={row['trades']}",
                flush=True,
            )
    payload = {
        "generatedAt": datetime.now(UTC).isoformat(),
        "mode": "both_sides_quant_metrics_size_cap",
        "sizeEquityCap": SIZE_CAP,
        "rf": 0.0,
        "sharpe": "daily last-equity returns, 365.25; 2h bars 365.25*12",
        "recoveryFactor": "netProfit / maxDrawdownUSDT",
        "calmar": "annualizedReturn / maxDd",
        "payoff": "avgWin / avgLoss",
        "profitFactor": "sumWin / abs(sumLoss)",
        "results": rows,
    }
    OUT.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"wrote {OUT}", flush=True)


if __name__ == "__main__":
    main()
