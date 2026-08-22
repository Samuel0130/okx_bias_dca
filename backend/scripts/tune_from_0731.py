"""从 07-31 起的三周做多必须周周为正，再用 07-17 / 07-24 验证。

约束：短线、波差、回踩各自在
  07-31→08-07、08-07→08-14、08-14→08-21
三周收益都 > 0。不改模拟盘进程，只找参数。
"""

from __future__ import annotations

import itertools
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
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
OUT = Path(r"C:/Users/jinto/Desktop/okx_dca/data/tune_from_0731.json")

_MARKETS: dict[str, object] = {}


def get_market(end: str):
    if end not in _MARKETS:
        start, end_ms = resolve_window(end, 7)
        _MARKETS[end] = load_market(start, end_ms, quiet=True)
    return _MARKETS[end]


def eval_weeks(profile: str, ov: dict, weeks: list[tuple[str, str]]) -> dict[str, dict]:
    out = {}
    for label, end in weeks:
        out[label] = evaluate(get_market(end), label, profile, ov)
    return out


def job(payload: tuple) -> dict:
    name, profile, ov = payload
    tuned = eval_weeks(profile, ov, TUNE)
    pnls = [tuned[label]["pnlPct"] for label, _ in TUNE]
    return {
        "name": name,
        "profile": profile,
        "ov": ov,
        "tune": {label: tuned[label]["pnlPct"] for label, _ in TUNE},
        "trades": {label: tuned[label]["trades"] for label, _ in TUNE},
        "dd": {label: tuned[label]["maxDd"] for label, _ in TUNE},
        "min_tune": min(pnls),
        "sum_tune": sum(pnls),
        "all_green": all(p > 0 for p in pnls),
    }


def rankings() -> list[tuple[str, dict]]:
    return [
        ("前3", {"ranking_skip": 0, "ranking_limit": 3, "ranking_hold_limit": 10}),
        ("跳过最热1·做2-3", {"ranking_skip": 1, "ranking_limit": 3, "ranking_hold_limit": 10}),
        ("跳过最热1·做2-5", {"ranking_skip": 1, "ranking_limit": 5, "ranking_hold_limit": 10}),
    ]


def trail_off() -> dict:
    return {**BASE_FIX, "take_profit_trail_min_levels": 99, "time_stop_after_minutes": 0}


def short_pullback_grid() -> list[tuple[str, str, dict]]:
    rows = []
    for rank_name, rank in rankings():
        for pb, tp, sl, hold in itertools.product(
            ("2.00", "2.50", "3.00"),
            ("1.50", "2.00", "2.50"),
            ("3.00", "4.00"),
            (15, 30),
        ):
            ov = {
                **trail_off(),
                **rank,
                "entry_mode": "pullback_on_rank",
                "pullback_pct": pb,
                "pullback_timeout_minutes": 60,
                "take_profit_target_net_pct": tp,
                "take_profit_target_pct": tp,
                "take_profit_trail_pct": tp,
                "stop_loss_max_avg_drawdown_pct": sl,
                "max_hold_minutes": hold,
                "max_levels": 1,
                "max_levels_per_instrument": 1,
                "margin_pct_per_level": "2.00",
                "total_margin_pct": "2.00",
            }
            name = f"{rank_name} 回踩{pb} TP{tp} SL{sl} 持有{hold} 无trail"
            rows.append((name, "short", dict(ov)))
            rows.append((name, "pullback", dict(ov)))
    return rows


def wave_grid() -> list[tuple[str, str, dict]]:
    rows = []
    for rank_name, rank in rankings():
        for pb, gap, tp, sl, hold in itertools.product(
            ("2.00", "2.50"),
            ("2.00", "3.00"),
            ("2.00", "2.50"),
            ("3.00", "4.00"),
            (30, 60),
        ):
            ov = {
                **trail_off(),
                **rank,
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
            name = f"{rank_name} 回踩{pb} 波差{gap} TP{tp} SL{sl} 持有{hold} 无trail"
            rows.append((name, "wave", ov))
    return rows


def pick_best(rows: list[dict]) -> dict | None:
    pool = sorted(rows, key=lambda r: (r["all_green"], r["min_tune"], r["sum_tune"]), reverse=True)
    return pool[0] if pool else None


def main() -> None:
    jobs = short_pullback_grid() + wave_grid()
    print(f"候选 {len(jobs)} 组 × 调参三周，进程池评估", flush=True)
    results: list[dict] = []
    workers = min(4, os.cpu_count() or 2)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(job, item): item[0] for item in jobs}
        done = 0
        for fut in as_completed(futs):
            rec = fut.result()
            results.append(rec)
            done += 1
            if rec["all_green"] or done % 25 == 0:
                t = rec["tune"]
                mark = "OK" if rec["all_green"] else ""
                print(
                    f"  {done}/{len(jobs)} {rec['profile']:<8} min={rec['min_tune']:+.2f}  "
                    f"07-31 {t['07-31']:+.2f} 08-07 {t['08-07']:+.2f} 08-14 {t['08-14']:+.2f}  "
                    f"{rec['name'][:48]} {mark}",
                    flush=True,
                )

    by_p = {p: [r for r in results if r["profile"] == p] for p in ("short", "wave", "pullback")}
    chosen = {}
    for profile, rows in by_p.items():
        best = pick_best(rows)
        chosen[profile] = best
        green_n = sum(1 for r in rows if r["all_green"])
        print(f"\n=== {profile}  三周都正 {green_n}/{len(rows)} ===")
        if best is None:
            continue
        tag = "[三周都正] " if best["all_green"] else "[未全正，取最差周最好] "
        print(f"选中 {tag}{best['name']}")
        print(
            f"  调参  07-31 {best['tune']['07-31']:+.2f}%  "
            f"08-07 {best['tune']['08-07']:+.2f}%  "
            f"08-14 {best['tune']['08-14']:+.2f}%  min {best['min_tune']:+.2f}%"
        )

    print("\n=== 样本外 07-17 / 07-24 ===")
    oos_report = {}
    for profile, best in chosen.items():
        if best is None:
            continue
        oos = eval_weeks(profile, best["ov"], OOS)
        oos_report[profile] = {k: v["pnlPct"] for k, v in oos.items()}
        ok = oos["07-17"]["pnlPct"] > 0 and oos["07-24"]["pnlPct"] > 0
        print(
            f"{profile:<8} 07-17 {oos['07-17']['pnlPct']:+.2f}% ({oos['07-17']['trades']}笔)  "
            f"07-24 {oos['07-24']['pnlPct']:+.2f}% ({oos['07-24']['trades']}笔)  "
            f"{'都正' if ok else '未过验证'}"
        )

    payload = {
        "chosen": {
            k: ({kk: vv for kk, vv in v.items()} if v else None) for k, v in chosen.items()
        },
        "oos": oos_report,
        "green_counts": {p: sum(1 for r in rows if r["all_green"]) for p, rows in by_p.items()},
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\n写入 {OUT}")


if __name__ == "__main__":
    main()
