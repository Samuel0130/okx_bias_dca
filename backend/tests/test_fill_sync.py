from app.core.decimal_utils import D
import pytest
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.execution.fill_sync import ingest_fill, resolve_fill_price_for_position
from app.models.tables import Base, Fill, InstrumentMetadata, Order, StrategyCycle, StrategyLedger, WaveLevel
from app.strategy.state_machine import CycleStatus


def test_resolve_fill_price_uses_mark_when_fill_deviates():
    payload = {
        "fillPx": "25.643",
        "fillMarkPx": "8.069",
    }
    px, adjusted = resolve_fill_price_for_position(payload)
    assert adjusted is True
    assert px == D("8.069")


def test_resolve_fill_price_keeps_fill_when_close_to_mark():
    payload = {
        "fillPx": "5.104",
        "fillMarkPx": "5.100",
    }
    px, adjusted = resolve_fill_price_for_position(payload)
    assert adjusted is False
    assert px == D("5.104")


def test_resolve_fill_price_falls_back_to_index():
    # 指数价不能替代成交价；没有 fillMarkPx 时必须保留 fillPx。
    payload = {
        "fillPx": "25.643",
        "fillIdxPx": "7.335",
    }
    px, adjusted = resolve_fill_price_for_position(payload)
    assert adjusted is False
    assert px == D("25.643")


def test_resolve_fill_price_ignores_index_near_fill():
    """ETH 这类正常基差：fill≈2496、index≈2488，必须记真实成交价。"""
    payload = {
        "fillPx": "2496.09",
        "fillIdxPx": "2488.4311",
    }
    px, adjusted = resolve_fill_price_for_position(payload)
    assert adjusted is False
    assert px == D("2496.09")


@pytest.mark.asyncio
async def test_close_fill_snaps_tiny_residual_position_to_zero():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        ledger = StrategyLedger(
            name="mid50",
            initial_equity=D("1000"),
            current_equity=D("1000"),
            available_equity=D("1000"),
            peak_equity=D("1000"),
            started_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
        )
        session.add(ledger)
        await session.flush()
        cycle = StrategyCycle(
            short_id="RES001",
            ledger_id=ledger.id,
            inst_id="ARB-USDT-SWAP",
            direction="long",
            status=CycleStatus.OPEN.value,
            position_contracts=D("147.900000000000005684"),
            average_price=D("0.135"),
            anchor_price=D("0.135"),
            wave_gap_pct=D("0"),
            max_levels=1,
            calculation_mode="geometric",
            sizing_mode="equity_margin_pct",
            take_profit_mode="net_profit",
            config_snapshot_json={},
        )
        session.add(cycle)
        await session.flush()
        level = WaveLevel(
            cycle_id=cycle.id,
            inst_id=cycle.inst_id,
            level_number=1,
            target_price=D("0.135"),
            fill_avg_price=D("0.135"),
            filled_contracts=D("147.900000000000005684"),
            status="FILLED",
        )
        session.add(level)
        order = Order(
            cycle_id=cycle.id,
            level_id=level.id,
            inst_id=cycle.inst_id,
            client_order_id="WDCARES001TRCLOSE01",
            exchange_order_id="ex-close-1",
            side="sell",
            position_side="long",
            action="CLOSE",
            ord_type="market",
            target_sz=D("147.9"),
            filled_sz=D("0"),
            avg_px=D("0.1336"),
            status="FILLED",
        )
        session.add(order)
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
        await session.commit()

        fill = await ingest_fill(
            session,
            {
                "tradeId": "close-fill-1",
                "ordId": "ex-close-1",
                "clOrdId": "WDCARES001TRCLOSE01",
                "instId": "ARB-USDT-SWAP",
                "side": "sell",
                "posSide": "long",
                "fillSz": "147.9",
                "fillPx": "0.1336",
                "fee": "-0.1",
                "fillPnl": "2.08",
                "state": "filled",
                "ts": str(int(datetime.now(timezone.utc).timestamp() * 1000)),
            },
        )
        await session.commit()

        assert fill is not None
        fresh_cycle = await session.get(StrategyCycle, cycle.id)
        fresh_order = await session.get(Order, order.id)
        fresh_fill = await session.get(Fill, fill.id)
        assert fresh_cycle is not None
        assert fresh_cycle.position_contracts == D("0")
        assert fresh_cycle.status == CycleStatus.CLOSED.value
        assert fresh_order is not None and fresh_order.status == "FILLED"
        assert fresh_fill is not None and fresh_fill.order_id == order.id
    await engine.dispose()
