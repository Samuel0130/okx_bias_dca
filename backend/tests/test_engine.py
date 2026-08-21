from decimal import Decimal

import pytest

from app.config.loader import load_strategy_config
from app.core.decimal_utils import D
from app.ranking.engine import RankingCandidate
from app.strategy.engine import CycleState, IntentKind, StrategyEngine
from app.strategy.level_calculator import WaveLevelQuote, build_wave_levels
from app.strategy.state_machine import CycleStatus, InvalidTransitionError, transition
from app.strategy.take_profit import PositionLot, stop_price_from_last_fill, trailing_stop_price
from tests.conftest import ROOT, demo_config


def _cand(inst: str, change: str, last: str = "100") -> RankingCandidate:
    return RankingCandidate(
        inst_id=inst,
        last=D(last),
        open_24h=D("90"),
        change_24h=D(change),
        vol_24h=D("1"),
        vol_ccy_24h=D("1"),
        quote_volume_est=D("100"),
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
    engine = StrategyEngine(demo_config())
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
        _wave_cycle(cycle_id="a", short_id="A", inst_id="OLD1-USDT-SWAP"),
        _wave_cycle(cycle_id="b", short_id="B", inst_id="OLD2-USDT-SWAP"),
        _wave_cycle(cycle_id="c", short_id="C", inst_id="OLD3-USDT-SWAP"),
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
    assert not any("max_active_instruments" in i.reason for i in intents)


def test_invalid_transition():
    with pytest.raises(InvalidTransitionError):
        transition(CycleStatus.CLOSED, CycleStatus.OPEN, "nope")


def _lot(price: str = "100") -> PositionLot:
    return PositionLot(price=D(price), contracts=D("1"), fee=D("0.05"), notional=D("100"))


def test_short_stops_after_last_level_drop():
    engine = StrategyEngine(demo_config())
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
    engine = StrategyEngine(demo_config())
    cycle = _wave_cycle(
        levels=[WaveLevelQuote(1, D("100"))],
        filled_levels={1},
        lots=[_lot()],
        take_profit_price=D("100.6"),
    )
    intents = engine.on_price(cycle, D("97.5"), D("97.5"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert not any(i.kind == IntentKind.CLOSE_CYCLE for i in intents)


def test_wave_does_not_stop_before_last_level():
    config = load_strategy_config(ROOT / "config" / "strategy.demo.yaml", profile="wave")
    engine = StrategyEngine(config)
    levels = build_wave_levels(D("100"), D("3.33"), 10, "geometric", D("0.01"), "floor")
    cycle = _wave_cycle(
        levels=levels,
        filled_levels=set(range(1, 10)),
        lots=[_lot()],
        take_profit_price=D("110"),
    )
    px = levels[8].target_price * D("0.90")
    intents = engine.on_price(cycle, px, px, _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert not any(i.payload.get("close_reason") == "stop_loss" for i in intents)


def test_wave_stops_after_level_ten():
    config = load_strategy_config(ROOT / "config" / "strategy.demo.yaml", profile="wave")
    engine = StrategyEngine(config)
    levels = build_wave_levels(D("100"), D("3.33"), 10, "geometric", D("0.01"), "floor")
    cycle = _wave_cycle(
        levels=levels,
        filled_levels=set(range(1, 11)),
        lots=[_lot()],
        take_profit_price=D("110"),
    )
    stop = stop_price_from_last_fill(levels[-1].target_price, D("3.33"))
    intents = engine.on_price(cycle, stop, stop, _inst("AAA-USDT-SWAP"), Decimal("1000"))
    closes = [i for i in intents if i.kind == IntentKind.CLOSE_CYCLE]
    assert len(closes) == 1
    assert closes[0].payload["close_reason"] == "stop_loss"


def test_take_profit_arms_trail_instead_of_closing():
    engine = StrategyEngine(demo_config())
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
    engine = StrategyEngine(demo_config())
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
    assert D(trail.payload["trail_stop_price"]) == trailing_stop_price(D("120"), D("3.33"), D("100.6"))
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
    config = demo_config()
    config.take_profit_trail_enabled = False
    engine = StrategyEngine(config)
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


def test_wave_does_not_arm_trail_before_min_levels():
    config = load_strategy_config(ROOT / "config" / "strategy.demo.yaml", profile="wave")
    engine = StrategyEngine(config)
    cycle = _wave_cycle(
        levels=build_wave_levels(D("100"), D("3.33"), 10, "geometric", D("0.01"), "floor"),
        filled_levels={1, 2, 3},
        lots=[_lot()],
        take_profit_price=D("100.6"),
    )
    intents = engine.on_price(cycle, D("110"), D("110"), _inst("AAA-USDT-SWAP"), Decimal("1000"))
    assert not any(i.kind == IntentKind.UPDATE_TRAIL for i in intents)
    assert not any(i.kind == IntentKind.CLOSE_CYCLE for i in intents)


def test_wave_arms_trail_from_level_four():
    config = load_strategy_config(ROOT / "config" / "strategy.demo.yaml", profile="wave")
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
    assert D(trails[0].payload["trail_stop_price"]) == trailing_stop_price(D("110"), D("3.33"), D("100.6"))
