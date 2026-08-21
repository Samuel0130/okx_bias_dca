from decimal import Decimal

import pytest

from app.core.decimal_utils import D
from app.ranking.engine import RankingCandidate
from app.strategy.engine import CycleState, IntentKind, StrategyEngine
from app.strategy.level_calculator import WaveLevelQuote
from app.strategy.state_machine import CycleStatus, InvalidTransitionError, transition
from tests.conftest import demo_config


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


def test_invalid_transition():
    with pytest.raises(InvalidTransitionError):
        transition(CycleStatus.CLOSED, CycleStatus.OPEN, "nope")
