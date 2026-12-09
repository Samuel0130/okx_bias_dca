from datetime import datetime, timedelta, timezone

from app.metrics.performance import assemble_performance, metric_scores, to_hkt


UTC = timezone.utc


def test_metric_scores_bounds():
    s = metric_scores(
        win_rate=0.88,
        max_dd_pct=20,
        consistency=0.5,
        profit_factor=0.5,
        payoff=0.2,
        recovery=0,
    )
    assert s["winRate"] == 88.0
    assert s["maxDrawdown"] == 0.0
    assert s["profitFactor"] == 0.0
    assert s["payoff"] == 0.0
    assert s["recovery"] == 0.0
    assert 0 <= s["overall"] <= 100


def test_metric_scores_infinite_pf_is_full():
    s = metric_scores(
        win_rate=1,
        max_dd_pct=0,
        consistency=1,
        profit_factor=None,
        payoff=None,
        recovery=None,
    )
    assert s["profitFactor"] == 100.0
    assert s["payoff"] == 100.0
    assert s["recovery"] == 100.0


def test_assemble_calendar_and_weekday():
    t0 = datetime(2026, 12, 2, 4, 0, tzinfo=UTC)  # HKT 12:00 Wed
    t1 = datetime(2026, 12, 4, 6, 0, tzinfo=UTC)  # HKT 14:00 Fri
    trades = [
        {
            "instId": "PEPE-USDT-SWAP",
            "direction": "short",
            "startedAt": t0 - timedelta(hours=4),
            "closedAt": t0,
            "pnl": 10.0,
            "reason": "take_profit",
        },
        {
            "instId": "SOL-USDT-SWAP",
            "direction": "short",
            "startedAt": t0 - timedelta(hours=2),
            "closedAt": t0 + timedelta(minutes=30),
            "pnl": -2.0,
            "reason": "bias_persist",
        },
        {
            "instId": "PEPE-USDT-SWAP",
            "direction": "long",
            "startedAt": t1 - timedelta(hours=6),
            "closedAt": t1,
            "pnl": 20.0,
            "reason": "take_profit",
        },
    ]
    eq = [
        {"time": t0 - timedelta(days=1), "equity": 1000.0},
        {"time": t0, "equity": 1008.0},
        {"time": t1, "equity": 1028.0},
    ]
    out = assemble_performance(trades, eq, initial_equity=1000.0, current_equity=1028.0)
    assert out["closedCount"] == 3
    assert out["winCount"] == 2
    assert abs(out["winRate"] - 2 / 3) < 1e-9
    days = {row["date"]: row for row in out["daily"]}
    assert days["2026-12-02"]["trades"] == 2
    assert days["2026-12-04"]["pnl"] == 20.0
    pepe = next(r for r in out["instruments"] if r["symbol"] == "PEPE")
    assert pepe["trades"] == 2
    assert pepe["pnl"] == 30.0
    assert out["insights"]["direction"] == "short"
    assert any(r["label"] == "止盈" for r in out["reasons"])
    assert out["vsPrevDay"]["lastTradeDay"] == "2026-12-04"
    assert to_hkt(t0).hour == 12
    dur_2_4 = next(r for r in out["duration"] if r["label"] == "2-4时")
    assert dur_2_4["count"] >= 1
    assert out["maxDdPct"] == 0.0
    assert out["scores"]["overall"] > 0
