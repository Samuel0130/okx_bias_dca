from datetime import datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.decimal_utils import D
from app.execution.bill_sync import apply_unallocated_funding_bills, ingest_bill, split_by_weights
from app.models.tables import Base, StrategyCycle, StrategyLedger
from app.strategy.state_machine import CycleStatus

BILL_TS = str(int(datetime(2026, 8, 15, 12, tzinfo=timezone.utc).timestamp() * 1000))


def test_split_by_weights_uses_last_lot_for_remainder():
    parts = split_by_weights(D("10"), {"short": D("1"), "wave": D("4")})
    assert parts["short"] + parts["wave"] == D("10")
    assert parts["wave"] == D("8")


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        yield db
    await engine.dispose()


async def _ledger(session, name: str) -> StrategyLedger:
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


async def _cycle(session, ledger: StrategyLedger, inst_id: str, qty: str) -> StrategyCycle:
    row = StrategyCycle(
        short_id=f"{ledger.name[:4]}-{qty}"[:12],
        ledger_id=ledger.id,
        inst_id=inst_id,
        status=CycleStatus.OPEN.value,
        position_contracts=D(qty),
        anchor_price=D("1"),
        wave_gap_pct=D("3.33"),
        max_levels=10,
        calculation_mode="geometric",
        sizing_mode="equity_margin_pct",
        take_profit_mode="net_profit",
        config_snapshot_json={},
        started_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )
    session.add(row)
    await session.flush()
    return row


@pytest.mark.asyncio
async def test_funding_bill_is_split_by_open_contracts(session):
    short = await _ledger(session, "short")
    wave = await _ledger(session, "wave")
    await _cycle(session, short, "HOME-USDT-SWAP", "178")
    await _cycle(session, wave, "HOME-USDT-SWAP", "1322")
    created = await ingest_bill(
        session,
        {
            "billId": "f1",
            "type": "8",
            "subType": "173",
            "instId": "HOME-USDT-SWAP",
            "pnl": "-10.5629260081607239",
            "fee": "0",
            "sz": "1500",
            "ts": BILL_TS,
        },
    )
    assert created is True
    await session.refresh(short)
    await session.refresh(wave)
    total = D(str(short.total_funding)) + D(str(wave.total_funding))
    assert abs(total - D("-10.5629260081607239")) < D("0.0000001")
    assert D(str(wave.total_funding)) < D(str(short.total_funding))
    assert D(str(short.current_equity)) < D("1000")
    assert D(str(wave.current_equity)) < D("1000")


@pytest.mark.asyncio
async def test_liquidation_fee_does_not_double_count_pnl(session):
    wave = await _ledger(session, "wave")
    await _cycle(session, wave, "BOME-USDT-SWAP", "1239")
    await ingest_bill(
        session,
        {
            "billId": "liq1",
            "type": "5",
            "subType": "104",
            "instId": "BOME-USDT-SWAP",
            "pnl": "-127.5780000014269",
            "fee": "-0.6829215",
            "sz": "1483",
            "ts": BILL_TS,
        },
    )
    await session.refresh(wave)
    assert D(str(wave.realized_pnl)) == D("0")
    assert abs(D(str(wave.total_liquidation_fee)) - D("0.6829215")) < D("0.0000001")
    assert abs(D(str(wave.current_equity)) - (D("1000") - D("0.6829215"))) < D("0.0000001")


@pytest.mark.asyncio
async def test_duplicate_bill_is_ignored(session):
    wave = await _ledger(session, "wave")
    await _cycle(session, wave, "HOME-USDT-SWAP", "1500")
    payload = {
        "billId": "dup1",
        "type": "8",
        "instId": "HOME-USDT-SWAP",
        "pnl": "-1",
        "fee": "0",
        "sz": "1500",
        "ts": BILL_TS,
    }
    assert await ingest_bill(session, payload) is True
    assert await ingest_bill(session, payload) is False
    await session.refresh(wave)
    assert D(str(wave.total_funding)) == D("-1")


@pytest.mark.asyncio
async def test_gate_fund_bill_is_applied(session):
    wave = await _ledger(session, "bias_cross")
    await _cycle(session, wave, "DOGE-USDT-SWAP", "250")
    created = await ingest_bill(
        session,
        {
            "billId": "15",
            "type": "fund",
            "subType": "fund",
            "instId": "DOGE-USDT-SWAP",
            "pnl": "-0.00417990875",
            "fee": "0",
            "sz": "0",
            "ts": BILL_TS,
        },
    )
    assert created is True
    await session.refresh(wave)
    assert abs(D(str(wave.total_funding)) - D("-0.00417990875")) < D("0.0000001")
    assert D(str(wave.current_equity)) < D("1000")


@pytest.mark.asyncio
async def test_unallocated_gate_fund_bills_are_backfilled(session):
    from app.models.tables import AccountBill

    wave = await _ledger(session, "bias_cross")
    await _cycle(session, wave, "SOL-USDT-SWAP", "2")
    session.add(
        AccountBill(
            bill_id="16",
            inst_id="SOL-USDT-SWAP",
            bill_type="fund",
            sub_type="fund",
            pnl=D("-0.002138747"),
            fee=D("0"),
            size=D("0"),
            bill_time=datetime(2026, 12, 4, tzinfo=timezone.utc),
            allocated_json={},
            raw_response_json={},
        )
    )
    await session.flush()
    applied = await apply_unallocated_funding_bills(session)
    assert applied == 1
    await session.refresh(wave)
    assert abs(D(str(wave.total_funding)) - D("-0.002138747")) < D("0.0000001")
    again = await apply_unallocated_funding_bills(session)
    assert again == 0
