from app.core.decimal_utils import D, ZERO
import pytest
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.execution.fill_sync import ingest_fill, rebuild_realized_pnl_from_fills, resolve_fill_price_for_position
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


@pytest.mark.asyncio
async def test_unmatched_close_does_not_double_pnl_when_open_fills_exist():
    """手动 close-position 无 clOrdId：reduce 后 rebuild 不得按开仓成交复活仓位并双记盈亏。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        ledger = StrategyLedger(
            name="h2l2",
            initial_equity=D("1000"),
            current_equity=D("1000"),
            available_equity=D("1000"),
            peak_equity=D("1000"),
            started_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
        )
        session.add(ledger)
        await session.flush()
        cycle = StrategyCycle(
            short_id="H2DBL1",
            ledger_id=ledger.id,
            inst_id="ETH-USDT-SWAP",
            direction="long",
            status=CycleStatus.OPEN.value,
            position_contracts=D("8"),
            average_price=D("2495.65"),
            anchor_price=D("2495.65"),
            wave_gap_pct=D("0"),
            max_levels=1,
            calculation_mode="geometric",
            sizing_mode="equity_margin_pct",
            take_profit_mode="net_profit",
            total_fee=D("0.99826"),
            config_snapshot_json={},
        )
        session.add(cycle)
        await session.flush()
        level = WaveLevel(
            cycle_id=cycle.id,
            inst_id=cycle.inst_id,
            level_number=1,
            target_price=D("2495.65"),
            fill_avg_price=D("2495.65"),
            filled_contracts=D("8"),
            status="FILLED",
        )
        session.add(level)
        await session.flush()
        open_order = Order(
            cycle_id=cycle.id,
            level_id=level.id,
            inst_id=cycle.inst_id,
            client_order_id="WDCAH2DBL1TROPEN01",
            exchange_order_id="ex-open-1",
            side="buy",
            position_side="long",
            action="OPEN",
            ord_type="limit",
            target_sz=D("8"),
            filled_sz=D("8"),
            avg_px=D("2495.65"),
            status="FILLED",
        )
        session.add(open_order)
        await session.flush()
        session.add(
            Fill(
                fill_id="open-fill-1",
                order_id=open_order.id,
                exchange_order_id="ex-open-1",
                client_order_id=open_order.client_order_id,
                inst_id=cycle.inst_id,
                side="buy",
                position_side="long",
                price=D("2495.65"),
                size=D("8"),
                fee=D("0.99826"),
                fee_currency="USDT",
                realized_pnl=D("0"),
                fill_time=datetime(2026, 9, 6, 18, 0, tzinfo=timezone.utc),
                raw_response_json={},
            )
        )
        session.add(
            InstrumentMetadata(
                inst_id=cycle.inst_id,
                inst_type="SWAP",
                settle_ccy="USDT",
                ct_val="0.1",
                ct_mult="1",
                lot_sz="0.01",
                min_sz="0.01",
                tick_sz="0.01",
                state="live",
            )
        )
        await session.commit()

        # 两笔 close-position 成交（无 clOrdId），合计 fillPnl=10.208
        await ingest_fill(
            session,
            {
                "tradeId": "3382824519",
                "ordId": "",
                "clOrdId": "",
                "instId": "ETH-USDT-SWAP",
                "side": "sell",
                "posSide": "long",
                "fillSz": "5.75",
                "fillPx": "2508.41",
                "fee": "-0.721",
                "fillPnl": "7.337",
                "ts": str(int(datetime(2026, 9, 7, 0, 20, 29, tzinfo=timezone.utc).timestamp() * 1000)),
            },
            unmatched_close_reason="manual_flatten",
        )
        await ingest_fill(
            session,
            {
                "tradeId": "3382824518",
                "ordId": "",
                "clOrdId": "",
                "instId": "ETH-USDT-SWAP",
                "side": "sell",
                "posSide": "long",
                "fillSz": "2.25",
                "fillPx": "2508.41",
                "fee": "-0.282",
                "fillPnl": "2.871",
                "ts": str(int(datetime(2026, 9, 7, 0, 20, 29, tzinfo=timezone.utc).timestamp() * 1000)),
            },
            unmatched_close_reason="manual_flatten",
        )
        await session.commit()

        fresh = await session.get(StrategyCycle, cycle.id)
        led = await session.get(StrategyLedger, ledger.id)
        assert fresh is not None and led is not None
        assert fresh.status == CycleStatus.CLOSED.value
        assert D(str(fresh.position_contracts)) == D("0")
        # (2508.41-2495.65)*8*0.1 = 10.208；不得接近 20.4
        assert abs(D(str(fresh.realized_pnl)) - D("10.208")) < D("0.0001")
        assert abs(D(str(led.realized_pnl)) - D("10.208")) < D("0.0001")
        # 开仓费 + 两笔平仓费
        assert abs(D(str(fresh.total_fee)) - D("2.00126")) < D("0.0001")
    await engine.dispose()


@pytest.mark.asyncio
async def test_gate_close_fill_without_pnl_uses_average():
    """Gate my_trades 没有 fillPnl：止盈必须用均价算出已实现，不能记成 0。"""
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
            started_at=datetime(2026, 12, 3, tzinfo=timezone.utc),
        )
        session.add(ledger)
        await session.flush()
        cycle = StrategyCycle(
            short_id="C0BEFD",
            ledger_id=ledger.id,
            inst_id="DOGE-USDT-SWAP",
            direction="long",
            status=CycleStatus.OPEN.value,
            position_contracts=D("250"),
            average_price=D("0.05559"),
            anchor_price=D("0.05559"),
            wave_gap_pct=D("1.5"),
            max_levels=2,
            calculation_mode="geometric",
            sizing_mode="equity_margin_pct",
            take_profit_mode="net_profit",
            config_snapshot_json={},
        )
        session.add(cycle)
        await session.flush()
        order = Order(
            cycle_id=cycle.id,
            inst_id=cycle.inst_id,
            client_order_id="WDCAC0BEFDTPCLOSE01",
            exchange_order_id="56013526880546573",
            side="sell",
            position_side="long",
            action="CLOSE",
            ord_type="market",
            target_sz=D("250"),
            filled_sz=D("0"),
            status="FILLED",
        )
        session.add(order)
        session.add(
            InstrumentMetadata(
                inst_id=cycle.inst_id,
                inst_type="SWAP",
                settle_ccy="USDT",
                ct_val="10",
                ct_mult="1",
                ct_type="linear",
                lot_sz="1",
                min_sz="1",
                tick_sz="0.00001",
                state="live",
            )
        )
        await session.commit()
        ts = str(int(datetime(2026, 12, 4, 13, 30, 13, tzinfo=timezone.utc).timestamp() * 1000))
        await ingest_fill(
            session,
            {
                "tradeId": "238631139",
                "ordId": "56013526880546573",
                "clOrdId": "WDCAC0BEFDTPCLOSE01",
                "instId": "DOGE-USDT-SWAP",
                "side": "sell",
                "posSide": "long",
                "fillSz": "159",
                "fillPx": "0.05637",
                "fee": "0.043021584",
                "state": "filled",
                "ts": ts,
            },
        )
        await ingest_fill(
            session,
            {
                "tradeId": "238631140",
                "ordId": "56013526880546573",
                "clOrdId": "WDCAC0BEFDTPCLOSE01",
                "instId": "DOGE-USDT-SWAP",
                "side": "sell",
                "posSide": "long",
                "fillSz": "91",
                "fillPx": "0.05636",
                "fee": "0.024618048",
                "state": "filled",
                "ts": ts,
            },
        )
        await session.commit()
        fresh = await session.get(StrategyCycle, cycle.id)
        led = await session.get(StrategyLedger, ledger.id)
        assert fresh is not None and led is not None
        assert fresh.status == CycleStatus.CLOSED.value
        # Gate 账单：1.2402 + 0.7007 = 1.9409
        assert abs(D(str(fresh.realized_pnl)) - D("1.9409")) < D("0.0001")
        assert abs(D(str(led.realized_pnl)) - D("1.9409")) < D("0.0001")
        assert D(str(fresh.realized_pnl)) - D(str(fresh.total_fee)) > ZERO
    await engine.dispose()


@pytest.mark.asyncio
async def test_rebuild_realized_pnl_backfills_zero_close():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        ledger = StrategyLedger(
            name="bias_cross",
            initial_equity=D("1000"),
            current_equity=D("999"),
            available_equity=D("999"),
            peak_equity=D("1000"),
            realized_pnl=D("0"),
            total_fee=D("0.13"),
            started_at=datetime(2026, 12, 3, tzinfo=timezone.utc),
        )
        session.add(ledger)
        await session.flush()
        cycle = StrategyCycle(
            short_id="C0BEFD",
            ledger_id=ledger.id,
            inst_id="DOGE-USDT-SWAP",
            direction="long",
            status=CycleStatus.CLOSED.value,
            position_contracts=D("0"),
            average_price=D("0.05559"),
            anchor_price=D("0.05559"),
            wave_gap_pct=D("1.5"),
            max_levels=2,
            calculation_mode="geometric",
            sizing_mode="equity_margin_pct",
            take_profit_mode="net_profit",
            realized_pnl=D("0"),
            total_fee=D("0.134347632"),
            close_reason="take_profit",
            closed_at=datetime(2026, 12, 4, 13, 30, 13, tzinfo=timezone.utc),
            config_snapshot_json={},
        )
        session.add(cycle)
        await session.flush()
        open_order = Order(
            cycle_id=cycle.id,
            inst_id=cycle.inst_id,
            client_order_id="WDCAC0BEFDL01OPEN01",
            side="buy",
            position_side="long",
            action="OPEN",
            ord_type="market",
            status="FILLED",
            target_sz=D("125"),
            filled_sz=D("125"),
        )
        close_order = Order(
            cycle_id=cycle.id,
            inst_id=cycle.inst_id,
            client_order_id="WDCAC0BEFDTPCLOSE01",
            side="sell",
            position_side="long",
            action="CLOSE",
            ord_type="market",
            status="FILLED",
            target_sz=D("250"),
            filled_sz=D("250"),
        )
        session.add_all([open_order, close_order])
        await session.flush()
        session.add(
            Fill(
                fill_id="238542218",
                order_id=open_order.id,
                inst_id=cycle.inst_id,
                side="buy",
                position_side="long",
                price=D("0.05599"),
                size=D("125"),
                fee=D("0.033594"),
                fee_currency="USDT",
                realized_pnl=D("0"),
                fill_time=datetime(2026, 12, 3, 21, 0, tzinfo=timezone.utc),
            )
        )
        session.add(
            Fill(
                fill_id="238631139",
                order_id=close_order.id,
                inst_id=cycle.inst_id,
                side="sell",
                position_side="long",
                price=D("0.05637"),
                size=D("159"),
                fee=D("0.043021584"),
                fee_currency="USDT",
                realized_pnl=D("0"),
                fill_time=datetime(2026, 12, 4, 13, 30, 13, tzinfo=timezone.utc),
            )
        )
        session.add(
            Fill(
                fill_id="238631140",
                order_id=close_order.id,
                inst_id=cycle.inst_id,
                side="sell",
                position_side="long",
                price=D("0.05636"),
                size=D("91"),
                fee=D("0.024618048"),
                fee_currency="USDT",
                realized_pnl=D("0"),
                fill_time=datetime(2026, 12, 4, 13, 30, 13, tzinfo=timezone.utc),
            )
        )
        session.add(
            InstrumentMetadata(
                inst_id=cycle.inst_id,
                inst_type="SWAP",
                settle_ccy="USDT",
                ct_val="10",
                ct_mult="1",
                ct_type="linear",
                lot_sz="1",
                min_sz="1",
                tick_sz="0.00001",
                state="live",
            )
        )
        await session.commit()
        changed = await rebuild_realized_pnl_from_fills(session)
        await session.commit()
        assert changed == 1
        fresh = await session.get(StrategyCycle, cycle.id)
        led = await session.get(StrategyLedger, ledger.id)
        assert fresh is not None and led is not None
        assert abs(D(str(fresh.realized_pnl)) - D("1.9409")) < D("0.0001")
        assert abs(D(str(led.realized_pnl)) - D("1.9409")) < D("0.0001")
        again = await rebuild_realized_pnl_from_fills(session)
        assert again == 0
    await engine.dispose()
