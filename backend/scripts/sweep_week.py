"""在真实策略引擎上做参数扫描，行情只加载一次。

先用 edge_study.py 定位有边际的信号区域，再用这里在完整引擎（含掉榜强平、
强平线、手续费、逐档 DCA）上验证，避免只在简化 barrier 模型上过拟合。

用法：
    BACKTEST_OFFLINE=1 python backend/scripts/sweep_week.py --stage pullback
"""
from __future__ import annotations

import argparse
import itertools
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config.loader import load_strategy_config
from app.core.decimal_utils import D

from backtest_week import CONFIG, WeekBacktest, load_market, resolve_window


def build_config(profile: str, **overrides):
    config = load_strategy_config(CONFIG, profile)
    return config.model_copy(update=overrides)


def evaluate(market, name: str, profile: str, overrides: dict) -> dict:
    config = build_config(profile, **overrides)
    bt = WeekBacktest(market, configs={profile: config}, quiet=True)
    result = bt.run(write_out=False)
    row = result["profiles"][0]
    return {
        "name": name,
        "pnlPct": float(row["pnlPct"]),
        "trades": row["trades"],
        "winRate": float(row["winRate"]),
        "maxDd": float(row["maxDrawdownPct"]),
        "pf": row["profitFactor"],
        "fees": float(row["fees"]),
        "avg": float(row["avgPnl"]),
        "reasons": row["reasons"],
    }


def print_rows(rows: list[dict]) -> None:
    rows = sorted(rows, key=lambda r: r["pnlPct"], reverse=True)
    print(
        f"\n{'变体':<44}{'收益%':>9}{'笔数':>7}{'胜率%':>8}{'回撤%':>8}{'盈亏比':>8}{'费U':>8}{'均笔U':>8}"
    )
    for r in rows:
        pf = r["pf"]
        pf_txt = "inf" if pf == "inf" else f"{float(pf):.2f}"
        print(
            f"{r['name']:<44}{r['pnlPct']:>9.2f}{r['trades']:>7}{r['winRate']:>8.1f}"
            f"{r['maxDd']:>8.2f}{pf_txt:>8}{r['fees']:>8.1f}{r['avg']:>8.3f}"
        )
    best = rows[0]
    print(f"\n最优：{best['name']}  收益 {best['pnlPct']:.2f}%  退出分布 {best['reasons']}")


# 三个策略共用的修正项：关闭"满档后相对最后一档止损"，改用相对均价止损，
# 这样止损距离不再随入场方式漂移。
BASE_FIX = {
    "enabled": True,
    "stop_loss_after_last_level_pct": "0",
    "take_profit_trail_min_levels": 1,
}


def stage_baseline(market) -> None:
    rows = []
    for profile in ("short", "wave", "pullback"):
        rows.append(evaluate(market, f"{profile} 原始配置", profile, {}))
        rows.append(evaluate(market, f"{profile} 仅修 trail/止损语义", profile, dict(BASE_FIX)))
    print_rows(rows)


def stage_pullback(market) -> None:
    rows = []
    grid = itertools.product(
        ("1.50", "2.00", "2.50", "3.00"),  # 回踩深度
        (30, 60),  # 回踩等待超时
        ("1.00", "1.50", "2.00"),  # 止盈净值
        ("2.00", "3.00", "4.00"),  # 相对均价止损
    )
    for pb, timeout, tp, sl in grid:
        name = f"回踩{pb} 等待{timeout} TP{tp} SL{sl}"
        rows.append(
            evaluate(
                market,
                name,
                "pullback",
                {
                    **BASE_FIX,
                    "entry_mode": "pullback_on_rank",
                    "pullback_pct": pb,
                    "pullback_timeout_minutes": timeout,
                    "take_profit_target_net_pct": tp,
                    "take_profit_target_pct": tp,
                    "stop_loss_max_avg_drawdown_pct": sl,
                    "time_stop_after_minutes": 0,
                    "max_hold_minutes": 120,
                    "max_levels": 1,
                },
            )
        )
    print_rows(rows)


BEST_PULLBACK = {
    "entry_mode": "pullback_on_rank",
    "pullback_pct": "1.50",
    "pullback_timeout_minutes": 60,
    "take_profit_target_net_pct": "2.00",
    "take_profit_target_pct": "2.00",
    "stop_loss_max_avg_drawdown_pct": "2.00",
    "time_stop_after_minutes": 0,
    "max_hold_minutes": 120,
    "max_levels": 1,
    **BASE_FIX,
}


def stage_refine(market) -> None:
    """扩大候选池增加独立样本，再扫持有时间与移动止损。"""
    rows = []
    for limit in (3, 5, 8):
        for hold in (60, 120, 240):
            for trail in ("1.00", "2.00", "3.33"):
                rows.append(
                    evaluate(
                        market,
                        f"前{limit} 持有{hold} trail{trail}",
                        "pullback",
                        {
                            **BEST_PULLBACK,
                            "ranking_limit": limit,
                            "max_hold_minutes": hold,
                            "take_profit_trail_pct": trail,
                        },
                    )
                )
    print_rows(rows)


def stage_split(
    market_a,
    market_b,
    candidates: list[tuple[str, str, dict]],
    market_full=None,
) -> None:
    """同一组参数在前后两个半周分别评估，只认两段都赚的。"""
    header = f"\n{'变体':<40}{'前半%':>9}{'后半%':>9}"
    if market_full is not None:
        header += f"{'整周%':>9}{'笔数':>7}{'回撤%':>8}"
    print(header + f"{'两段都赚':>10}")
    for name, profile, ov in candidates:
        a = evaluate(market_a, name, profile, ov)
        b = evaluate(market_b, name, profile, ov)
        line = f"{name:<40}{a['pnlPct']:>9.2f}{b['pnlPct']:>9.2f}"
        if market_full is not None:
            f = evaluate(market_full, name, profile, ov)
            line += f"{f['pnlPct']:>9.2f}{f['trades']:>7}{f['maxDd']:>8.2f}"
        both = "是" if a["pnlPct"] > 0 and b["pnlPct"] > 0 else "否"
        print(line + f"{both:>10}")


# 短线：浅回踩、小目标、快进快出。
SHORT_CANDIDATES = [
    ("短线 回踩1.0 TP1.0 SL1.5 持有30", "short", {
        **BASE_FIX, "entry_mode": "pullback_on_rank", "pullback_pct": "1.00",
        "pullback_timeout_minutes": 30, "take_profit_target_net_pct": "1.00",
        "take_profit_target_pct": "1.00", "stop_loss_max_avg_drawdown_pct": "1.50",
        "time_stop_after_minutes": 0, "max_hold_minutes": 30, "max_levels": 1,
        "take_profit_trail_pct": "1.00",
    }),
    ("短线 回踩1.0 TP1.5 SL1.5 持有60", "short", {
        **BASE_FIX, "entry_mode": "pullback_on_rank", "pullback_pct": "1.00",
        "pullback_timeout_minutes": 30, "take_profit_target_net_pct": "1.50",
        "take_profit_target_pct": "1.50", "stop_loss_max_avg_drawdown_pct": "1.50",
        "time_stop_after_minutes": 0, "max_hold_minutes": 60, "max_levels": 1,
        "take_profit_trail_pct": "1.50",
    }),
    ("短线 回踩1.5 TP1.5 SL2.0 持有30", "short", {
        **BASE_FIX, "entry_mode": "pullback_on_rank", "pullback_pct": "1.50",
        "pullback_timeout_minutes": 60, "take_profit_target_net_pct": "1.50",
        "take_profit_target_pct": "1.50", "stop_loss_max_avg_drawdown_pct": "2.00",
        "time_stop_after_minutes": 0, "max_hold_minutes": 30, "max_levels": 1,
        "take_profit_trail_pct": "1.50",
    }),
]

# 波差：回踩入场后再按波差加第二/三档，止盈止损都相对持仓均价。
WAVE_CANDIDATES = [
    ("波差 回踩1.5 2档 TP2.0 SL3.0", "wave", {
        **BASE_FIX, "entry_mode": "pullback_on_rank", "pullback_pct": "1.50",
        "pullback_timeout_minutes": 60, "take_profit_target_net_pct": "2.00",
        "take_profit_target_pct": "2.00", "stop_loss_max_avg_drawdown_pct": "3.00",
        "time_stop_after_minutes": 0, "max_hold_minutes": 120, "max_levels": 2,
        "margin_pct_per_level": "1.00", "take_profit_trail_pct": "2.00",
    }),
    ("波差 回踩1.5 3档 TP2.0 SL4.0", "wave", {
        **BASE_FIX, "entry_mode": "pullback_on_rank", "pullback_pct": "1.50",
        "pullback_timeout_minutes": 60, "take_profit_target_net_pct": "2.00",
        "take_profit_target_pct": "2.00", "stop_loss_max_avg_drawdown_pct": "4.00",
        "time_stop_after_minutes": 0, "max_hold_minutes": 180, "max_levels": 3,
        "margin_pct_per_level": "1.00", "take_profit_trail_pct": "2.00",
    }),
    ("波差 回踩2.0 2档 TP2.0 SL3.0", "wave", {
        **BASE_FIX, "entry_mode": "pullback_on_rank", "pullback_pct": "2.00",
        "pullback_timeout_minutes": 60, "take_profit_target_net_pct": "2.00",
        "take_profit_target_pct": "2.00", "stop_loss_max_avg_drawdown_pct": "3.00",
        "time_stop_after_minutes": 0, "max_hold_minutes": 120, "max_levels": 2,
        "margin_pct_per_level": "1.00", "take_profit_trail_pct": "2.00",
    }),
    ("波差 回踩2.0 2档 TP2.0 SL2.5 持有60", "wave", {
        **BASE_FIX, "entry_mode": "pullback_on_rank", "pullback_pct": "2.00",
        "pullback_timeout_minutes": 60, "take_profit_target_net_pct": "2.00",
        "take_profit_target_pct": "2.00", "stop_loss_max_avg_drawdown_pct": "2.50",
        "time_stop_after_minutes": 0, "max_hold_minutes": 60, "max_levels": 2,
        "margin_pct_per_level": "1.00", "take_profit_trail_pct": "2.00",
    }),
    ("波差 回踩2.5 2档 TP2.0 SL3.0 持有60", "wave", {
        **BASE_FIX, "entry_mode": "pullback_on_rank", "pullback_pct": "2.50",
        "pullback_timeout_minutes": 60, "take_profit_target_net_pct": "2.00",
        "take_profit_target_pct": "2.00", "stop_loss_max_avg_drawdown_pct": "3.00",
        "time_stop_after_minutes": 0, "max_hold_minutes": 60, "max_levels": 2,
        "margin_pct_per_level": "1.00", "take_profit_trail_pct": "2.00",
    }),
    ("波差 回踩2.0 2档 波差2.0 TP2.0 SL2.5 持有45", "wave", {
        **BASE_FIX, "entry_mode": "pullback_on_rank", "pullback_pct": "2.00",
        "pullback_timeout_minutes": 60, "take_profit_target_net_pct": "2.00",
        "take_profit_target_pct": "2.00", "stop_loss_max_avg_drawdown_pct": "2.50",
        "time_stop_after_minutes": 0, "max_hold_minutes": 45, "max_levels": 2,
        "margin_pct_per_level": "1.00", "take_profit_trail_pct": "2.00",
        "wave_gap_pct": "2.00",
    }),
    ("波差 回踩1.5 2档 波差2.0 TP2.0 SL2.5 持有30", "wave", {
        **BASE_FIX, "entry_mode": "pullback_on_rank", "pullback_pct": "1.50",
        "pullback_timeout_minutes": 60, "take_profit_target_net_pct": "2.00",
        "take_profit_target_pct": "2.00", "stop_loss_max_avg_drawdown_pct": "2.50",
        "time_stop_after_minutes": 0, "max_hold_minutes": 30, "max_levels": 2,
        "margin_pct_per_level": "1.00", "take_profit_trail_pct": "2.00",
        "wave_gap_pct": "2.00",
    }),
]

PULLBACK_CANDIDATES = [
    (f"回踩 前3 TP2.0 SL2.0 持有{hold} trail{trail}", "pullback", {
        **BEST_PULLBACK, "max_hold_minutes": hold, "take_profit_trail_pct": trail,
    })
    for hold in (30, 60, 120)
    for trail in ("2.00", "3.33")
]


# 改造前的参数，用于在样本外窗口上做对照，确认改进不是碰巧。
LEGACY = {
    "short": {
        "entry_mode": "immediate_on_rank", "take_profit_target_net_pct": "0.50",
        "take_profit_target_pct": "0.50", "take_profit_trail_pct": "3.33",
        "take_profit_trail_min_levels": 1, "stop_loss_after_last_level_pct": "3.33",
        "stop_loss_max_avg_drawdown_pct": "7.00", "time_stop_after_minutes": 30,
        "max_hold_minutes": 0, "max_levels": 1, "margin_pct_per_level": "2.00",
        "pullback_timeout_minutes": 0,
    },
    "wave": {
        "entry_mode": "immediate_on_rank", "take_profit_target_net_pct": "0.50",
        "take_profit_target_pct": "0.50", "take_profit_trail_pct": "3.33",
        "take_profit_trail_min_levels": 4, "stop_loss_after_last_level_pct": "3.33",
        "stop_loss_max_avg_drawdown_pct": "7.00", "time_stop_after_minutes": 0,
        "max_hold_minutes": 0, "max_levels": 4, "margin_pct_per_level": "3.33",
        "wave_gap_pct": "3.33", "pullback_timeout_minutes": 0,
    },
    "pullback": {
        "entry_mode": "pullback_on_rank", "pullback_pct": "1.00",
        "take_profit_target_net_pct": "0.50", "take_profit_target_pct": "0.50",
        "take_profit_trail_pct": "3.33", "take_profit_trail_min_levels": 1,
        "stop_loss_after_last_level_pct": "3.33", "stop_loss_max_avg_drawdown_pct": "7.00",
        "time_stop_after_minutes": 30, "max_hold_minutes": 0, "max_levels": 1,
        "margin_pct_per_level": "2.00", "pullback_timeout_minutes": 0,
    },
}


def stage_maker(market) -> None:
    """回踩价是预设价位，天然可以挂限价单吃 maker 费率。

    限价单的成交假设更严格（必须跌破挂单价，仅触及不算），所以笔数会下降，
    这里同时看手续费和净收益，确认省下的费用没有被漏掉的成交吃回去。
    """
    print(
        f"\n{'档本':<8}{'入场':<8}{'收益%':>9}{'笔数':>7}{'手续费U':>9}{'回撤%':>8}{'均笔U':>8}"
    )
    for profile in ("short", "wave", "pullback"):
        for label, ov in (
            ("市价", {"entry_order_type": "market"}),
            ("限价", {"entry_order_type": "limit"}),
        ):
            r = evaluate(market, profile, profile, ov)
            print(
                f"{profile:<8}{label:<8}{r['pnlPct']:>9.2f}{r['trades']:>7}"
                f"{r['fees']:>9.1f}{r['maxDd']:>8.2f}{r['avg']:>8.3f}"
            )


def stage_oos(market) -> None:
    """在样本外窗口上对照改造前后的参数。"""
    print(f"\n{'档本':<8}{'改造前%':>10}{'改造后%':>10}{'前笔数':>8}{'后笔数':>8}{'前回撤%':>9}{'后回撤%':>9}")
    for profile in ("short", "wave", "pullback"):
        old = evaluate(market, profile, profile, LEGACY[profile])
        new = evaluate(market, profile, profile, {})
        print(
            f"{profile:<8}{old['pnlPct']:>10.2f}{new['pnlPct']:>10.2f}"
            f"{old['trades']:>8}{new['trades']:>8}{old['maxDd']:>9.2f}{new['maxDd']:>9.2f}"
        )


def stage_apply(market) -> None:
    """用当前 yaml 跑完整三策略，确认最终结果。"""
    bt = WeekBacktest(market)
    result = bt.run(write_out=True)
    print(f"\n{result['start']} → {result['end']}  UTC")
    for row in result["profiles"]:
        print(
            f"{row['label']:<6} 收益 {float(row['pnlPct']):>8.2f}%  笔数 {row['trades']:>5}  "
            f"胜率 {float(row['winRate']):>5.1f}%  回撤 {float(row['maxDrawdownPct']):>6.2f}%  "
            f"手续费 {float(row['fees']):>7.1f}U"
        )
        print(f"       退出分布 {row['reasons']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="策略参数扫描")
    parser.add_argument("--end", help="窗口结束 UTC，如 '2026-08-21 18:15'")
    parser.add_argument("--days", type=float, default=7.0)
    parser.add_argument(
        "--stage",
        default="baseline",
        choices=("baseline", "pullback", "refine", "split", "final", "maker", "oos", "apply"),
    )
    parser.add_argument("--only", help="final 阶段只评估某个档本，如 wave")
    args = parser.parse_args()

    start, end = resolve_window(args.end, args.days)

    if args.stage in {"split", "final"}:
        mid = start + (end - start) // 2
        mid -= mid % (15 * 60 * 1000)
        market_a = load_market(start, mid, quiet=True)
        market_b = load_market(mid, end, quiet=True)
        print(f"前半 {len(market_a.stamps)} 根，后半 {len(market_b.stamps)} 根 15m")
        if args.stage == "final":
            market_full = load_market(start, end, quiet=True)
            pool = PULLBACK_CANDIDATES + SHORT_CANDIDATES + WAVE_CANDIDATES
            if args.only:
                pool = [c for c in pool if c[1] == args.only]
            stage_split(market_a, market_b, pool, market_full)
            return
        candidates: list[tuple[str, str, dict]] = []
        for limit in (3, 5, 8):
            for pb in ("1.50", "2.00"):
                for tp, sl in (("1.50", "2.00"), ("2.00", "2.00"), ("2.00", "3.00")):
                    candidates.append(
                        (
                            f"前{limit} 回踩{pb} TP{tp} SL{sl}",
                            "pullback",
                            {
                                **BEST_PULLBACK,
                                "ranking_limit": limit,
                                "pullback_pct": pb,
                                "take_profit_target_net_pct": tp,
                                "take_profit_target_pct": tp,
                                "stop_loss_max_avg_drawdown_pct": sl,
                            },
                        )
                    )
        stage_split(market_a, market_b, candidates)
        return

    # 在线拉数时必须把进度打出来，否则断网缺口只能在最后的完整性门槛才被发现。
    market = load_market(start, end, quiet=os.environ.get("BACKTEST_OFFLINE") == "1")
    print(f"窗口 {len(market.stamps)} 根 15m，1m 覆盖 {len(market.bars_1)}")

    if args.stage == "baseline":
        stage_baseline(market)
    elif args.stage == "pullback":
        stage_pullback(market)
    elif args.stage == "refine":
        stage_refine(market)
    elif args.stage == "maker":
        stage_maker(market)
    elif args.stage == "oos":
        stage_oos(market)
    else:
        stage_apply(market)


if __name__ == "__main__":
    main()
