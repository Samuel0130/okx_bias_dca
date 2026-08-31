from datetime import datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.decimal_utils import D, ZERO
from app.execution.fill_sync import (
    align_positions_with_exchange,
    rebuild_cycle_from_open_orders,
)
from app.models.tables import Base, InstrumentMetadata, Order, StrategyCycle, StrategyLedger, WaveLevel
from app.strategy.state_machine import CycleStatus


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        yield db
    await engine.dispose()


async def _open_cycle(session, *, status: str, pos: str, reason: str | None = None):
    ledger = StrategyLedger(
        name="scalp_a",
        initial_equity=D("1000"),
        current_equity=D("1000"),
        available_equity=D("1000"),
        peak_equity=D("1000"),
        started_at=datetime(2026, 8, 30, tzinfo=timezone.utc),
    )
    session.add(ledger)
    await session.flush()
    cycle = StrategyCycle(
        short_id="REC001",
        ledger_id=ledger.id,
        inst_id="NOT-USDT-SWAP",
        direction="short",
        status=status,
        position_contracts=D(pos),
        average_price=D("0.001"),
        anchor_price=D("0.001"),
        wave_gap_pct=D("2"),
        max_levels=1,
        calculation_mode="geometric",
        sizing_mode="equity_margin_pct",
        take_profit_mode="net_profit",
        close_reason=reason,
        realized_pnl=D("3.85"),
        config_snapshot_json={},
        started_at=datetime(2026, 8, 31, 1, tzinfo=timezone.utc),
        closed_at=datetime(2026, 8, 31, 1, 23, tzinfo=timezone.utc) if status == CycleStatus.CLOSED.value else None,
    )
    session.add(cycle)
    await session.flush()
    level = WaveLevel(
        cycle_id=cycle.id,
        inst_id=cycle.inst_id,
        level_number=1,
        target_price=D("0.001"),
        fill_avg_price=D("0.001"),
        filled_contracts=D(pos),
        status="FILLED" if D(pos) > ZERO else "CLOSED",
    )
    session.add(level)
    await session.flush()
    session.add(
        Order(
            cycle_id=cycle.id,
            level_id=level.id,
            inst_id=cycle.inst_id,
            client_order_id="WDCAREC001L01OPEN01",
            side="sell",
            position_side="short",
            action="OPEN",
            ord_type="market",
            target_sz=D("500"),
            filled_sz=D("500"),
            avg_px=D("0.001"),
            status="FILLED",
        )
    )
    await session.flush()
    session.add(
        InstrumentMetadata(
            inst_id=cycle.inst_id,
            inst_type="SWAP",
            settle_ccy="USDT",
            ct_val="0.01",
            ct_mult="1",
            state="live",
        )
    )
    await session.flush()
    return cycle, ledger, level


@pytest.mark.asyncio
async def test_rebuild_skips_closed_cycle(session):
    cycle, _, _ = await _open_cycle(session, status=CycleStatus.CLOSED.value, pos="0", reason="take_profit")
    assert await rebuild_cycle_from_open_orders(session, cycle) is False
    assert cycle.status == CycleStatus.CLOSED.value
    assert cycle.close_reason == "take_profit"
    assert D(str(cycle.position_contracts)) == ZERO
    assert D(str(cycle.realized_pnl)) == D("3.85")


@pytest.mark.asyncio
async def test_rebuild_does_not_restore_after_filled_close(session):
    cycle, ledger, _ = await _open_cycle(session, status=CycleStatus.OPEN.value, pos="0", reason="max_hold")
    session.add(
        Order(
            cycle_id=cycle.id,
            inst_id=cycle.inst_id,
            client_order_id="WDCAREC001MHCLOSE01",
            side="buy",
            position_side="short",
            action="CLOSE",
            ord_type="market",
            target_sz=D("500"),
            filled_sz=D("500"),
            avg_px=D("0.0009"),
            status="FILLED",
        )
    )
    await session.flush()
    assert await rebuild_cycle_from_open_orders(session, cycle) is False
    assert cycle.status == CycleStatus.CLOSED.value
    assert cycle.close_reason == "max_hold"
    assert D(str(cycle.position_contracts)) == ZERO
    assert D(str(ledger.realized_pnl)) == ZERO


@pytest.mark.asyncio
async def test_align_does_not_trim_closed_cycle_to_reconcile_qty(session):
    cycle, ledger, _ = await _open_cycle(session, status=CycleStatus.CLOSED.value, pos="0", reason="take_profit")
    await align_positions_with_exchange(session, [], [cycle])
    assert cycle.close_reason == "take_profit"
    assert cycle.status == CycleStatus.CLOSED.value
    assert D(str(cycle.realized_pnl)) == D("3.85")
    assert D(str(ledger.realized_pnl)) == ZERO


@pytest.mark.asyncio
async def test_align_skips_trim_when_close_order_is_inflight(session):
    cycle, ledger, _ = await _open_cycle(session, status=CycleStatus.OPEN.value, pos="500")
    session.add(
        Order(
            cycle_id=cycle.id,
            inst_id=cycle.inst_id,
            client_order_id="WDCAREC001MHCLOSE01",
            side="buy",
            position_side="short",
            action="CLOSE",
            ord_type="market",
            target_sz=D("500"),
            filled_sz=D("0"),
            status="LIVE",
        )
    )
    await session.flush()
    await align_positions_with_exchange(session, [], [cycle])
    assert cycle.status == CycleStatus.OPEN.value
    assert cycle.close_reason is None
    assert D(str(cycle.position_contracts)) == D("500")
    assert D(str(ledger.realized_pnl)) == ZERO


@pytest.mark.asyncio
async def test_align_still_trims_true_ghost_without_close_order(session):
    cycle, _, _ = await _open_cycle(session, status=CycleStatus.OPEN.value, pos="500")
    await align_positions_with_exchange(
        session,
        [],
        [cycle],
    )
    assert cycle.status == CycleStatus.CLOSED.value
    assert cycle.close_reason == "reconcile_qty"
