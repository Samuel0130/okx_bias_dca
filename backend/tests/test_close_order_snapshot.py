from datetime import datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.decimal_utils import D, ZERO
from app.execution.fill_sync import (
    _inflight_close_qty,
    align_positions_with_exchange,
    apply_close_order_from_exchange,
)
from app.models.tables import Base, InstrumentMetadata, Order, StrategyCycle, StrategyLedger, WaveLevel
from app.strategy.liquidation import keep_forced_close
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


def test_keep_forced_close_preserves_stop_loss_over_reconcile():
    assert keep_forced_close("stop_loss", "reconcile_qty") == "stop_loss"
    assert keep_forced_close("take_profit", "reconcile_qty") == "take_profit"
    assert keep_forced_close(None, "reconcile_qty") == "reconcile_qty"
    assert keep_forced_close("stop_loss", "take_profit") == "take_profit"


async def _bnb_open(session, *, short: str, qty: str, avg: str):
    ledger = StrategyLedger(
        name=f"led-{short}",
        initial_equity=D("1000"),
        current_equity=D("1000"),
        available_equity=D("1000"),
        peak_equity=D("1000"),
        started_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )
    session.add(ledger)
    await session.flush()
    cycle = StrategyCycle(
        short_id=short,
        ledger_id=ledger.id,
        inst_id="BNB-USDT-SWAP",
        direction="long",
        status=CycleStatus.CLOSING.value,
        position_contracts=D(qty),
        average_price=D(avg),
        anchor_price=D(avg),
        wave_gap_pct=D("2"),
        max_levels=1,
        calculation_mode="geometric",
        sizing_mode="equity_margin_pct",
        take_profit_mode="net_profit",
        close_reason="stop_loss",
        total_fee=D("0.97"),
        config_snapshot_json={},
        started_at=datetime(2026, 9, 7, 2, tzinfo=timezone.utc),
    )
    session.add(cycle)
    await session.flush()
    level = WaveLevel(
        cycle_id=cycle.id,
        inst_id=cycle.inst_id,
        level_number=1,
        target_price=D(avg),
        fill_avg_price=D(avg),
        filled_contracts=D(qty),
        status="FILLED",
    )
    session.add(level)
    await session.flush()
    close = Order(
        cycle_id=cycle.id,
        inst_id=cycle.inst_id,
        client_order_id=f"WDCA{short}SLCLOSE01",
        exchange_order_id=f"ex-{short}",
        side="sell",
        position_side="long",
        action="CLOSE",
        ord_type="market",
        target_sz=D(qty),
        filled_sz=D(qty),
        status="FILLED",
    )
    session.add(close)
    session.add(
        InstrumentMetadata(
            inst_id="BNB-USDT-SWAP",
            inst_type="SWAP",
            settle_ccy="USDT",
            ct_val="0.01",
            ct_mult="1",
            lot_sz="1",
            min_sz="1",
            tick_sz="0.1",
            state="live",
        )
    )
    await session.commit()
    return cycle, ledger, close


@pytest.mark.asyncio
async def test_inflight_counts_filled_close_while_local_pos_remains(session):
    cycle, _ledger, _close = await _bnb_open(session, short="4BCB01", qty="260", avg="748.7")
    qty = await _inflight_close_qty(session, "BNB-USDT-SWAP", "long")
    assert qty == D("260")
    # 有 in-flight 时，交易所已空也不该 trim 成 reconcile 错账
    await align_positions_with_exchange(session, [], [cycle])
    fresh = await session.get(StrategyCycle, cycle.id)
    assert fresh is not None
    assert D(str(fresh.position_contracts)) == D("260")
    assert fresh.close_reason == "stop_loss"


@pytest.mark.asyncio
async def test_apply_close_order_snapshot_books_exchange_pnl(session):
    cycle, ledger, order = await _bnb_open(session, short="9B51FF", qty="262", avg="748.5")
    ok = await apply_close_order_from_exchange(
        session,
        order,
        {
            "state": "filled",
            "ordId": "ex-9B51FF",
            "accFillSz": "262",
            "avgPx": "741.3",
            "fee": "-0.971103",
            "pnl": "-19.1249961685823755",
            "tradeId": "1030427434",
            "side": "sell",
            "posSide": "long",
            "uTime": "1788766402652",
        },
    )
    await session.commit()
    assert ok is True
    fresh = await session.get(StrategyCycle, cycle.id)
    led = await session.get(StrategyLedger, ledger.id)
    assert fresh is not None and led is not None
    assert fresh.status == CycleStatus.CLOSED.value
    assert D(str(fresh.position_contracts)) == ZERO
    assert abs(D(str(fresh.realized_pnl)) - D("-19.1249961685823755")) < D("0.0001")
    assert abs(D(str(fresh.total_fee)) - D("1.941103")) < D("0.0001")
    assert fresh.close_reason == "stop_loss"
    assert abs(D(str(led.realized_pnl)) - D("-19.1249961685823755")) < D("0.0001")


@pytest.mark.asyncio
async def test_close_fills_after_flat_do_not_double_pnl(session):
    """仓位已平后再同步平仓 fill，不得把亏损再记一遍。"""
    from app.execution.fill_sync import ingest_fill
    from app.models.tables import Fill

    cycle, ledger, order = await _bnb_open(session, short="4BCB01", qty="260", avg="748.7")
    # 先按交易所订单快照入账
    assert await apply_close_order_from_exchange(
        session,
        order,
        {
            "state": "filled",
            "ordId": "ex-4BCB01",
            "accFillSz": "260",
            "avgPx": "741.3",
            "fee": "-0.96369",
            "pnl": "-18.9790038314176245",
            "tradeId": "1030427433",
            "side": "sell",
            "posSide": "long",
            "uTime": "1788766402366",
        },
    )
    await session.commit()
    # 随后真实分笔 fill 再到达
    await ingest_fill(
        session,
        {
            "tradeId": "1030427433",
            "ordId": "ex-4BCB01",
            "clOrdId": order.client_order_id,
            "instId": "BNB-USDT-SWAP",
            "side": "sell",
            "posSide": "long",
            "fillSz": "217",
            "fillPx": "741.3",
            "fee": "-0.8043105",
            "fillPnl": "-15.84016858237548",
            "state": "filled",
            "ts": "1788766402366",
        },
    )
    await ingest_fill(
        session,
        {
            "tradeId": "1030427432",
            "ordId": "ex-4BCB01",
            "clOrdId": order.client_order_id,
            "instId": "BNB-USDT-SWAP",
            "side": "sell",
            "posSide": "long",
            "fillSz": "43",
            "fillPx": "741.3",
            "fee": "-0.1593795",
            "fillPnl": "-3.1388352490421445",
            "state": "filled",
            "ts": "1788766402366",
        },
    )
    await session.commit()
    fresh = await session.get(StrategyCycle, cycle.id)
    led = await session.get(StrategyLedger, ledger.id)
    assert fresh is not None and led is not None
    assert abs(D(str(fresh.realized_pnl)) - D("-18.9790038314176245")) < D("0.0001")
    assert abs(D(str(led.realized_pnl)) - D("-18.9790038314176245")) < D("0.0001")
    # 开仓费 0.97 + 快照平仓费 0.96369；后来的 fill 因仓位已空不再加费
    assert abs(D(str(fresh.total_fee)) - D("1.93369")) < D("0.0001")
