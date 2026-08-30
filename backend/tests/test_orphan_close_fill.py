from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.decimal_utils import D, ZERO
from app.execution.fill_sync import MANUAL_FLATTEN, ingest_fill
from app.models.tables import Base, Order, StrategyCycle, StrategyLedger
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


async def _ledger(session, name: str = "wave") -> StrategyLedger:
    row = StrategyLedger(
        name=name,
        initial_equity=D("1000"),
        current_equity=D("1000"),
        available_equity=D("1000"),
        peak_equity=D("1000"),
        started_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )
    session.add(row)
    await session.flush()
    return row


@pytest.mark.asyncio
async def test_orphan_close_fill_books_ledger_when_no_local_position(session):
    ledger = await _ledger(session)
    session.add(
        StrategyCycle(
            short_id="BAND01",
            ledger_id=ledger.id,
            inst_id="BAND-USDT-SWAP",
            direction="short",
            status=CycleStatus.WATCHING.value,
            position_contracts=D("0"),
            anchor_price=D("0.5"),
            wave_gap_pct=D("2"),
            max_levels=1,
            calculation_mode="geometric",
            sizing_mode="equity_margin_pct",
            take_profit_mode="net_profit",
            config_snapshot_json={},
            started_at=datetime(2026, 8, 30, 1, tzinfo=timezone.utc),
        )
    )
    await session.flush()

    payload = {
        "tradeId": "band-close-1",
        "instId": "BAND-USDT-SWAP",
        "side": "buy",
        "posSide": "short",
        "fillSz": "3170",
        "fillPx": "0.48",
        "fee": "-0.12",
        "fillPnl": "-8.5",
        "ts": str(int(datetime(2026, 8, 30, 1, 40, tzinfo=timezone.utc).timestamp() * 1000)),
    }
    fill = await ingest_fill(session, payload)
    assert fill is not None
    assert fill.order_id is not None
    await session.flush()
    await session.refresh(ledger)
    assert D(str(ledger.realized_pnl)) == D("-8.5")
    assert abs(D(str(ledger.total_fee)) - D("0.12")) < D("0.0001")
    assert abs(D(str(ledger.current_equity)) - (D("1000") + D("-8.5") - D("0.12"))) < D("0.0001")

    cycle = await session.scalar(
        select(StrategyCycle).where(StrategyCycle.close_reason == MANUAL_FLATTEN)
    )
    assert cycle is not None
    assert cycle.status == CycleStatus.CLOSED.value
    assert D(str(cycle.realized_pnl)) == D("-8.5")
    # 原先 WATCHING 空仓周期不应被误关成强平
    watching = await session.scalar(select(StrategyCycle).where(StrategyCycle.short_id == "BAND01"))
    assert watching is not None
    assert watching.status == CycleStatus.WATCHING.value
    assert watching.close_reason is None
    order = await session.get(Order, fill.order_id)
    assert order is not None
    assert order.action == "CLOSE"

    await ingest_fill(session, payload)
    await session.flush()
    await session.refresh(ledger)
    assert D(str(ledger.realized_pnl)) == D("-8.5")


@pytest.mark.asyncio
async def test_orphan_open_fill_with_zero_pnl_does_not_fabricate_cycle(session):
    await _ledger(session)
    fill = await ingest_fill(
        session,
        {
            "tradeId": "band-open-1",
            "instId": "BAND-USDT-SWAP",
            "side": "sell",
            "posSide": "short",
            "fillSz": "100",
            "fillPx": "0.5",
            "fee": "-0.01",
            "fillPnl": "0",
            "ts": str(int(datetime(2026, 8, 30, 1, tzinfo=timezone.utc).timestamp() * 1000)),
        },
    )
    assert fill is not None
    assert fill.order_id is None
    assert (
        await session.scalar(select(StrategyCycle).where(StrategyCycle.close_reason == MANUAL_FLATTEN))
    ) is None


@pytest.mark.asyncio
async def test_orphan_close_before_ledger_start_is_ignored(session):
    ledger = await _ledger(session)
    ledger.started_at = datetime(2026, 8, 30, 6, tzinfo=timezone.utc)
    await session.flush()
    fill = await ingest_fill(
        session,
        {
            "tradeId": "old-band-close",
            "instId": "BAND-USDT-SWAP",
            "side": "buy",
            "posSide": "short",
            "fillSz": "100",
            "fillPx": "0.5",
            "fee": "-0.1",
            "fillPnl": "-9.9",
            "ts": str(int(datetime(2026, 8, 29, 12, tzinfo=timezone.utc).timestamp() * 1000)),
        },
    )
    assert fill is not None
    assert fill.order_id is None
    await session.flush()
    await session.refresh(ledger)
    assert D(str(ledger.realized_pnl)) == ZERO
    assert D(str(ledger.current_equity)) == D("1000")
    assert (
        await session.scalar(select(StrategyCycle).where(StrategyCycle.close_reason == MANUAL_FLATTEN))
    ) is None
