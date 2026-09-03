from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config.loader import load_strategy_config
from app.core.decimal_utils import D, ZERO
from app.execution.fill_sync import MANUAL_FLATTEN
from app.models.tables import (
    Base,
    ControlState,
    InstrumentMetadata,
    Order,
    StrategyCycle,
    StrategyLedger,
    WaveLevel,
)
from app.services.flatten import FlattenError, flatten_all, flatten_instrument
from app.strategy.state_machine import CycleStatus


ROOT = __import__("pathlib").Path(__file__).resolve().parents[2]


class FakeFlattenClient:
    def __init__(self, *, stuck: bool = False):
        self.pending = [
            {
                "instId": "BTC-USDT-SWAP",
                "ordId": "entry-1",
                "clOrdId": "entry-local",
                "state": "live",
            }
        ]
        self.positions = [
            {
                "instId": "BTC-USDT-SWAP",
                "pos": "10",
                "posSide": "long",
                "mgnMode": "isolated",
                "markPx": "101",
            }
        ]
        self.stuck = stuck
        self.close_calls = 0
        self.canceled: list[str] = []
        self._closed_fills: dict[str, dict] = {
            "BTC-USDT-SWAP": {
                "tradeId": "manual-fill-btc",
                "ordId": "manual-close-BTC-USDT-SWAP",
                "instId": "BTC-USDT-SWAP",
                "side": "sell",
                "posSide": "long",
                "fillSz": "10",
                "fillPx": "101",
                "fee": "-0.10",
                "fillPnl": "10",
            },
            "ETH-USDT-SWAP": {
                "tradeId": "manual-fill-eth",
                "ordId": "manual-close-ETH-USDT-SWAP",
                "instId": "ETH-USDT-SWAP",
                "side": "sell",
                "posSide": "long",
                "fillSz": "3",
                "fillPx": "2010",
                "fee": "-0.02",
                "fillPnl": "30",
            },
        }
        self._emitted_close_fills: set[str] = set()

    async def get_pending_orders(self, inst_type="SWAP"):
        return list(self.pending)

    async def get_positions(self, inst_type="SWAP"):
        return list(self.positions)

    async def cancel_order(self, inst_id, *, ord_id=None, cl_ord_id=None):
        self.canceled.append(ord_id or cl_ord_id or "")
        self.pending = [row for row in self.pending if str(row.get("instId") or "") != inst_id]
        return [{"sCode": "0"}]

    async def close_position(self, inst_id, mgn_mode, pos_side=None):
        self.close_calls += 1
        if not self.stuck:
            self.positions = [row for row in self.positions if str(row.get("instId") or "") != inst_id]
            self._emitted_close_fills.add(inst_id)
        return [{"sCode": "0", "ordId": f"manual-close-{inst_id}"}]

    async def get_fills(self, inst_type="SWAP"):
        if self.stuck:
            return []
        ts = str(int(datetime.now(timezone.utc).timestamp() * 1000))
        fills = []
        for inst_id in sorted(self._emitted_close_fills):
            payload = dict(self._closed_fills[inst_id])
            payload["ts"] = ts
            fills.append(payload)
        return fills

    async def get_mark_prices(self, inst_type="SWAP"):
        return [
            {"instId": "BTC-USDT-SWAP", "markPx": "101"},
            {"instId": "ETH-USDT-SWAP", "markPx": "2010"},
        ]

    async def get_tickers(self, inst_type="SWAP"):
        return [
            {"instId": "BTC-USDT-SWAP", "last": "101"},
            {"instId": "ETH-USDT-SWAP", "last": "2010"},
        ]

    async def get_bills(self, **kwargs):
        return []


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        yield db
    await engine.dispose()


async def _fixture(session):
    ledger = StrategyLedger(
        name="mid50",
        initial_equity=D("1000"),
        current_equity=D("1000"),
        available_equity=D("1000"),
        peak_equity=D("1000"),
        started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    session.add(ledger)
    await session.flush()
    cycle = StrategyCycle(
        short_id="FLAT01",
        ledger_id=ledger.id,
        inst_id="BTC-USDT-SWAP",
        direction="long",
        status=CycleStatus.OPEN.value,
        position_contracts=D("10"),
        average_price=D("100"),
        anchor_price=D("100"),
        wave_gap_pct=D("0"),
        max_levels=1,
        calculation_mode="geometric",
        sizing_mode="equity_margin_pct",
        take_profit_mode="net_profit",
        config_snapshot_json={},
    )
    session.add(cycle)
    await session.flush()
    session.add(
        WaveLevel(
            cycle_id=cycle.id,
            inst_id=cycle.inst_id,
            level_number=1,
            target_price=D("100"),
            fill_avg_price=D("100"),
            filled_contracts=D("10"),
            status="FILLED",
        )
    )
    session.add(
        Order(
            cycle_id=cycle.id,
            inst_id=cycle.inst_id,
            client_order_id="entry-local",
            exchange_order_id="entry-1",
            side="buy",
            position_side="long",
            action="OPEN",
            ord_type="limit",
            target_sz=D("10"),
            status="SUBMITTED",
        )
    )
    session.add(
        InstrumentMetadata(
            inst_id=cycle.inst_id,
            inst_type="SWAP",
            settle_ccy="USDT",
            ct_val="1",
            ct_mult="1",
            lot_sz="1",
            min_sz="1",
            tick_sz="0.1",
            state="live",
        )
    )
    session.add(ControlState(id="global", strategy_ready=True, ws_connected=True))
    await session.commit()
    return cycle.id, ledger.id


def _config():
    return load_strategy_config(ROOT / "config" / "strategy.demo.yaml", "mid50").model_copy(
        update={"execution_phase": "demo_order"}
    )


@pytest.mark.asyncio
async def test_flatten_requires_exchange_zero_before_closing_local_state(session):
    cycle_id, ledger_id = await _fixture(session)
    client = FakeFlattenClient()

    result = await flatten_all(session, client, _config(), timeout_seconds=2, poll_seconds=0.01)

    assert result["status"] == "ok"
    assert client.canceled == ["entry-1"]
    assert client.close_calls == 1
    cycle = await session.get(StrategyCycle, cycle_id)
    ledger = await session.get(StrategyLedger, ledger_id)
    order = await session.scalar(select(Order).where(Order.client_order_id == "entry-local"))
    control = await session.get(ControlState, "global")
    assert cycle is not None and cycle.status == CycleStatus.CLOSED.value
    assert cycle.close_reason == MANUAL_FLATTEN
    assert ledger is not None and D(str(ledger.realized_pnl)) == D("10")
    assert abs(D(str(ledger.total_fee)) - D("0.10")) < D("0.000001")
    assert order is not None and order.status == "CANCELED"
    assert control is not None
    assert control.flattening is False
    assert control.pause_all is True and control.stop_new_entries is True
    assert control.strategy_ready is True


@pytest.mark.asyncio
async def test_flatten_failure_keeps_gate_and_does_not_fake_local_zero(session):
    cycle_id, ledger_id = await _fixture(session)
    client = FakeFlattenClient(stuck=True)

    with pytest.raises(FlattenError):
        await flatten_all(session, client, _config(), timeout_seconds=0.03, poll_seconds=0.005)

    cycle = await session.get(StrategyCycle, cycle_id)
    ledger = await session.get(StrategyLedger, ledger_id)
    control = await session.get(ControlState, "global")
    assert cycle is not None and cycle.status == CycleStatus.OPEN.value
    assert D(str(cycle.position_contracts)) == D("10")
    assert ledger is not None and D(str(ledger.current_equity)) == D("1000")
    assert control is not None and control.flattening is True
    assert control.pause_all is True and control.stop_new_entries is True
    assert control.strategy_ready is False


@pytest.mark.asyncio
async def test_flatten_instrument_closes_only_target_coin(session):
    cycle_id, ledger_id = await _fixture(session)
    eth = StrategyCycle(
        short_id="FLAT02",
        ledger_id=ledger_id,
        inst_id="ETH-USDT-SWAP",
        direction="long",
        status=CycleStatus.OPEN.value,
        position_contracts=D("3"),
        average_price=D("2000"),
        anchor_price=D("2000"),
        wave_gap_pct=D("0"),
        max_levels=1,
        calculation_mode="geometric",
        sizing_mode="equity_margin_pct",
        take_profit_mode="net_profit",
        config_snapshot_json={},
    )
    session.add(eth)
    session.add(
        InstrumentMetadata(
            inst_id="ETH-USDT-SWAP",
            inst_type="SWAP",
            settle_ccy="USDT",
            ct_val="1",
            ct_mult="1",
            lot_sz="1",
            min_sz="1",
            tick_sz="0.1",
            state="live",
        )
    )
    control = await session.get(ControlState, "global")
    assert control is not None
    control.pause_all = False
    control.stop_new_entries = False
    await session.commit()

    client = FakeFlattenClient()
    client.positions.append(
        {
            "instId": "ETH-USDT-SWAP",
            "pos": "3",
            "posSide": "long",
            "mgnMode": "isolated",
            "markPx": "2010",
        }
    )

    result = await flatten_instrument(
        session, client, _config(), "BTC-USDT-SWAP", timeout_seconds=2, poll_seconds=0.01
    )

    assert result["status"] == "ok"
    assert result["instId"] == "BTC-USDT-SWAP"
    assert client.close_calls == 1
    btc = await session.get(StrategyCycle, cycle_id)
    eth_row = await session.get(StrategyCycle, eth.id)
    control = await session.get(ControlState, "global")
    assert btc is not None and btc.status == CycleStatus.CLOSED.value
    assert btc.close_reason == MANUAL_FLATTEN
    assert eth_row is not None and eth_row.status == CycleStatus.OPEN.value
    assert D(str(eth_row.position_contracts)) == D("3")
    assert any(row.get("instId") == "ETH-USDT-SWAP" for row in client.positions)
    assert control is not None
    assert control.flattening is False
    assert control.pause_all is False and control.stop_new_entries is False
    assert control.strategy_ready is True
