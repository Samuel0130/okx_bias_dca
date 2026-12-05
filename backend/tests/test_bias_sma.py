from app.core.decimal_utils import D
from app.strategy.bias_sma import (
    BiasParams,
    bias_params_from_overlay,
    last_confirmed_bar_ts,
    same_side_extreme,
    scan_bias_last_bar,
    step_persist_exit,
)
from app.strategy.engine import IntentKind
from app.strategy.level_calculator import build_wave_levels, calculate_level_price, crossed_unfilled_levels
from tests.conftest import engine_config


def _closes(n: int = 20, last: float = 98.0) -> list[float]:
    return [100.0] * (n - 1) + [last]


def test_bias_oversold_opens_long():
    reading = scan_bias_last_bar(_closes(last=97.0), params=BiasParams(sma_len=20, threshold=2.0))
    assert reading is not None
    assert reading.direction == "long"
    assert reading.kind == "bias_long"
    assert reading.bias_pct < -2


def test_bias_overbought_opens_short():
    reading = scan_bias_last_bar(_closes(last=103.0), params=BiasParams(sma_len=20, threshold=2.0))
    assert reading is not None
    assert reading.direction == "short"
    assert reading.kind == "bias_short"


def test_bias_inside_band_is_flat():
    reading = scan_bias_last_bar(_closes(last=100.5), params=BiasParams(sma_len=20, threshold=2.0))
    assert reading is not None
    assert reading.direction is None
    assert reading.kind == ""


def test_short_geometric_levels_go_up():
    p2 = calculate_level_price(D("100"), D("1.50"), 2, "geometric", short=True)
    assert p2 == D("101.50")
    levels = build_wave_levels(D("100"), D("1.50"), 5, "geometric", short=True)
    assert [lv.level_number for lv in levels] == [1, 2, 3, 4, 5]
    assert levels[0].target_price == D("100")
    assert levels[1].target_price == D("101.50")
    crossed = crossed_unfilled_levels(levels, {1}, D("101.50"), "nearest_only", short=True)
    assert [lv.level_number for lv in crossed] == [2]


def test_create_bias_cycle_builds_five_short_levels():
    config = engine_config(
        "bias",
        entry_mode="bias_sma",
        wave_gap_pct="1.50",
        max_levels=5,
        leverage="7",
        margin_pct_per_level="1.00",
        take_profit_target_net_pct="1.20",
        take_profit_trail_min_levels=99,
        stop_loss_max_avg_drawdown_pct="0",
    )
    from app.strategy.engine import StrategyEngine

    engine = StrategyEngine(config)
    inst = {
        "instId": "SOL-USDT-SWAP",
        "ctVal": "1",
        "ctMult": "1",
        "ctType": "linear",
        "lotSz": "0.01",
        "minSz": "0.01",
        "tickSz": "0.01",
    }
    intent = engine.create_bias_cycle(
        "SOL-USDT-SWAP",
        D("100"),
        inst,
        D("1000"),
        direction="short",
        kind="bias_short",
        reason="overbought",
        bias_pct=D("2.4"),
        sma=D("97.66"),
    )
    assert intent.kind == IntentKind.CREATE_CYCLE
    assert intent.payload["direction"] == "short"
    assert intent.payload["defer_entry"] is False
    levels = intent.payload["levels"]
    assert len(levels) == 5
    assert D(levels[0]["target_price"]) == D("100")
    assert D(levels[1]["target_price"]) == D("101.50")
    assert intent.payload["config_snapshot"]["signal_kind"] == "bias_short"
    assert intent.payload["config_snapshot"]["bias_opened_bar_ts"] == 0
    assert intent.payload["config_snapshot"]["bias_persist_streak"] == 0


def test_persist_overlay_reads_two_bars():
    params = bias_params_from_overlay({"bias": {"persist_bars": 2, "threshold": "2.00"}})
    assert params.persist_bars == 2


def test_same_side_extreme_matches_entry_direction():
    assert same_side_extreme("long", -2.1, 2.0)
    assert not same_side_extreme("long", 2.1, 2.0)
    assert same_side_extreme("short", 2.1, 2.0)
    assert not same_side_extreme("short", -2.1, 2.0)


def test_persist_2x2h_skips_entry_bar_then_exits():
    opened = 1_000
    streak, last, done = step_persist_exit(
        bar_ts=opened,
        opened_bar_ts=opened,
        last_bar_ts=0,
        streak=0,
        extreme=True,
        persist_bars=2,
    )
    assert (streak, last, done) == (0, 0, False)
    streak, last, done = step_persist_exit(
        bar_ts=opened + 7_200_000,
        opened_bar_ts=opened,
        last_bar_ts=last,
        streak=streak,
        extreme=True,
        persist_bars=2,
    )
    assert (streak, last, done) == (1, opened + 7_200_000, False)
    streak, last, done = step_persist_exit(
        bar_ts=opened + 7_200_000,
        opened_bar_ts=opened,
        last_bar_ts=last,
        streak=streak,
        extreme=True,
        persist_bars=2,
    )
    assert done is False
    streak, last, done = step_persist_exit(
        bar_ts=opened + 14_400_000,
        opened_bar_ts=opened,
        last_bar_ts=last,
        streak=streak,
        extreme=True,
        persist_bars=2,
    )
    assert done is True
    assert streak == 2


def test_persist_resets_when_bias_leaves_extreme():
    streak, last, done = step_persist_exit(
        bar_ts=2,
        opened_bar_ts=1,
        last_bar_ts=0,
        streak=0,
        extreme=True,
        persist_bars=2,
    )
    streak, last, done = step_persist_exit(
        bar_ts=3,
        opened_bar_ts=1,
        last_bar_ts=last,
        streak=streak,
        extreme=False,
        persist_bars=2,
    )
    assert (streak, done) == (0, False)


def test_last_confirmed_bar_skips_unconfirmed():
    rows = [
        ["200", "1", "1", "1", "1", "0", "0", "0", "0"],
        ["100", "1", "1", "1", "1", "0", "0", "0", "1"],
    ]
    assert last_confirmed_bar_ts(rows) == 100


def test_last_confirmed_bar_uses_newest_when_oldest_first():
    rows = [
        ["100", "1", "1", "1", "1", "0", "0", "0", "1"],
        ["200", "1", "1", "1", "1", "0", "0", "0", "1"],
        ["300", "1", "1", "1", "1", "0", "0", "0", "0"],
    ]
    assert last_confirmed_bar_ts(rows) == 200
