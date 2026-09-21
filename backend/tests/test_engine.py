from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.config.loader import load_strategy_config
from app.core.decimal_utils import D
from app.ranking.engine import RankingCandidate
from app.strategy.engine import CycleState, IntentKind, StrategyEngine
from app.strategy.level_calculator import WaveLevelQuote, build_wave_levels
from app.strategy.state_machine import CycleStatus, InvalidTransitionError, transition
from app.strategy.take_profit import PositionLot, stop_price_from_last_fill, trailing_stop_price
from tests.conftest import ROOT, demo_config, engine_config


def _cand(inst: str, change: str, last: str = "100", quote_volume: str = "2000000") -> RankingCandidate:
    return RankingCandidate(
        inst_id=inst,
        last=D(last),
        open_24h=D("90"),
        change_24h=D(change),
        vol_24h=D("1"),
        vol_ccy_24h=D("1"),
        quote_volume_est=D(quote_volume),
        ts_ms=1,
        state="live",
        settle_ccy="USDT",
        inst_type="SWAP",
    )


def _inst(inst_id: str) -> dict:
    return {
        "instId": inst_id,
        "ctVal": "0.01",
        "ctMult": "1",
        "ctType": "linear",
        "lotSz": "1",
        "minSz": "1",
        "tickSz": "0.01",
        "maxMktSz": "1000",
        "state": "live",
        "settleCcy": "USDT",
        "instType": "SWAP",
    }


def test_engine_opens_on_rank_once():
    config = demo_config()
    engine = StrategyEngine(config)
    ranked = [_cand("AAA-USDT-SWAP", "20")]
    instruments = {"AAA-USDT-SWAP": _inst("AAA-USDT-SWAP")}
    first = engine.on_ranking(ranked, [], instruments, Decimal("1000"), False, True)
    creates = [i for i in first if i.kind == IntentKind.CREATE_CYCLE]
    assert len(creates) == 1
    cycle = CycleState(
        cycle_id="x",
        short_id="X",
        inst_id="AAA-USDT-SWAP",
        status=CycleStatus.OPEN,
        anchor_price=D("100"),
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[],
        take_profit_price=None,
        entry_rank=1,
        entry_change_24h=D("20"),
    )
    second = engine.on_ranking(ranked, [cycle], instruments, Decimal("1000"), False, True)
    assert any("同币已有活动周期" in i.reason for i in second)


def test_engine_applies_entry_change_band_without_affecting_ranking_order():
    config = demo_config().model_copy(
        update={
            "entry_min_change_24h_pct": "10",
            "entry_max_change_24h_pct": "40",
        }
    )
    engine = StrategyEngine(config)
    ranked = [
        _cand("LOW-USDT-SWAP", "9"),
        _cand("OK-USDT-SWAP", "20"),
        _cand("HOT-USDT-SWAP", "41"),
    ]
    instruments = {item.inst_id: _inst(item.inst_id) for item in ranked}

    intents = engine.on_ranking(ranked, [], instruments, Decimal("1000"), False, True)

    created = [item.inst_id for item in intents if item.kind == IntentKind.CREATE_CYCLE]
    assert created == ["OK-USDT-SWAP"]
    assert any("低于入场门槛" in item.reason for item in intents)
    assert any("高于入场上限" in item.reason for item in intents)


def test_disabled_strategy_manages_existing_but_does_not_create_cycles():
    config = demo_config().model_copy(update={"enabled": False})
    engine = StrategyEngine(config)
    ranked = [_cand("AAA-USDT-SWAP", "20")]

    intents = engine.on_ranking(
        ranked,
        [],
        {"AAA-USDT-SWAP": _inst("AAA-USDT-SWAP")},
        Decimal("1000"),
        False,
        True,
    )

    assert not any(item.kind == IntentKind.CREATE_CYCLE for item in intents)
    assert any("未通过独立验证" in item.reason for item in intents)


def test_pullback_watches_then_opens_on_dip():
    config = engine_config("pullback", pullback_pct="1.00")
    engine = StrategyEngine(config)
    ranked = [_cand("AAA-USDT-SWAP", "20")]
    instruments = {"AAA-USDT-SWAP": _inst("AAA-USDT-SWAP")}
    first = engine.on_ranking(ranked, [], instruments, Decimal("1000"), False, True)
    creates = [i for i in first if i.kind == IntentKind.CREATE_CYCLE]
    assert len(creates) == 1
    assert creates[0].payload["defer_entry"] is True
    cycle = CycleState(
        cycle_id=creates[0].payload["cycle_id"],
        short_id=creates[0].payload["short_id"],
        inst_id="AAA-USDT-SWAP",
        status=CycleStatus.WATCHING,
        anchor_price=D("100"),
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels=set(),
        lots=[],
        take_profit_price=None,
        entry_rank=1,
        entry_change_24h=D("20"),
        in_ranking=True,
    )
    too_high = engine.on_price(cycle, D("99.5"), D("99.5"), instruments["AAA-USDT-SWAP"], Decimal("1000"))
    assert not any(i.kind == IntentKind.FILL_LEVEL for i in too_high)
    hit = engine.on_price(cycle, D("99"), D("99"), instruments["AAA-USDT-SWAP"], Decimal("1000"))
    fills = [i for i in hit if i.kind == IntentKind.FILL_LEVEL]
    assert len(fills) == 1
    assert fills[0].payload["level"] == 1
    assert fills[0].payload["action"] == "OPEN"


def _wave_cycle(**kwargs) -> CycleState:
    levels = [
        WaveLevelQuote(1, D("100")),
        WaveLevelQuote(2, D("96.67")),
        WaveLevelQuote(3, D("93.45")),
    ]
    payload = dict(
        cycle_id="c1",
        short_id="C1",
        inst_id="AAA-USDT-SWAP",
        status=CycleStatus.OPEN,
        anchor_price=D("100"),
        levels=levels,
        filled_levels={1},
        lots=[],
        take_profit_price=None,
        entry_rank=1,
        entry_change_24h=D("20"),
    )
    payload.update(kwargs)
    return CycleState(**payload)


def test_entry_pending_does_not_refill_level_one():
    engine = StrategyEngine(demo_config())
    cycle = _wave_cycle(status=CycleStatus.ENTRY_PENDING, filled_levels=set())
    intents = engine.on_price(cycle, D("100"), D("100"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert [i.kind for i in intents] == []


def test_open_at_anchor_does_not_refill_level_one():
    engine = StrategyEngine(demo_config())
    cycle = _wave_cycle(filled_levels=set(), blocked_levels={1})
    intents = engine.on_price(cycle, D("99.5"), D("99.5"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert all(i.payload.get("level") != 1 for i in intents if i.kind == IntentKind.FILL_LEVEL)
    assert not any(i.kind == IntentKind.FILL_LEVEL for i in intents)


def test_open_drop_triggers_level_two_only():
    engine = StrategyEngine(
        engine_config("wave", max_levels=2, max_levels_per_instrument=2, wave_gap_pct="3.33")
    )
    cycle = _wave_cycle()
    intents = engine.on_price(cycle, D("96.67"), D("96.67"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    fills = [i for i in intents if i.kind == IntentKind.FILL_LEVEL]
    assert len(fills) == 1
    assert fills[0].payload["level"] == 2


def test_dca_pending_does_not_place_another_level():
    engine = StrategyEngine(demo_config())
    cycle = _wave_cycle(status=CycleStatus.DCA_PENDING, filled_levels={1}, blocked_levels={2})
    intents = engine.on_price(cycle, D("93"), D("93"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert not any(i.kind == IntentKind.FILL_LEVEL for i in intents)


def test_entry_pending_drops_when_off_ranking():
    engine = StrategyEngine(demo_config())
    cycle = _wave_cycle(status=CycleStatus.ENTRY_PENDING, filled_levels=set())
    intents = engine.on_ranking(
        [_cand("BBB-USDT-SWAP", "30")],
        [cycle],
        {"BBB-USDT-SWAP": _inst("BBB-USDT-SWAP")},
        Decimal("1000"),
        False,
        True,
    )
    assert any(i.kind == IntentKind.DROP_WATCH and i.payload["cycle_id"] == "c1" for i in intents)


def test_off_ranking_holdings_do_not_block_new_top3():
    engine = StrategyEngine(demo_config())
    held = [
        _wave_cycle(cycle_id="a", short_id="A", inst_id="OLD1-USDT-SWAP", lots=[_lot()]),
        _wave_cycle(cycle_id="b", short_id="B", inst_id="OLD2-USDT-SWAP", lots=[_lot()]),
        _wave_cycle(cycle_id="c", short_id="C", inst_id="OLD3-USDT-SWAP", lots=[_lot()]),
    ]
    ranked = [
        _cand("NEW1-USDT-SWAP", "40"),
        _cand("NEW2-USDT-SWAP", "30"),
        _cand("NEW3-USDT-SWAP", "20"),
    ]
    instruments = {row.inst_id: _inst(row.inst_id) for row in ranked}
    intents = engine.on_ranking(ranked, held, instruments, Decimal("1000"), False, True)
    created = [i.inst_id for i in intents if i.kind == IntentKind.CREATE_CYCLE]
    assert created == ["NEW1-USDT-SWAP", "NEW2-USDT-SWAP", "NEW3-USDT-SWAP"]
    closed = {i.inst_id for i in intents if i.kind == IntentKind.CLOSE_CYCLE}
    assert closed == {"OLD1-USDT-SWAP", "OLD2-USDT-SWAP", "OLD3-USDT-SWAP"}
    assert all(i.payload.get("close_reason") == "dropped_from_ranking" for i in intents if i.kind == IntentKind.CLOSE_CYCLE)


def test_still_in_top10_is_held_not_closed():
    engine = StrategyEngine(demo_config())
    held = [_wave_cycle(cycle_id="a", short_id="A", inst_id="OLD1-USDT-SWAP", lots=[_lot()])]
    ranked = [_cand("NEW1-USDT-SWAP", "40"), _cand("NEW2-USDT-SWAP", "30"), _cand("NEW3-USDT-SWAP", "20")]
    hold = ranked + [_cand("OLD1-USDT-SWAP", "8")]
    instruments = {row.inst_id: _inst(row.inst_id) for row in hold}
    intents = engine.on_ranking(
        ranked, held, instruments, Decimal("1000"), False, True, hold_ranked=hold
    )
    assert not any(i.kind == IntentKind.CLOSE_CYCLE for i in intents)
    assert [i.inst_id for i in intents if i.kind == IntentKind.CREATE_CYCLE] == [
        "NEW1-USDT-SWAP",
        "NEW2-USDT-SWAP",
        "NEW3-USDT-SWAP",
    ]


def test_test01_is_never_opened_and_open_position_is_closed():
    engine = StrategyEngine(demo_config())
    ranked = [_cand("TEST01-USDT-SWAP", "90"), _cand("AAA-USDT-SWAP", "20")]
    instruments = {row.inst_id: _inst(row.inst_id) for row in ranked}
    created = engine.on_ranking(ranked, [], instruments, Decimal("1000"), False, True)
    assert not any(i.inst_id == "TEST01-USDT-SWAP" and i.kind == IntentKind.CREATE_CYCLE for i in created)
    held = [_wave_cycle(inst_id="TEST01-USDT-SWAP", lots=[_lot()])]
    intents = engine.on_ranking(
        [_cand("AAA-USDT-SWAP", "20")], held, instruments, Decimal("1000"), False, True
    )
    closes = [i for i in intents if i.kind == IntentKind.CLOSE_CYCLE]
    assert len(closes) == 1
    assert closes[0].inst_id == "TEST01-USDT-SWAP"
    assert closes[0].payload["close_reason"] == "dropped_from_ranking"


def test_invalid_transition():
    with pytest.raises(InvalidTransitionError):
        transition(CycleStatus.CLOSED, CycleStatus.OPEN, "nope")


def _lot(price: str = "100") -> PositionLot:
    return PositionLot(price=D(price), contracts=D("1"), fee=D("0.05"), notional=D("100"))


def test_short_stops_after_last_level_drop():
    engine = StrategyEngine(
        engine_config(
            "short",
            stop_loss_after_last_level_pct="3.33",
            stop_loss_max_avg_drawdown_pct="7.00",
            take_profit_trail_min_levels=99,
        )
    )
    cycle = _wave_cycle(
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot()],
        take_profit_price=D("100.6"),
    )
    intents = engine.on_price(cycle, D("96.67"), D("96.67"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    closes = [i for i in intents if i.kind == IntentKind.CLOSE_CYCLE]
    assert len(closes) == 1
    assert closes[0].payload["close_reason"] == "stop_loss"


def test_short_does_not_stop_inside_gap():
    engine = StrategyEngine(engine_config("short"))
    cycle = _wave_cycle(
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot()],
        take_profit_price=D("100.6"),
    )
    intents = engine.on_price(cycle, D("97.5"), D("97.5"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert not any(i.kind == IntentKind.CLOSE_CYCLE for i in intents)


def test_wave_does_not_stop_before_last_level():
    engine = StrategyEngine(engine_config("wave", max_levels=4, max_levels_per_instrument=4))
    levels = build_wave_levels(D("100"), D("3.33"), 4, "geometric", D("0.01"), "floor")
    lots = [
        _lot("100"),
        PositionLot(price=D("96.67"), contracts=D("1"), fee=D("0.05"), notional=D("96.67")),
        PositionLot(price=D("93.45"), contracts=D("1"), fee=D("0.05"), notional=D("93.45")),
    ]
    cycle = _wave_cycle(
        levels=levels,
        filled_levels={1, 2, 3},
        lots=lots,
        take_profit_price=D("110"),
    )
    intents = engine.on_price(cycle, D("94"), D("94"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert not any(i.payload.get("close_reason") == "stop_loss" for i in intents)


def test_wave_stops_after_level_four():
    engine = StrategyEngine(engine_config("wave", max_levels=4, max_levels_per_instrument=4))
    levels = build_wave_levels(D("100"), D("3.33"), 4, "geometric", D("0.01"), "floor")
    cycle = _wave_cycle(
        levels=levels,
        filled_levels={1, 2, 3, 4},
        lots=[_lot("100"), _lot("96.67"), _lot("93.45"), _lot("90.34")],
        take_profit_price=D("110"),
    )
    stop = stop_price_from_last_fill(levels[-1].target_price, D("3.33"))
    intents = engine.on_price(cycle, stop, stop, _inst("AAA-USDT-SWAP"), Decimal("1000"))
    closes = [i for i in intents if i.kind == IntentKind.CLOSE_CYCLE]
    assert len(closes) == 1
    assert closes[0].payload["close_reason"] == "stop_loss"


def test_wave_stops_on_avg_drawdown_before_liquidation():
    engine = StrategyEngine(engine_config("wave", max_levels=4, max_levels_per_instrument=4))
    levels = build_wave_levels(D("100"), D("3.33"), 4, "geometric", D("0.01"), "floor")
    cycle = _wave_cycle(
        levels=levels,
        filled_levels={1},
        lots=[_lot("100")],
        take_profit_price=D("110"),
    )
    intents = engine.on_price(cycle, D("93"), D("93"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    closes = [i for i in intents if i.kind == IntentKind.CLOSE_CYCLE]
    assert len(closes) == 1
    assert closes[0].payload["close_reason"] == "stop_loss"


def test_wave_still_dcas_inside_avg_stop():
    engine = StrategyEngine(engine_config("wave", max_levels=4, max_levels_per_instrument=4))
    levels = build_wave_levels(D("100"), D("3.33"), 4, "geometric", D("0.01"), "floor")
    cycle = _wave_cycle(
        levels=levels,
        filled_levels={1},
        lots=[_lot("100")],
        take_profit_price=D("110"),
    )
    intents = engine.on_price(cycle, D("96.67"), D("96.67"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert not any(i.kind == IntentKind.CLOSE_CYCLE for i in intents)
    fills = [i for i in intents if i.kind == IntentKind.FILL_LEVEL]
    assert len(fills) == 1
    assert fills[0].payload["level"] == 2


def test_take_profit_arms_trail_instead_of_closing():
    engine = StrategyEngine(engine_config("short"))
    cycle = _wave_cycle(
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot()],
        take_profit_price=D("100.6"),
    )
    intents = engine.on_price(cycle, D("100.6"), D("100.6"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert not any(i.kind == IntentKind.CLOSE_CYCLE for i in intents)
    trails = [i for i in intents if i.kind == IntentKind.UPDATE_TRAIL]
    assert len(trails) == 1
    assert trails[0].payload["trail_armed"] is True
    assert D(trails[0].payload["trail_stop_price"]) == D("100.6")


def test_trail_moves_up_with_new_high_then_closes_on_pullback():
    config = engine_config("short")
    engine = StrategyEngine(config)
    cycle = _wave_cycle(
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot()],
        take_profit_price=D("100.6"),
        trail_armed=True,
        trail_high=D("110"),
        trail_stop_price=D("109.45"),
    )
    up = engine.on_price(cycle, D("120"), D("120"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert not any(i.kind == IntentKind.CLOSE_CYCLE for i in up)
    trail = next(i for i in up if i.kind == IntentKind.UPDATE_TRAIL)
    assert D(trail.payload["trail_stop_price"]) == trailing_stop_price(
        D("120"), D(config.take_profit_trail_pct), D("100.6")
    )
    cycle.trail_high = D("120")
    cycle.trail_stop_price = D(trail.payload["trail_stop_price"])
    down = engine.on_price(
        cycle,
        cycle.trail_stop_price,
        cycle.trail_stop_price,
        _inst("AAA-USDT-SWAP"),
        Decimal("1000"),
    )
    closes = [i for i in down if i.kind == IntentKind.CLOSE_CYCLE]
    assert len(closes) == 1
    assert closes[0].payload["close_reason"] == "trail_stop"


def test_immediate_take_profit_when_trail_disabled():
    engine = StrategyEngine(engine_config("short", take_profit_trail_enabled=False))
    cycle = _wave_cycle(
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot()],
        take_profit_price=D("100.6"),
    )
    intents = engine.on_price(cycle, D("100.6"), D("100.6"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    closes = [i for i in intents if i.kind == IntentKind.CLOSE_CYCLE]
    assert len(closes) == 1
    assert closes[0].payload["close_reason"] == "take_profit"


def test_take_profit_still_fires_before_trail_min_levels():
    """档数没到 trail 门槛时不能锁 trail，但必须回落到普通止盈。

    否则仓位既不会 arm trail 又不会止盈，只剩掉榜或止损两条出场路径，
    盈利单会全部回吐。
    """
    engine = StrategyEngine(
        engine_config("wave", max_levels=10, take_profit_trail_min_levels=4)
    )
    cycle = _wave_cycle(
        levels=build_wave_levels(D("100"), D("3.33"), 10, "geometric", D("0.01"), "floor"),
        filled_levels={1, 2, 3},
        lots=[_lot()],
        take_profit_price=D("100.6"),
    )
    intents = engine.on_price(cycle, D("110"), D("110"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert not any(i.kind == IntentKind.UPDATE_TRAIL for i in intents)
    closes = [i for i in intents if i.kind == IntentKind.CLOSE_CYCLE]
    assert len(closes) == 1
    assert closes[0].payload["close_reason"] == "take_profit"


def test_wave_arms_trail_from_level_four():
    config = engine_config("wave", max_levels=10, take_profit_trail_min_levels=4)
    engine = StrategyEngine(config)
    cycle = _wave_cycle(
        levels=build_wave_levels(D("100"), D("3.33"), 10, "geometric", D("0.01"), "floor"),
        filled_levels={1, 2, 3, 4},
        lots=[_lot()],
        take_profit_price=D("100.6"),
    )
    intents = engine.on_price(cycle, D("110"), D("110"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    trails = [i for i in intents if i.kind == IntentKind.UPDATE_TRAIL]
    assert len(trails) == 1
    assert D(trails[0].payload["trail_stop_price"]) == trailing_stop_price(
        D("110"), D(config.take_profit_trail_pct), D("100.6")
    )


def test_skips_open_when_quote_volume_too_thin():
    engine = StrategyEngine(demo_config())
    ranked = [_cand("CHZ-USDT-SWAP", "20", quote_volume="900000")]
    intents = engine.on_ranking(ranked, [], {"CHZ-USDT-SWAP": _inst("CHZ-USDT-SWAP")}, Decimal("1000"), False, True)
    assert not any(i.kind == IntentKind.CREATE_CYCLE for i in intents)
    assert any("估算成交额低于" in i.reason for i in intents)


def test_opens_when_quote_volume_meets_floor():
    engine = StrategyEngine(demo_config())
    ranked = [_cand("BCH-USDT-SWAP", "20", quote_volume="2000000")]
    intents = engine.on_ranking(ranked, [], {"BCH-USDT-SWAP": _inst("BCH-USDT-SWAP")}, Decimal("1000"), False, True)
    assert any(i.kind == IntentKind.CREATE_CYCLE for i in intents)


def test_skips_open_when_quote_volume_between_old_and_new_floor():
    """成交额门槛从 1M 提到 2M 后，原先刚好过线的 1M 币不再开仓。"""
    engine = StrategyEngine(demo_config())
    ranked = [_cand("BCH-USDT-SWAP", "20", quote_volume="1000000")]
    intents = engine.on_ranking(ranked, [], {"BCH-USDT-SWAP": _inst("BCH-USDT-SWAP")}, Decimal("1000"), False, True)
    assert not any(i.kind == IntentKind.CREATE_CYCLE for i in intents)


def test_thin_existing_position_is_not_closed_for_volume():
    engine = StrategyEngine(demo_config())
    held = [
        _wave_cycle(
            cycle_id="chz",
            short_id="CHZ",
            inst_id="CHZ-USDT-SWAP",
            lots=[_lot()],
        )
    ]
    ranked = [_cand("BCH-USDT-SWAP", "20", quote_volume="5000000")]
    intents = engine.on_ranking(
        ranked,
        held,
        {"BCH-USDT-SWAP": _inst("BCH-USDT-SWAP"), "CHZ-USDT-SWAP": _inst("CHZ-USDT-SWAP")},
        Decimal("1000"),
        False,
        True,
        hold_ranked=ranked,
        protect_hold_ids={"CHZ-USDT-SWAP"},
    )
    assert not any(i.kind == IntentKind.CLOSE_CYCLE and i.inst_id == "CHZ-USDT-SWAP" for i in intents)
    assert any(i.kind == IntentKind.CREATE_CYCLE and i.inst_id == "BCH-USDT-SWAP" for i in intents)


def test_skips_open_after_forced_liquidation():
    engine = StrategyEngine(demo_config())
    ranked = [_cand("DOGE-USDT-SWAP", "20")]
    intents = engine.on_ranking(
        ranked,
        [],
        {"DOGE-USDT-SWAP": _inst("DOGE-USDT-SWAP")},
        Decimal("1000"),
        False,
        True,
        banned_inst_ids={"DOGE-USDT-SWAP"},
    )
    assert not any(i.kind == IntentKind.CREATE_CYCLE for i in intents)
    assert any("已强平过此币" in i.reason for i in intents)


def test_entry_slots_fill_with_next_coins_when_liquidated_not_in_ranked():
    engine = StrategyEngine(demo_config())
    ranked = [
        _cand("ENA-USDT-SWAP", "30"),
        _cand("BCH-USDT-SWAP", "20"),
        _cand("ARB-USDT-SWAP", "15"),
    ]
    instruments = {row.inst_id: _inst(row.inst_id) for row in ranked}
    intents = engine.on_ranking(
        ranked,
        [],
        instruments,
        Decimal("1000"),
        False,
        True,
        banned_inst_ids={"DOGE-USDT-SWAP"},
    )
    created = [i.inst_id for i in intents if i.kind == IntentKind.CREATE_CYCLE]
    assert created == ["ENA-USDT-SWAP", "BCH-USDT-SWAP", "ARB-USDT-SWAP"]


def test_drops_watch_after_forced_liquidation():
    engine = StrategyEngine(demo_config())
    cycle = CycleState(
        cycle_id="w1",
        short_id="W1",
        inst_id="DOGE-USDT-SWAP",
        status=CycleStatus.WATCHING,
        anchor_price=D("100"),
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels=set(),
        lots=[],
        take_profit_price=None,
        entry_rank=1,
        entry_change_24h=D("20"),
        in_ranking=True,
    )
    intents = engine.on_ranking(
        [_cand("DOGE-USDT-SWAP", "20")],
        [cycle],
        {"DOGE-USDT-SWAP": _inst("DOGE-USDT-SWAP")},
        Decimal("1000"),
        False,
        True,
        banned_inst_ids={"DOGE-USDT-SWAP"},
    )
    assert any(i.kind == IntentKind.DROP_WATCH and i.payload["cycle_id"] == "w1" for i in intents)
    assert not any(i.kind == IntentKind.CREATE_CYCLE for i in intents)


def test_time_stop_closes_when_still_underwater():
    engine = StrategyEngine(engine_config("short", time_stop_after_minutes=30))
    opened = datetime(2026, 8, 22, 0, 0, tzinfo=timezone.utc)
    cycle = _wave_cycle(
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot()],
        take_profit_price=D("100.6"),
        opened_at=opened,
    )
    early = engine.on_price(
        cycle, D("99.5"), D("99.5"), _inst("AAA-USDT-SWAP"), Decimal("1000"), now=opened + timedelta(minutes=29)
    )
    assert not any(i.kind == IntentKind.CLOSE_CYCLE for i in early)
    hit = engine.on_price(
        cycle, D("99.5"), D("99.5"), _inst("AAA-USDT-SWAP"), Decimal("1000"), now=opened + timedelta(minutes=30)
    )
    closes = [i for i in hit if i.kind == IntentKind.CLOSE_CYCLE]
    assert len(closes) == 1
    assert closes[0].payload["close_reason"] == "time_stop"


def test_time_stop_skips_when_above_average_or_trail_armed():
    engine = StrategyEngine(engine_config("short", time_stop_after_minutes=30))
    opened = datetime(2026, 8, 22, 0, 0, tzinfo=timezone.utc)
    now = opened + timedelta(minutes=30)
    above = _wave_cycle(
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot()],
        take_profit_price=D("100.6"),
        opened_at=opened,
    )
    above_intents = engine.on_price(above, D("100.2"), D("100.2"), _inst("AAA-USDT-SWAP"), Decimal("1000"), now=now)
    assert not any(i.payload.get("close_reason") == "time_stop" for i in above_intents)
    armed = _wave_cycle(
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot()],
        take_profit_price=D("100.6"),
        opened_at=opened,
        trail_armed=True,
        trail_high=D("101"),
        trail_stop_price=D("97.6"),
    )
    armed_intents = engine.on_price(armed, D("99"), D("99"), _inst("AAA-USDT-SWAP"), Decimal("1000"), now=now)
    assert not any(i.payload.get("close_reason") == "time_stop" for i in armed_intents)


def test_wave_does_not_use_time_stop():
    engine = StrategyEngine(engine_config("wave"))
    opened = datetime(2026, 8, 22, 0, 0, tzinfo=timezone.utc)
    cycle = _wave_cycle(
        lots=[_lot()],
        take_profit_price=D("100.6"),
        opened_at=opened,
    )
    intents = engine.on_price(
        cycle,
        D("99.5"),
        D("99.5"),
        _inst("AAA-USDT-SWAP"),
        Decimal("1000"),
        now=opened + timedelta(minutes=30),
    )
    assert not any(i.payload.get("close_reason") == "time_stop" for i in intents)


def test_pullback_trigger_snaps_to_tick_size():
    """触发价要拿去挂限价单，必须落在 tickSz 上，否则交易所会拒单。"""
    config = engine_config("pullback", pullback_pct="1.50")
    engine = StrategyEngine(config)
    inst = _inst("AAA-USDT-SWAP")
    inst["tickSz"] = "0.01"
    ranked = [_cand("AAA-USDT-SWAP", "20", last="123.45")]
    creates = [
        i
        for i in engine.on_ranking(ranked, [], {"AAA-USDT-SWAP": inst}, Decimal("1000"), False, True)
        if i.kind == IntentKind.CREATE_CYCLE
    ]
    # 123.45 × (1 - 1.5%) = 121.59825，向下取整到 0.01
    assert creates[0].payload["pullback_price"] == "121.59"

    cycle = _wave_cycle(
        status=CycleStatus.WATCHING,
        anchor_price=D("123.45"),
        levels=[WaveLevelQuote(1, D("123.45"))],
        filled_levels=set(),
        lots=[],
    )
    above = engine.on_price(cycle, D("121.60"), D("121.60"), inst, Decimal("1000"))
    assert not any(i.kind == IntentKind.FILL_LEVEL for i in above)
    hit = engine.on_price(cycle, D("121.59"), D("121.59"), inst, Decimal("1000"))
    fills = [i for i in hit if i.kind == IntentKind.FILL_LEVEL]
    assert len(fills) == 1
    assert fills[0].payload["target_price"] == "121.59"


def test_last_level_stop_can_be_disabled():
    """after_last_level_pct=0 时唯一止损点是相对均价的那个。"""
    engine = StrategyEngine(
        engine_config(
            "short",
            stop_loss_after_last_level_pct="0",
            stop_loss_max_avg_drawdown_pct="2.00",
        )
    )
    cycle = _wave_cycle(
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot()],
        take_profit_price=D("100.6"),
    )
    inside = engine.on_price(cycle, D("98.5"), D("98.5"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert not any(i.kind == IntentKind.CLOSE_CYCLE for i in inside)
    hit = engine.on_price(cycle, D("98"), D("98"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    closes = [i for i in hit if i.kind == IntentKind.CLOSE_CYCLE]
    assert len(closes) == 1
    assert closes[0].payload["close_reason"] == "stop_loss"


def test_max_hold_closes_regardless_of_direction():
    """到期平仓不看浮盈浮亏，和条件时间止损不同。"""
    engine = StrategyEngine(engine_config("short", max_hold_minutes=30))
    opened = datetime(2026, 8, 22, 0, 0, tzinfo=timezone.utc)
    for price in (D("99.5"), D("100.4")):
        cycle = _wave_cycle(
            levels=[WaveLevelQuote(1, D("100"))],
            filled_levels={1},
            lots=[_lot()],
            take_profit_price=D("100.6"),
            opened_at=opened,
        )
        early = engine.on_price(
            cycle, price, price, _inst("AAA-USDT-SWAP"), Decimal("1000"),
            now=opened + timedelta(minutes=29),
        )
        assert not any(i.payload.get("close_reason") == "max_hold" for i in early)
        hit = engine.on_price(
            cycle, price, price, _inst("AAA-USDT-SWAP"), Decimal("1000"),
            now=opened + timedelta(minutes=30),
        )
        closes = [i for i in hit if i.kind == IntentKind.CLOSE_CYCLE]
        assert len(closes) == 1
        assert closes[0].payload["close_reason"] == "max_hold"


def test_pullback_watch_expires_after_timeout():
    """基准价是入榜那根 15m 的收盘价，等太久就过期，应该放弃信号而不是继续挂着。"""
    engine = StrategyEngine(
        engine_config("pullback", pullback_pct="1.50", pullback_timeout_minutes=60)
    )
    started = datetime(2026, 8, 22, 0, 0, tzinfo=timezone.utc)
    cycle = _wave_cycle(
        status=CycleStatus.WATCHING,
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels=set(),
        lots=[],
        watch_started_at=started,
    )
    inst = _inst("AAA-USDT-SWAP")
    early = engine.on_price(
        cycle, D("99"), D("99"), inst, Decimal("1000"), now=started + timedelta(minutes=59)
    )
    assert not any(i.kind == IntentKind.DROP_WATCH for i in early)
    expired = engine.on_price(
        cycle, D("98"), D("98"), inst, Decimal("1000"), now=started + timedelta(minutes=60)
    )
    drops = [i for i in expired if i.kind == IntentKind.DROP_WATCH]
    assert len(drops) == 1
    assert drops[0].payload["reason_code"] == "pullback_timeout"
    assert not any(i.kind == IntentKind.FILL_LEVEL for i in expired)


def test_pending_limit_also_expires_after_pullback_timeout():
    """挂出去之后超时同样放弃，后续由执行层去交易所撤单。"""
    engine = StrategyEngine(
        engine_config("pullback", pullback_pct="1.50", pullback_timeout_minutes=60)
    )
    started = datetime(2026, 8, 22, 0, 0, tzinfo=timezone.utc)
    cycle = _wave_cycle(
        status=CycleStatus.ENTRY_PENDING,
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels=set(),
        lots=[],
        watch_started_at=started,
    )
    inst = _inst("AAA-USDT-SWAP")
    early = engine.on_price(
        cycle, D("99"), D("99"), inst, Decimal("1000"), now=started + timedelta(minutes=59)
    )
    assert early == []
    expired = engine.on_price(
        cycle, D("99"), D("99"), inst, Decimal("1000"), now=started + timedelta(minutes=60)
    )
    drops = [i for i in expired if i.kind == IntentKind.DROP_WATCH]
    assert len(drops) == 1
    assert drops[0].payload["reason_code"] == "pullback_timeout"


def test_short_pullback_enters_on_rally():
    """做空：入榜价上方反弹到位才开空。"""
    engine = StrategyEngine(
        engine_config(
            "short",
            direction="short",
            pullback_pct="1.50",
            entry_mode="pullback_on_rank",
        )
    )
    cycle = _wave_cycle(
        status=CycleStatus.WATCHING,
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels=set(),
        lots=[],
        anchor_price=D("100"),
    )
    inst = _inst("AAA-USDT-SWAP")
    # 还没反弹够：101 < 101.5
    wait = engine.on_price(cycle, D("101"), D("101"), inst, Decimal("1000"))
    assert not any(i.kind == IntentKind.FILL_LEVEL for i in wait)
    # 反弹到位
    hit = engine.on_price(cycle, D("101.5"), D("101.5"), inst, Decimal("1000"))
    fills = [i for i in hit if i.kind == IntentKind.FILL_LEVEL]
    assert len(fills) == 1
    assert fills[0].payload["level"] == 1


def test_short_on_pullback_enters_on_dip():
    """镜像空：热币回踩到位后开空，而不是等反弹。"""
    engine = StrategyEngine(
        engine_config(
            "short_fade",
            direction="short",
            short_on_pullback=True,
            pullback_pct="1.00",
            entry_mode="pullback_on_rank",
        )
    )
    ranked = [_cand("AAA-USDT-SWAP", "20")]
    instruments = {"AAA-USDT-SWAP": _inst("AAA-USDT-SWAP")}
    first = engine.on_ranking(ranked, [], instruments, Decimal("1000"), False, True)
    creates = [i for i in first if i.kind == IntentKind.CREATE_CYCLE]
    assert len(creates) == 1
    assert "回调再开空" in creates[0].reason
    assert creates[0].payload["direction"] == "short"
    cycle = CycleState(
        cycle_id=creates[0].payload["cycle_id"],
        short_id=creates[0].payload["short_id"],
        inst_id="AAA-USDT-SWAP",
        status=CycleStatus.WATCHING,
        anchor_price=D("100"),
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels=set(),
        lots=[],
        take_profit_price=None,
        entry_rank=1,
        entry_change_24h=D("20"),
        in_ranking=True,
        direction="short",
        config_snapshot={"short_on_pullback": True},
    )
    inst = instruments["AAA-USDT-SWAP"]
    too_high = engine.on_price(cycle, D("99.5"), D("99.5"), inst, Decimal("1000"))
    assert not any(i.kind == IntentKind.FILL_LEVEL for i in too_high)
    bounce = engine.on_price(cycle, D("101.5"), D("101.5"), inst, Decimal("1000"))
    assert not any(i.kind == IntentKind.FILL_LEVEL for i in bounce)
    hit = engine.on_price(cycle, D("99"), D("99"), inst, Decimal("1000"))
    fills = [i for i in hit if i.kind == IntentKind.FILL_LEVEL]
    assert len(fills) == 1
    assert fills[0].reason == "入榜后回调到位，开空第一档"


def test_wave_fade_adds_on_further_dump():
    """波差空：第一档回调开空后，价格继续下跌才加第二档。"""
    engine = StrategyEngine(
        engine_config(
            "wave_fade",
            direction="short",
            short_on_pullback=True,
            max_levels=2,
            max_levels_per_instrument=2,
            wave_gap_pct="3.33",
        )
    )
    cycle = _wave_cycle(direction="short", config_snapshot={"short_on_pullback": True})
    intents = engine.on_price(cycle, D("96.67"), D("96.67"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    fills = [i for i in intents if i.kind == IntentKind.FILL_LEVEL]
    assert len(fills) == 1
    assert fills[0].payload["level"] == 2


def test_short_take_profit_below_entry():
    engine = StrategyEngine(
        engine_config(
            "short",
            direction="short",
            take_profit_trail_min_levels=99,
            stop_loss_max_avg_drawdown_pct="3.00",
        )
    )
    cycle = _wave_cycle(
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot()],
        take_profit_price=D("99"),
    )
    # 价格跌到止盈价以下 → 空头止盈
    hit = engine.on_price(cycle, D("98.5"), D("98.5"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    closes = [i for i in hit if i.kind == IntentKind.CLOSE_CYCLE]
    assert len(closes) == 1
    assert closes[0].payload["close_reason"] == "take_profit"
    # 价格上涨触及止损
    miss = engine.on_price(cycle, D("103.5"), D("103.5"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    stops = [i for i in miss if i.kind == IntentKind.CLOSE_CYCLE]
    assert len(stops) == 1
    assert stops[0].payload["close_reason"] == "stop_loss"


def test_structure_signal_uses_1r_stop_and_target():
    engine = StrategyEngine(load_strategy_config(ROOT / "config" / "strategy.demo.yaml", "h2l2"))
    cycle = CycleState(
        cycle_id="s1",
        short_id="S1",
        inst_id="BTC-USDT-SWAP",
        status=CycleStatus.OPEN,
        anchor_price=D("100"),
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot("100")],
        take_profit_price=None,
        entry_rank=0,
        entry_change_24h=D("0"),
        direction="long",
        config_snapshot={"signal_stop_price": "98", "signal_take_profit_price": "102"},
    )
    inst = _inst("BTC-USDT-SWAP")
    tp = engine.after_fill(cycle, inst)
    assert tp is not None
    assert tp.payload["take_profit_price"] == "102"
    assert engine._effective_stop_price(cycle) == D("98")
    hit_stop = engine.on_price(cycle, D("97.5"), D("97.5"), inst, Decimal("1000"))
    assert any(i.payload.get("close_reason") == "stop_loss" for i in hit_stop)
    cycle.take_profit_price = D("102")
    hit_tp = engine.on_price(cycle, D("102.5"), D("102.5"), inst, Decimal("1000"))
    assert any(i.payload.get("close_reason") == "take_profit" for i in hit_tp)


def test_structure_stop_order_defers_until_break():
    from app.strategy.mnq_structure import StructureSignal

    engine = StrategyEngine(load_strategy_config(ROOT / "config" / "strategy.demo.yaml", "h2l2"))
    inst = _inst("BTC-USDT-SWAP")
    signal = StructureSignal(
        kind="h2",
        direction="long",
        entry=101.0,
        stop=98.0,
        target=104.0,
        reason="H2",
        order_style="stop",
    )
    intent = engine.create_structure_cycle("BTC-USDT-SWAP", D("100"), inst, Decimal("1000"), signal)
    assert intent.payload["defer_entry"] is True
    assert intent.payload["levels"][0]["target_price"] == "101.0"
    cycle = CycleState(
        cycle_id="w1",
        short_id="W1",
        inst_id="BTC-USDT-SWAP",
        status=CycleStatus.WATCHING,
        anchor_price=D("100"),
        levels=[WaveLevelQuote(1, D("101"))],
        filled_levels=set(),
        lots=[],
        take_profit_price=None,
        entry_rank=0,
        entry_change_24h=D("0"),
        direction="long",
        config_snapshot={
            "signal_kind": "h2",
            "signal_entry_price": "101",
            "signal_order_style": "stop",
            "signal_stop_price": "98",
        },
    )
    miss = engine.on_price(cycle, D("100.2"), D("100.2"), inst, Decimal("1000"))
    assert miss == []
    hit = engine.on_price(cycle, D("101.2"), D("101.2"), inst, Decimal("1000"))
    fills = [i for i in hit if i.kind == IntentKind.FILL_LEVEL]
    assert len(fills) == 1


def test_ribbon_lock_stop_is_strict_and_does_not_fire_on_touch():
    engine = StrategyEngine(load_strategy_config(ROOT / "config" / "strategy.demo.yaml", "ribbon"))
    inst = _inst("BTC-USDT-SWAP")
    cycle = CycleState(
        cycle_id="r1",
        short_id="R1",
        inst_id="BTC-USDT-SWAP",
        status=CycleStatus.OPEN,
        anchor_price=D("100"),
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot("100")],
        take_profit_price=D("104"),
        entry_rank=0,
        entry_change_24h=D("0"),
        direction="long",
        config_snapshot={
            "signal_kind": "ribbon_long",
            "signal_stop_price": "102",
            "signal_take_profit_price": "104",
            "signal_locked_1r": True,
        },
    )
    sit = engine.on_price(cycle, D("102"), D("102"), inst, Decimal("1000"))
    assert not any(i.payload.get("close_reason") == "stop_loss" for i in sit)
    cross = engine.on_price(cycle, D("101.5"), D("101.5"), inst, Decimal("1000"))
    assert any(i.payload.get("close_reason") == "stop_loss" for i in cross)
