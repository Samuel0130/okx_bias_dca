from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.decimal_utils import D, ZERO
from app.execution.fill_sync import (
    MANUAL_FLATTEN,
    close_reason_from_fill_payload,
    has_recent_local_entry,
    ingest_fill,
    should_skip_unknown_flatten,
)
from app.models.tables import Base, InstrumentMetadata, Order, StrategyCycle, StrategyLedger, WaveLevel
from app.strategy.liquidation import FORCED_CLOSE, banned_set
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


def test_close_reason_from_payload_only_bans_liquidation():
    assert close_reason_from_fill_payload({"subType": "5"}) == MANUAL_FLATTEN
    assert close_reason_from_fill_payload({"subType": "6"}) == MANUAL_FLATTEN
    assert close_reason_from_fill_payload({}) == MANUAL_FLATTEN
    assert close_reason_from_fill_payload({"subType": "110"}) == FORCED_CLOSE
    assert close_reason_from_fill_payload({"subType": "125"}) == FORCED_CLOSE


async def _open_long(session, *, name: str, inst_id: str, qty: str, started: datetime):
    ledger = await _ledger(session, name)
    cycle = StrategyCycle(
        short_id=name[:6].upper(),
        ledger_id=ledger.id,
        inst_id=inst_id,
        direction="long",
        status=CycleStatus.OPEN.value,
        position_contracts=D(qty),
        average_price=D("3.11"),
        anchor_price=D("3.11"),
        wave_gap_pct=D("1.5"),
        max_levels=1,
        calculation_mode="geometric",
        sizing_mode="equity_margin_pct",
        take_profit_mode="net_profit",
        config_snapshot_json={"margin_mode": "isolated" if name != "bias_cross" else "cross"},
        started_at=started,
    )
    session.add(cycle)
    await session.flush()
    level = WaveLevel(
        cycle_id=cycle.id,
        inst_id=inst_id,
        level_number=1,
        target_price=D("3.11"),
        fill_avg_price=D("3.11"),
        filled_contracts=D(qty),
        status="FILLED",
    )
    session.add(level)
    session.add(
        Order(
            cycle_id=cycle.id,
            level_id=level.id,
            inst_id=inst_id,
            client_order_id=f"WDCA{name[:6].upper()}L01OPEN01",
            side="buy",
            position_side="long",
            action="OPEN",
            ord_type="market",
            status="FILLED",
            target_sz=D(qty),
            filled_sz=D(qty),
            avg_px=D("3.11"),
            created_at=started,
        )
    )
    session.add(
        InstrumentMetadata(
            inst_id=inst_id,
            inst_type="SWAP",
            settle_ccy="USDT",
            ct_val="1",
            ct_mult="1",
            lot_sz="0.1",
            min_sz="0.1",
            tick_sz="0.001",
            state="live",
        )
    )
    await session.flush()
    return ledger, cycle


@pytest.mark.asyncio
async def test_unmatched_close_position_does_not_ban(session):
    started = datetime(2026, 12, 2, 17, 37, 18, tzinfo=timezone.utc)
    ledger, cycle = await _open_long(
        session, name="bias", inst_id="NEAR-USDT-SWAP", qty="2.2", started=started
    )
    fill = await ingest_fill(
        session,
        {
            "tradeId": "near-close-1",
            "instId": "NEAR-USDT-SWAP",
            "side": "sell",
            "posSide": "long",
            "subType": "5",
            "fillSz": "2.2",
            "fillPx": "3.11",
            "fee": "-0.01",
            "fillPnl": "-0.02",
            "ts": str(int(datetime(2026, 12, 2, 17, 37, 30, tzinfo=timezone.utc).timestamp() * 1000)),
        },
        unmatched_close_reason=MANUAL_FLATTEN,
    )
    assert fill is not None
    await session.flush()
    await session.refresh(cycle)
    await session.refresh(ledger)
    assert cycle.status == CycleStatus.CLOSED.value
    assert cycle.close_reason == MANUAL_FLATTEN
    assert banned_set(ledger) == set()


@pytest.mark.asyncio
async def test_unmatched_liquidation_fill_bans(session):
    started = datetime(2026, 12, 2, 17, 37, 18, tzinfo=timezone.utc)
    ledger, cycle = await _open_long(
        session, name="bias", inst_id="PEPE-USDT-SWAP", qty="2", started=started
    )
    await ingest_fill(
        session,
        {
            "tradeId": "pepe-liq-1",
            "instId": "PEPE-USDT-SWAP",
            "side": "sell",
            "posSide": "long",
            "subType": "110",
            "fillSz": "2",
            "fillPx": "0.000003",
            "fee": "-0.01",
            "fillPnl": "-0.2",
            "ts": str(int(datetime(2026, 12, 2, 17, 38, tzinfo=timezone.utc).timestamp() * 1000)),
        },
    )
    await session.flush()
    await session.refresh(cycle)
    await session.refresh(ledger)
    assert cycle.close_reason == FORCED_CLOSE
    assert "PEPE-USDT-SWAP" in banned_set(ledger)


@pytest.mark.asyncio
async def test_stale_unmatched_close_skips_newer_cycle(session):
    started = datetime(2026, 12, 2, 17, 37, 18, tzinfo=timezone.utc)
    ledger, cycle = await _open_long(
        session, name="bias", inst_id="NEAR-USDT-SWAP", qty="2.2", started=started
    )
    await ingest_fill(
        session,
        {
            "tradeId": "old-near-close",
            "instId": "NEAR-USDT-SWAP",
            "side": "sell",
            "posSide": "long",
            "subType": "5",
            "fillSz": "2.2",
            "fillPx": "3.11",
            "fee": "-0.01",
            "fillPnl": "-0.02",
            "ts": str(int(datetime(2026, 12, 2, 17, 36, 0, tzinfo=timezone.utc).timestamp() * 1000)),
        },
    )
    await session.flush()
    await session.refresh(cycle)
    await session.refresh(ledger)
    assert cycle.status == CycleStatus.OPEN.value
    assert D(str(cycle.position_contracts)) > ZERO
    assert cycle.close_reason is None
    assert banned_set(ledger) == set()


@pytest.mark.asyncio
async def test_recent_open_order_blocks_unknown_flatten(session):
    started = datetime.now(timezone.utc)
    await _open_long(session, name="bias", inst_id="NEAR-USDT-SWAP", qty="2.2", started=started)
    assert await has_recent_local_entry(session, "NEAR-USDT-SWAP", "long", "isolated")
    assert not await has_recent_local_entry(session, "NEAR-USDT-SWAP", "long", "cross")
    assert not await has_recent_local_entry(session, "NEAR-USDT-SWAP", "short", "isolated")
    assert await has_recent_local_entry(
        session, "NEAR-USDT-SWAP", "long", "cross", any_margin_mode=True
    )


@pytest.mark.asyncio
async def test_stray_close_position_does_not_reduce_live_cycle(session):
    started = datetime(2026, 12, 2, 17, 53, 54, tzinfo=timezone.utc)
    ledger, cycle = await _open_long(
        session, name="bias", inst_id="NEAR-USDT-SWAP", qty="2.2", started=started
    )
    fill = await ingest_fill(
        session,
        {
            "tradeId": "stray-near-close",
            "instId": "NEAR-USDT-SWAP",
            "side": "sell",
            "posSide": "long",
            "subType": "5",
            "fillSz": "2.2",
            "fillPx": "3.11",
            "fee": "-0.01",
            "fillPnl": "-0.02",
            "ts": str(int(datetime(2026, 12, 2, 17, 55, 31, tzinfo=timezone.utc).timestamp() * 1000)),
        },
    )
    assert fill is not None
    await session.flush()
    await session.refresh(cycle)
    await session.refresh(ledger)
    assert cycle.status == CycleStatus.OPEN.value
    assert D(str(cycle.position_contracts)) > ZERO
    assert cycle.close_reason is None
    assert banned_set(ledger) == set()


@pytest.mark.asyncio
async def test_matched_only_skips_unmatched_close(session):
    started = datetime(2026, 12, 2, 17, 53, 54, tzinfo=timezone.utc)
    _, cycle = await _open_long(
        session, name="bias", inst_id="PEPE-USDT-SWAP", qty="2", started=started
    )
    fill = await ingest_fill(
        session,
        {
            "tradeId": "pepe-stray-close",
            "instId": "PEPE-USDT-SWAP",
            "side": "sell",
            "posSide": "long",
            "subType": "5",
            "fillSz": "2",
            "fillPx": "0.000003",
            "fee": "-0.01",
            "fillPnl": "-0.2",
            "ts": str(int(datetime(2026, 12, 2, 17, 55, 31, tzinfo=timezone.utc).timestamp() * 1000)),
        },
        matched_only=True,
    )
    assert fill is None
    await session.flush()
    await session.refresh(cycle)
    assert cycle.status == CycleStatus.OPEN.value
    assert D(str(cycle.position_contracts)) > ZERO


def test_should_skip_unknown_flatten_protects_universe_and_fresh_pos():
    assert (
        should_skip_unknown_flatten(
            inst_id="NEAR-USDT-SWAP",
            local_qty=D("0"),
            has_cycles=False,
            recent_entry=False,
            universe=["NEAR-USDT-SWAP", "PEPE-USDT-SWAP"],
            position_age_seconds=3600,
        )
        == "strategy_universe"
    )
    assert (
        should_skip_unknown_flatten(
            inst_id="ETH-USDT-SWAP",
            local_qty=D("0"),
            has_cycles=False,
            recent_entry=False,
            universe=["NEAR-USDT-SWAP"],
            position_age_seconds=30,
        )
        == "fresh_position"
    )
    assert (
        should_skip_unknown_flatten(
            inst_id="ETH-USDT-SWAP",
            local_qty=D("0"),
            has_cycles=False,
            recent_entry=False,
            universe=["NEAR-USDT-SWAP"],
            position_age_seconds=3600,
        )
        is None
    )
    assert (
        should_skip_unknown_flatten(
            inst_id="NEAR-USDT-SWAP",
            local_qty=D("2.2"),
            has_cycles=True,
            recent_entry=False,
            universe=[],
            position_age_seconds=None,
        )
        == "local_qty"
    )
