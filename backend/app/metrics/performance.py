from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import mean

HKT = timezone(timedelta(hours=8))

DURATION_BUCKETS: tuple[tuple[str, int, int], ...] = (
    ("<30分", 0, 1800),
    ("30分-1时", 1800, 3600),
    ("1-2时", 3600, 7200),
    ("2-4时", 7200, 14400),
    ("4-8时", 14400, 28800),
    ("8-24时", 28800, 86400),
    ("1-2天", 86400, 172800),
    (">2天", 172800, 10**12),
)

WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

REASON_LABELS = {
    "dropped_from_ranking": "掉出前十",
    "trail_stop": "移动止损",
    "stop_loss": "止损",
    "time_stop": "时间止损",
    "max_hold": "持仓到期",
    "take_profit": "止盈",
    "exchange_forced_close": "强平",
    "manual_flatten": "手动强平",
    "bias_persist": "极端持续",
    "signal_reverse": "反向翻仓",
}


def to_hkt(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(HKT)


def _clamp_score(value: float, lo: float, hi: float) -> float:
    if hi <= lo:
        return 0.0
    if value <= lo:
        return 0.0
    if value >= hi:
        return 100.0
    return (value - lo) / (hi - lo) * 100.0


def metric_scores(
    *,
    win_rate: float | None,
    max_dd_pct: float,
    consistency: float | None,
    profit_factor: float | None,
    payoff: float | None,
    recovery: float | None,
) -> dict[str, float]:
    """Map raw stats onto 0-100 bars. DD 20% → 0; PF 0.5→0 / 3→100; payoff 0.2→0 / 2→100."""
    wr = 0.0 if win_rate is None else max(0.0, min(100.0, win_rate * 100.0))
    dd = max(0.0, min(100.0, 100.0 - max_dd_pct * 5.0))
    cons = 0.0 if consistency is None else max(0.0, min(100.0, consistency * 100.0))
    pf = 100.0 if profit_factor is None else _clamp_score(profit_factor, 0.5, 3.0)
    pay = 100.0 if payoff is None else _clamp_score(payoff, 0.2, 2.0)
    rec = 100.0 if recovery is None else _clamp_score(recovery, 0.0, 5.0)
    parts = {
        "winRate": round(wr, 1),
        "maxDrawdown": round(dd, 1),
        "consistency": round(cons, 1),
        "profitFactor": round(pf, 1),
        "payoff": round(pay, 1),
        "recovery": round(rec, 1),
    }
    parts["overall"] = round(mean(parts.values()), 1)
    return parts


def _bucket_label(seconds: float) -> str:
    sec = max(0, int(seconds))
    for label, lo, hi in DURATION_BUCKETS:
        if lo <= sec < hi:
            return label
    return DURATION_BUCKETS[-1][0]


def _trade_metrics(pnls: list[float]) -> dict[str, float | None]:
    if not pnls:
        return {
            "netPnl": 0.0,
            "winRate": None,
            "profitFactor": None,
            "payoff": None,
            "avgWin": 0.0,
            "avgLoss": 0.0,
            "wins": 0,
            "count": 0,
        }
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gp = sum(wins)
    gl = abs(sum(losses))
    wr = len(wins) / len(pnls)
    pf = None if gl == 0 and gp > 0 else (0.0 if gl == 0 else gp / gl)
    avg_win = gp / len(wins) if wins else 0.0
    avg_loss = gl / len(losses) if losses else 0.0
    payoff = None if avg_loss == 0 and avg_win > 0 else (0.0 if avg_loss == 0 else avg_win / avg_loss)
    return {
        "netPnl": sum(pnls),
        "winRate": wr,
        "profitFactor": pf,
        "payoff": payoff,
        "avgWin": avg_win,
        "avgLoss": avg_loss,
        "wins": len(wins),
        "count": len(pnls),
    }


def _delta_pct(cur: float | None, prev: float | None) -> float | None:
    if cur is None or prev is None:
        return None
    if prev == 0:
        return None if cur == 0 else 100.0
    return (cur - prev) / abs(prev) * 100.0


def assemble_performance(
    trades: list[dict],
    equity_points: list[dict],
    *,
    initial_equity: float,
    current_equity: float,
) -> dict:
    """trades: instId, direction, startedAt, closedAt, pnl, reason. equity: time, equity."""
    dated: list[dict] = []
    for row in trades:
        closed = row["closedAt"]
        started = row["startedAt"]
        if closed is None or started is None:
            continue
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        if closed.tzinfo is None:
            closed = closed.replace(tzinfo=timezone.utc)
        closed_h = to_hkt(closed)
        hold = max(0.0, (closed - started).total_seconds())
        dated.append(
            {
                **row,
                "startedAt": started,
                "closedAt": closed,
                "date": closed_h.date().isoformat(),
                "dow": closed_h.weekday(),
                "hold": hold,
                "pnl": float(row["pnl"]),
            }
        )
    dated.sort(key=lambda r: r["closedAt"])

    pnls = [r["pnl"] for r in dated]
    headline = _trade_metrics(pnls)

    daily: dict[str, dict] = defaultdict(lambda: {"pnl": 0.0, "trades": 0, "wins": 0, "holds": []})
    weekday = {i: {"pnl": 0.0, "trades": 0, "wins": 0} for i in range(7)}
    inst: dict[str, dict] = defaultdict(lambda: {"pnl": 0.0, "trades": 0, "wins": 0})
    sides: dict[str, dict] = defaultdict(lambda: {"pnl": 0.0, "trades": 0, "wins": 0})
    reasons: dict[str, dict] = defaultdict(lambda: {"pnl": 0.0, "trades": 0, "wins": 0})
    dur: dict[str, dict] = {label: {"count": 0, "pnl": 0.0, "wins": 0} for label, _, _ in DURATION_BUCKETS}

    for row in dated:
        day = daily[row["date"]]
        day["pnl"] += row["pnl"]
        day["trades"] += 1
        day["holds"].append(row["hold"])
        if row["pnl"] > 0:
            day["wins"] += 1
        wd = weekday[row["dow"]]
        wd["pnl"] += row["pnl"]
        wd["trades"] += 1
        if row["pnl"] > 0:
            wd["wins"] += 1
        symbol = str(row["instId"]).replace("-USDT-SWAP", "")
        bucket = inst[symbol]
        bucket["pnl"] += row["pnl"]
        bucket["trades"] += 1
        if row["pnl"] > 0:
            bucket["wins"] += 1
        side = "short" if str(row.get("direction") or "").lower().find("short") >= 0 else "long"
        sb = sides[side]
        sb["pnl"] += row["pnl"]
        sb["trades"] += 1
        if row["pnl"] > 0:
            sb["wins"] += 1
        reason = str(row.get("reason") or "unknown")
        rb = reasons[reason]
        rb["pnl"] += row["pnl"]
        rb["trades"] += 1
        if row["pnl"] > 0:
            rb["wins"] += 1
        db = dur[_bucket_label(row["hold"])]
        db["count"] += 1
        db["pnl"] += row["pnl"]
        if row["pnl"] > 0:
            db["wins"] += 1

    trade_days = [k for k, v in daily.items() if v["trades"] > 0]
    trade_days.sort()
    consistent = None
    if trade_days:
        consistent = sum(1 for d in trade_days if daily[d]["pnl"] > 0) / len(trade_days)

    peak = initial_equity
    worst_pct = 0.0
    worst_usdt = 0.0
    curve = []
    last_eq = initial_equity
    for point in equity_points:
        ts = point["time"]
        eq = float(point["equity"])
        last_eq = eq
        if eq > peak:
            peak = eq
        dd_usdt = peak - eq
        dd_pct = (dd_usdt / peak) if peak > 0 else 0.0
        worst_pct = max(worst_pct, dd_pct)
        worst_usdt = max(worst_usdt, dd_usdt)
        stamp = to_hkt(ts) if isinstance(ts, datetime) else ts
        curve.append(
            {
                "t": stamp.isoformat() if isinstance(stamp, datetime) else str(stamp),
                "equity": round(eq, 4),
                "pnl": round(eq - initial_equity, 4),
                "drawdown": round(-dd_usdt, 4),
                "drawdownPct": round(-dd_pct * 100.0, 4),
            }
        )
    if not curve:
        worst_pct = 0.0
        last_eq = current_equity
        peak = max(initial_equity, current_equity)
        if peak > 0 and current_equity < peak:
            worst_pct = (peak - current_equity) / peak
            worst_usdt = peak - current_equity

    net_pnl = current_equity - initial_equity
    recovery = None if worst_usdt <= 0 else (net_pnl / worst_usdt if net_pnl > 0 else 0.0)
    scores = metric_scores(
        win_rate=headline["winRate"],
        max_dd_pct=worst_pct * 100.0,
        consistency=consistent,
        profit_factor=headline["profitFactor"],
        payoff=headline["payoff"],
        recovery=recovery,
    )

    vs_prev = {"netPnlPct": None, "winRatePct": None, "profitFactorPct": None, "payoffPct": None}
    if len(trade_days) >= 2:
        last_d, prev_d = trade_days[-1], trade_days[-2]
        last_m = _trade_metrics([r["pnl"] for r in dated if r["date"] <= last_d])
        prev_m = _trade_metrics([r["pnl"] for r in dated if r["date"] <= prev_d])
        vs_prev = {
            "netPnlPct": _delta_pct(last_m["netPnl"], prev_m["netPnl"]),
            "winRatePct": _delta_pct(last_m["winRate"], prev_m["winRate"]),
            "profitFactorPct": _delta_pct(last_m["profitFactor"], prev_m["profitFactor"]),
            "payoffPct": _delta_pct(last_m["payoff"], prev_m["payoff"]),
            "lastTradeDay": last_d,
            "prevTradeDay": prev_d,
        }

    daily_rows = []
    running = initial_equity
    for day in sorted(daily):
        row = daily[day]
        running += row["pnl"]
        holds = row["holds"]
        daily_rows.append(
            {
                "date": day,
                "pnl": round(row["pnl"], 4),
                "trades": row["trades"],
                "wins": row["wins"],
                "equity": round(running, 4),
                "avgHoldSec": round(sum(holds) / len(holds), 1) if holds else 0.0,
            }
        )

    weeks: dict[tuple[int, int], dict] = defaultdict(lambda: {"pnl": 0.0, "days": set(), "trades": 0})
    for row in daily_rows:
        d = datetime.strptime(row["date"], "%Y-%m-%d").date()
        iso = d.isocalendar()
        key = (iso.year, iso.week)
        weeks[key]["pnl"] += row["pnl"]
        weeks[key]["days"].add(row["date"])
        weeks[key]["trades"] += row["trades"]

    weekday_rows = []
    for i, name in enumerate(WEEKDAYS):
        row = weekday[i]
        weekday_rows.append(
            {
                "dow": i,
                "name": name,
                "pnl": round(row["pnl"], 4),
                "trades": row["trades"],
                "wins": row["wins"],
            }
        )

    avg_hold = mean([r["hold"] for r in dated]) if dated else 0.0
    most_active = max(weekday_rows, key=lambda r: r["trades"], default=None)
    most_prof = max(weekday_rows, key=lambda r: r["pnl"], default=None)
    least_prof = min(weekday_rows, key=lambda r: r["pnl"], default=None)
    dominant_side = max(sides.items(), key=lambda kv: kv[1]["trades"], default=("short", {"trades": 0}))

    return {
        "timezone": "Asia/Hong_Kong",
        "initialEquity": round(initial_equity, 4),
        "currentEquity": round(current_equity, 4),
        "netPnl": round(net_pnl, 4),
        "netPnlPct": round((net_pnl / initial_equity) * 100.0, 4) if initial_equity else 0.0,
        "winRate": headline["winRate"],
        "profitFactor": headline["profitFactor"],
        "payoff": headline["payoff"],
        "avgWin": round(float(headline["avgWin"]), 4),
        "avgLoss": round(float(headline["avgLoss"]), 4),
        "winCount": int(headline["wins"]),
        "closedCount": int(headline["count"]),
        "maxDdPct": round(worst_pct * 100.0, 4),
        "maxDdUsdt": round(worst_usdt, 4),
        "recoveryFactor": recovery,
        "avgHoldSec": round(avg_hold, 1),
        "consistency": consistent,
        "scores": scores,
        "vsPrevDay": vs_prev,
        "curve": curve,
        "daily": daily_rows,
        "weekly": [
            {
                "year": y,
                "week": w,
                "pnl": round(v["pnl"], 4),
                "days": len(v["days"]),
                "trades": v["trades"],
            }
            for (y, w), v in sorted(weeks.items())
        ],
        "weekday": weekday_rows,
        "duration": [
            {
                "label": label,
                "count": dur[label]["count"],
                "avgPnl": round(dur[label]["pnl"] / dur[label]["count"], 4) if dur[label]["count"] else 0.0,
                "winRate": (dur[label]["wins"] / dur[label]["count"]) if dur[label]["count"] else None,
            }
            for label, _, _ in DURATION_BUCKETS
        ],
        "instruments": sorted(
            (
                {
                    "symbol": k,
                    "pnl": round(v["pnl"], 4),
                    "trades": v["trades"],
                    "wins": v["wins"],
                }
                for k, v in inst.items()
            ),
            key=lambda r: r["pnl"],
            reverse=True,
        ),
        "sides": [
            {
                "side": k,
                "pnl": round(v["pnl"], 4),
                "trades": v["trades"],
                "wins": v["wins"],
            }
            for k, v in sorted(sides.items())
        ],
        "reasons": sorted(
            (
                {
                    "reason": k,
                    "label": REASON_LABELS.get(k, k),
                    "pnl": round(v["pnl"], 4),
                    "trades": v["trades"],
                    "wins": v["wins"],
                }
                for k, v in reasons.items()
            ),
            key=lambda r: r["pnl"],
        ),
        "insights": {
            "mostActive": None
            if not most_active or most_active["trades"] == 0
            else {"name": most_active["name"], "trades": most_active["trades"]},
            "mostProfitable": None
            if not most_prof
            else {"name": most_prof["name"], "pnl": most_prof["pnl"]},
            "leastProfitable": None
            if not least_prof
            else {"name": least_prof["name"], "pnl": least_prof["pnl"]},
            "direction": dominant_side[0] if dated else None,
        },
        "recent": [
            {
                "instId": r["instId"],
                "symbol": str(r["instId"]).replace("-USDT-SWAP", ""),
                "direction": r.get("direction"),
                "pnl": round(r["pnl"], 4),
                "closedAt": to_hkt(r["closedAt"]).isoformat(),
                "holdSec": round(r["hold"], 1),
                "reason": r.get("reason"),
            }
            for r in dated[-30:][::-1]
        ],
        "lastEquity": round(last_eq, 4),
    }
