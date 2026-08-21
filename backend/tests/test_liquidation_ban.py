from datetime import datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.decimal_utils import D
from app.core.scheduler_time import same_candle_open
from app.models.tables import Base, StrategyCycle, StrategyLedger
from app.strategy.liquidation import (
    FORCED_CLOSE,
    banned_set,
    keep_forced_close,
    load_banned_inst_ids,
    remember_forced_close,
)
from app.strategy.state_machine import CycleStatus


def test_remember_forced_close_is_sticky():
    ledger = StrategyLedger(
        name="wave",
        initial_equity=D("1000"),
        current_equity=D("1000"),
        available_equity=D("1000"),
        peak_equity=D("1000"),
        liquidated_inst_ids=[],
    )
    remember_forced_close(ledger, "BOME-USDT-SWAP")
    remember_forced_close(ledger, "BOME-USDT-SWAP")
    remember_forced_close(ledger, "ASTER-USDT-SWAP")
    assert banned_set(ledger) == {"ASTER-USDT-SWAP", "BOME-USDT-SWAP"}


def test_keep_forced_close_survives_later_fill():
    assert keep_forced_close(FORCED_CLOSE, "take_profit") == FORCED_CLOSE
    assert keep_forced_close("stop_loss", "take_profit") == "take_profit"
    assert keep_forced_close(None, "take_profit") == "take_profit"


def test_same_candle_open_ignores_timezone():
    aware = datetime(2026, 8, 21, 18, 45, tzinfo=timezone.utc)
    naive = datetime(2026, 8, 21, 18, 45, 0, 123000)
    assert same_candle_open(aware, naive)
    assert not same_candle_open(aware, datetime(2026, 8, 21, 19, 0, tzinfo=timezone.utc))


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        yield db
    await engine.dispose()


@pytest.mark.asyncio
async def test_load_banned_merges_cycles_and_ledger(session):
    ledger = StrategyLedger(
        name="wave",
        initial_equity=D("1000"),
        current_equity=D("1000"),
        available_equity=D("1000"),
        peak_equity=D("1000"),
        liquidated_inst_ids=["AXS-USDT-SWAP"],
    )
    session.add(ledger)
    await session.flush()
    session.add(
        StrategyCycle(
            short_id="ABC123",
            ledger_id=ledger.id,
            inst_id="BOME-USDT-SWAP",
            status=CycleStatus.CLOSED.value,
            anchor_price=D("1"),
            wave_gap_pct=D("3"),
            max_levels=4,
            calculation_mode="geometric",
            sizing_mode="equity_margin_pct",
            take_profit_mode="net",
            close_reason=FORCED_CLOSE,
            config_snapshot_json={},
        )
    )
    await session.flush()
    banned = await load_banned_inst_ids(session, ledger, enabled=True)
    assert banned == {"AXS-USDT-SWAP", "BOME-USDT-SWAP"}
    assert banned_set(ledger) == {"AXS-USDT-SWAP", "BOME-USDT-SWAP"}
    assert await load_banned_inst_ids(session, ledger, enabled=False) == set()
