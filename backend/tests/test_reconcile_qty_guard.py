from datetime import datetime, timezone

import pytest
from sqlalchemy import select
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
            created_at=datetime(2026, 8, 31, 1, tzinfo=timezone.utc),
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


@pytest.mark.asyncio
async def test_align_does_not_trim_recent_open_when_exchange_snapshot_empty(session):
    cycle, ledger, _ = await _open_cycle(session, status=CycleStatus.OPEN.value, pos="500")
    order = await session.scalar(select(Order).where(Order.cycle_id == cycle.id))
    order.created_at = datetime.now(timezone.utc)
    await session.flush()
    await align_positions_with_exchange(session, [], [cycle])
    assert cycle.status == CycleStatus.OPEN.value
    assert cycle.close_reason is None
    assert D(str(cycle.position_contracts)) == D("500")
    assert D(str(ledger.realized_pnl)) == ZERO


@pytest.mark.asyncio
async def test_align_does_not_net_isolated_against_cross(session):
    """同一 inst 的逐仓和混合仓不能轧差，否则对账会把刚成交的一边当幽灵仓平掉。"""
    ledgers = []
    cycles = []
    for name, short in (("bias", "ISO001"), ("bias_cross", "XSS001")):
        ledger = StrategyLedger(
            name=name,
            initial_equity=D("1000"),
            current_equity=D("1000"),
            available_equity=D("1000"),
            peak_equity=D("1000"),
            started_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
        )
        session.add(ledger)
        await session.flush()
        ledgers.append(ledger)
        cycle = StrategyCycle(
            short_id=short,
            ledger_id=ledger.id,
            inst_id="NEAR-USDT-SWAP",
            direction="long",
            status=CycleStatus.OPEN.value,
            position_contracts=D("2.2"),
            average_price=D("3.116"),
            anchor_price=D("3.116"),
            wave_gap_pct=D("1.5"),
            max_levels=5,
            calculation_mode="geometric",
            sizing_mode="equity_margin_pct",
            take_profit_mode="net_profit",
            config_snapshot_json={"margin_mode": "cross" if name.endswith("_cross") else "isolated"},
            started_at=datetime(2026, 12, 2, 17, tzinfo=timezone.utc),
        )
        session.add(cycle)
        await session.flush()
        session.add(
            WaveLevel(
                cycle_id=cycle.id,
                inst_id=cycle.inst_id,
                level_number=1,
                target_price=D("3.116"),
                fill_avg_price=D("3.116"),
                filled_contracts=D("2.2"),
                status="FILLED",
            )
        )
        cycles.append(cycle)
    session.add(
        InstrumentMetadata(
            inst_id="NEAR-USDT-SWAP",
            inst_type="SWAP",
            settle_ccy="USDT",
            ct_val="1",
            ct_mult="1",
            state="live",
        )
    )
    await session.flush()
    await align_positions_with_exchange(
        session,
        [
            {
                "instId": "NEAR-USDT-SWAP",
                "posSide": "long",
                "pos": "2.2",
                "mgnMode": "isolated",
                "avgPx": "3.116",
            },
            {
                "instId": "NEAR-USDT-SWAP",
                "posSide": "long",
                "pos": "2.2",
                "mgnMode": "cross",
                "avgPx": "3.116",
            },
        ],
        cycles,
    )
    assert [c.status for c in cycles] == [CycleStatus.OPEN.value, CycleStatus.OPEN.value]
    assert [str(c.position_contracts) for c in cycles] == ["2.2", "2.2"]
    assert [c.close_reason for c in cycles] == [None, None]
