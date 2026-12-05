import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.decimal_utils import D
from app.execution.fill_sync import rebuild_cycle_from_open_orders, sync_open_order_to_cycle
from app.models.tables import Base, Fill, InstrumentMetadata, Order, StrategyCycle, StrategyLedger, WaveLevel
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
        session.add(
            InstrumentMetadata(
                inst_id=cycle.inst_id,
                inst_type="SWAP",
                settle_ccy="USDT",
                ct_val="1",
                ct_mult="1",
                lot_sz="1",
                min_sz="1",
                tick_sz="0.0001",
                state="live",
            )
        )
        assert await sync_open_order_to_cycle(session, order) is True
        assert cycle.status == CycleStatus.OPEN.value
        assert cycle.position_contracts == D("300")
        assert level.status == "FILLED"
        assert await rebuild_cycle_from_open_orders(session, cycle) is True
    await engine.dispose()


@pytest.mark.asyncio
async def test_rebuild_closes_cycle_when_only_tiny_residual_remains():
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
            short_id="ABC124",
            ledger_id=ledger.id,
            inst_id="ARB-USDT-SWAP",
            direction="long",
            status=CycleStatus.OPEN.value,
            position_contracts=D("0.0000000000005"),
            average_price=D("0.135"),
            anchor_price=D("0.135"),
            wave_gap_pct=D("0"),
            max_levels=1,
            calculation_mode="geometric",
            sizing_mode="equity_margin_pct",
            take_profit_mode="net_profit",
            close_reason="trail_stop",
            config_snapshot_json={},
            started_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
        )
        session.add(cycle)
        await session.flush()
        session.add(
            InstrumentMetadata(
                inst_id=cycle.inst_id,
                inst_type="SWAP",
                settle_ccy="USDT",
                ct_val="1",
                ct_mult="1",
                lot_sz="0.1",
                min_sz="0.1",
                tick_sz="0.0001",
                state="live",
            )
        )
        session.add(
            Order(
                cycle_id=cycle.id,
                inst_id=cycle.inst_id,
                client_order_id="ARBOPEN1",
                side="buy",
                position_side="long",
                action="OPEN",
                ord_type="market",
                target_sz=D("147.9"),
                filled_sz=D("147.9"),
                avg_px=D("0.135"),
                status="FILLED",
            )
        )
        session.add(
            Order(
                cycle_id=cycle.id,
                inst_id=cycle.inst_id,
                client_order_id="ARBCLOSE1",
                side="sell",
                position_side="long",
                action="CLOSE",
                ord_type="market",
                target_sz=D("147.9"),
                filled_sz=D("147.9"),
                avg_px=D("0.1336"),
                status="FILLED",
            )
        )
        await session.commit()

        assert await rebuild_cycle_from_open_orders(session, cycle) is False
        assert cycle.position_contracts == D("0")
        assert cycle.status == CycleStatus.CLOSED.value
        assert cycle.closed_at is not None
    await engine.dispose()


@pytest.mark.asyncio
async def test_rebuild_closes_ghost_local_qty_when_close_fills_cover_opens():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        ledger = StrategyLedger(
            name="bias_cross",
            initial_equity=D("1000"),
            current_equity=D("1000"),
            available_equity=D("1000"),
            peak_equity=D("1000"),
            started_at=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        session.add(ledger)
        await session.flush()
        cycle = StrategyCycle(
            short_id="C0FD4E",
            ledger_id=ledger.id,
            inst_id="XRP-USDT-SWAP",
            direction="short",
            status=CycleStatus.OPEN.value,
            position_contracts=D("8"),
            average_price=D("0.72465"),
            anchor_price=D("0.7181"),
            wave_gap_pct=D("1.5"),
            max_levels=5,
            calculation_mode="geometric",
            sizing_mode="equity_margin_pct",
            take_profit_mode="net_profit",
            close_reason="bias_persist",
            config_snapshot_json={},
            started_at=datetime(2026, 12, 5, 1, 3, tzinfo=timezone.utc),
        )
        session.add(cycle)
        await session.flush()
        open_ord = Order(
            cycle_id=cycle.id,
            inst_id=cycle.inst_id,
            client_order_id="WDCAC0FD4EL01OPEN01",
            side="sell",
            position_side="short",
            action="OPEN",
            ord_type="market",
            target_sz=D("8"),
            filled_sz=D("8"),
            avg_px=D("0.7181"),
            status="FILLED",
        )
        close_ord = Order(
            cycle_id=cycle.id,
            inst_id=cycle.inst_id,
            client_order_id="WDCAC0FD4ETPCLOSE01",
            side="buy",
            position_side="short",
            action="CLOSE",
            ord_type="market",
            target_sz=D("8"),
            filled_sz=D("8"),
            avg_px=D("0.7092"),
            status="FILLED",
        )
        session.add_all([open_ord, close_ord])
        await session.flush()
        session.add(
            Fill(
                fill_id="xrp-tp",
                order_id=close_ord.id,
                inst_id=cycle.inst_id,
                side="buy",
                position_side="short",
                price=D("0.7092"),
                size=D("8"),
                fee=D("0"),
                fee_currency="USDT",
                realized_pnl=D("0.7"),
                fill_time=datetime(2026, 12, 5, 1, 30, tzinfo=timezone.utc),
            )
        )
        await session.commit()
        assert await rebuild_cycle_from_open_orders(session, cycle) is False
        assert cycle.status == CycleStatus.CLOSED.value
        assert cycle.position_contracts == D("0")
    await engine.dispose()
