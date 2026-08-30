import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.decimal_utils import D
from app.execution.fill_sync import rebuild_cycle_from_open_orders, sync_open_order_to_cycle
from app.models.tables import Base, Order, StrategyCycle, StrategyLedger, WaveLevel
from app.strategy.state_machine import CycleStatus
from datetime import datetime, timezone


@pytest.mark.asyncio
async def test_sync_open_order_restores_watching_cycle_to_open():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        ledger = StrategyLedger(
            name="short",
            initial_equity=D("1000"),
            current_equity=D("1000"),
            available_equity=D("1000"),
            peak_equity=D("1000"),
            started_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
        )
        session.add(ledger)
        await session.flush()
        cycle = StrategyCycle(
            short_id="ABC123",
            ledger_id=ledger.id,
            inst_id="HOME-USDT-SWAP",
            direction="short",
            status=CycleStatus.WATCHING.value,
            position_contracts=D("0"),
            anchor_price=D("0.006"),
            wave_gap_pct=D("2"),
            max_levels=1,
            calculation_mode="geometric",
            sizing_mode="equity_margin_pct",
            take_profit_mode="net_profit",
            config_snapshot_json={},
            started_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
        )
        session.add(cycle)
        await session.flush()
        level = WaveLevel(
            cycle_id=cycle.id,
            inst_id=cycle.inst_id,
            level_number=1,
            target_price=D("0.006"),
            status="PENDING",
        )
        session.add(level)
        await session.flush()
        order = Order(
            cycle_id=cycle.id,
            level_id=level.id,
            inst_id=cycle.inst_id,
            client_order_id="WDCAABC123L01OPEN01",
            side="sell",
            position_side="short",
            action="OPEN",
            ord_type="market",
            target_sz=D("300"),
            filled_sz=D("300"),
            avg_px=D("0.0064"),
            status="FILLED",
        )
        session.add(order)
        await session.flush()
        assert await sync_open_order_to_cycle(session, order) is True
        assert cycle.status == CycleStatus.OPEN.value
        assert cycle.position_contracts == D("300")
        assert level.status == "FILLED"
        assert await rebuild_cycle_from_open_orders(session, cycle) is True
    await engine.dispose()
