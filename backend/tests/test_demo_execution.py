import time
from datetime import datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.decimal_utils import D
from app.exchange.errors import OkxApiError
from app.exchange.leverage import leverage_body
from app.exchange.signing import compact_json, sign, ws_login_sign
from app.execution.guards import (
    QuoteGuard,
    can_submit_limit,
    can_submit_market,
    request_exp_time_ms,
)
from app.execution.order_state import after_place_timeout, decide_place, map_okx_state
from app.execution.fill_sync import resolve_trim_price
from app.reconciliation.match import unknown_exchange_positions


def test_compact_json_and_sign_stable():
    body = compact_json({"instId": "BTC-USDT-SWAP", "tdMode": "isolated"})
    assert " " not in body
    sig = sign("secret", "1", "POST", "/api/v5/trade/order", body)
    assert sig == sign("secret", "1", "POST", "/api/v5/trade/order", body)


def test_ws_login_uses_verify_path():
    assert ws_login_sign("secret", "1700000000") == sign(
        "secret", "1700000000", "GET", "/users/self/verify", ""
    )


def test_isolated_long_short_leverage_requires_pos_side():
    body = leverage_body("ETH-USDT-SWAP", "10", "isolated", "long_short", "long")
    assert body == {
        "instId": "ETH-USDT-SWAP",
        "lever": "10",
        "mgnMode": "isolated",
        "posSide": "long",
    }


def test_close_allows_favorable_move_past_take_profit():
    quote = QuoteGuard(
        last=D("0.0014266"),
        bid=None,
        ask=None,
        ts_ms=10_000,
        trigger_price=D("0.00094445"),
    )
    blocked, reason = can_submit_market(
        quote, max_quote_age_ms=20_000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert blocked is False
    assert "偏离" in reason
    ok, why = can_submit_market(
        quote,
        max_quote_age_ms=20_000,
        max_slippage_pct=D("0.50"),
        now_ms=10_000,
        check_trigger_deviation=False,
    )
    assert ok is True
    assert why == "ok"


def test_quote_guard_blocks_stale_and_wide_spread():
    quote = QuoteGuard(last=D("100"), bid=D("99"), ask=D("101"), ts_ms=0, trigger_price=D("100"))
    ok, reason = can_submit_market(
        quote, max_quote_age_ms=3000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert ok is False
    assert "有效期" in reason
    fresh = QuoteGuard(last=D("100"), bid=D("90"), ask=D("110"), ts_ms=10_000, trigger_price=D("100"))
    ok2, reason2 = can_submit_market(
        fresh, max_quote_age_ms=3000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert ok2 is False
    assert "价差" in reason2


def test_limit_gate_ignores_trigger_deviation_but_keeps_spread_and_age():
    """挂单价即触发价，成交不会更差，所以深度回踩不该被当成滑点拦掉。"""
    deep_pullback = QuoteGuard(
        last=D("97"), bid=D("96.99"), ask=D("97.01"), ts_ms=10_000, trigger_price=D("100")
    )
    ok, why = can_submit_limit(
        deep_pullback, max_quote_age_ms=20_000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert ok is True and why == "ok"
    blocked, reason = can_submit_market(
        deep_pullback, max_quote_age_ms=20_000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert blocked is False and "偏离" in reason

    stale = QuoteGuard(last=D("100"), bid=None, ask=None, ts_ms=0, trigger_price=D("100"))
    ok2, reason2 = can_submit_limit(
        stale, max_quote_age_ms=3000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert ok2 is False and "有效期" in reason2

    wide = QuoteGuard(last=D("100"), bid=D("90"), ask=D("110"), ts_ms=10_000, trigger_price=D("100"))
    ok3, reason3 = can_submit_limit(
        wide, max_quote_age_ms=3000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert ok3 is False and "价差" in reason3


def test_idempotent_and_timeout_decisions():
    assert decide_place("SUBMITTED", False) == "skip_local"
    assert decide_place("FILLED", True) == "skip_local"
    assert decide_place(None, True) == "sync_remote"
    assert decide_place(None, False) == "place"
    assert after_place_timeout(False) == "UNKNOWN"
    assert after_place_timeout(True) == "sync_remote"


def test_map_okx_state_does_not_treat_live_as_filled():
    assert map_okx_state("live") == "SUBMITTED"
    assert map_okx_state("filled") == "FILLED"


def test_trim_price_never_uses_zero_mark():
    assert resolve_trim_price(D("0"), [None, D("2.218"), D("1")]) == D("2.218")
    assert resolve_trim_price(D("2.039"), [D("2.218")]) == D("2.039")
    assert resolve_trim_price(D("0"), [None, D("0")]) == D("0")


def test_unknown_positions_are_halted_not_taken_over():
    known = {("AAA-USDT-SWAP", "long")}
    positions = [
        {"instId": "AAA-USDT-SWAP", "pos": "1", "posSide": "long"},
        {"instId": "BBB-USDT-SWAP", "pos": "2", "posSide": "long"},
        {"instId": "CCC-USDT-SWAP", "pos": "0", "posSide": "long"},
    ]
    unknown = unknown_exchange_positions(positions, known)
    assert [x["instId"] for x in unknown] == ["BBB-USDT-SWAP"]


@pytest.mark.asyncio
async def test_reconcile_flattens_unknown_position_and_cancels_unknown_order():
    from app.models.tables import Base, InstrumentGuard
    from app.reconciliation.service import ReconciliationService
    from tests.conftest import demo_config

    class FakeReconClient:
        def __init__(self) -> None:
            self.canceled: list[str] = []
            self.closed: list[tuple[str, str, str]] = []

        async def get_account_config(self):
            return {"posMode": "long_short_mode"}

        async def get_pending_orders(self, inst_type="SWAP"):
            return [{"instId": "CRO-USDT-SWAP", "ordId": "u1", "clOrdId": "ghost", "state": "live"}]

        async def get_positions(self, inst_type="SWAP"):
            return [
                {
                    "instId": "CRO-USDT-SWAP",
                    "pos": "10",
                    "posSide": "long",
                    "mgnMode": "isolated",
                    "avgPx": "0.06",
                    "markPx": "0.06",
                }
            ]

        async def get_fills(self, inst_type="SWAP"):
            return []

        async def get_bills(self, **kwargs):
            return []

        async def cancel_order(self, inst_id, *, ord_id=None, cl_ord_id=None):
            self.canceled.append(ord_id or cl_ord_id)
            return [{}]

        async def close_position(self, inst_id, mgn_mode, pos_side=None):
            self.closed.append((inst_id, mgn_mode, pos_side or ""))
            return [{}]

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        client = FakeReconClient()
        config = demo_config().model_copy(update={"execution_phase": "demo_order"})
        run = await ReconciliationService(client, config).run(session)
        assert "u1" in client.canceled
        assert client.closed == [("CRO-USDT-SWAP", "isolated", "long")]
        assert run.payload_json["flattenedPositions"] == ["CRO-USDT-SWAP"]
        assert run.payload_json["unknownPositions"] == []
        assert run.status == "OK"
        guard = await session.get(InstrumentGuard, "CRO-USDT-SWAP")
        assert guard is None or guard.halted is False
    await engine.dispose()


def test_insufficient_balance_is_not_retryable():
    err = OkxApiError(code="51008", msg="Insufficient margin")
    assert err.retryable is False


def test_okx_upgrade_51290_is_retryable_transient():
    from app.exchange.errors import is_transient_okx_failure

    err = OkxApiError(
        code="51290",
        msg="Trading bot engine currently upgrading. Try again later.",
    )
    assert err.retryable is True
    assert is_transient_okx_failure(err.code, err.msg) is True
    assert is_transient_okx_failure("50001", "Service temporarily unavailable") is True


def test_exp_time_is_in_the_future():
    value = int(request_exp_time_ms(5000, now_ms=1_000_000))
    assert value == 1_005_000


class _FakeCancelClient:
    def __init__(self, remote_state: str = "canceled", filled_sz: str = "0") -> None:
        self.canceled: list[tuple[str | None, str | None]] = []
        self.remote_state = remote_state
        self.filled_sz = filled_sz

    async def cancel_order(self, inst_id, *, ord_id=None, cl_ord_id=None):
        self.canceled.append((ord_id, cl_ord_id))
        return [{}]

    async def get_order(self, inst_id, *, ord_id=None, cl_ord_id=None):
        return {
            "ordId": ord_id or "1",
            "state": self.remote_state,
            "accFillSz": self.filled_sz,
            "avgPx": "0.058",
        }


@pytest.mark.asyncio
async def test_drop_watch_cancels_live_entry_order():
    from sqlalchemy import select

    from app.execution.demo_executor import DemoExecutor
    from app.models.tables import Base, Order, StrategyCycle, StrategyLedger
    from app.strategy.state_machine import CycleStatus
    from tests.conftest import demo_config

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
            short_id="TEST01",
            ledger_id=ledger.id,
            inst_id="CRO-USDT-SWAP",
            status=CycleStatus.ENTRY_PENDING.value,
            position_contracts=D("0"),
            anchor_price=D("0.06"),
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
        session.add(
            Order(
                cycle_id=cycle.id,
                inst_id=cycle.inst_id,
                client_order_id="cl-open-1",
                exchange_order_id="ex-1",
                side="buy",
                action="OPEN",
                status="SUBMITTED",
                target_sz=D("331"),
            )
        )
        await session.flush()
        client = _FakeCancelClient("canceled")
        executor = DemoExecutor(client, demo_config())
        safe = await executor.cancel_entry_orders(session, cycle)
        assert safe is True
        assert client.canceled == [("ex-1", "cl-open-1")]
        row = (await session.scalars(select(Order))).one()
        assert row.status == "CANCELED"
    await engine.dispose()


@pytest.mark.asyncio
async def test_cancel_entry_orders_refuses_to_drop_if_already_filled():
    from sqlalchemy import select

    from app.execution.demo_executor import DemoExecutor
    from app.models.tables import Base, Order, StrategyCycle, StrategyLedger
    from app.strategy.state_machine import CycleStatus
    from tests.conftest import demo_config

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
            short_id="TEST02",
            ledger_id=ledger.id,
            inst_id="CRO-USDT-SWAP",
            status=CycleStatus.ENTRY_PENDING.value,
            position_contracts=D("0"),
            anchor_price=D("0.06"),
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
        session.add(
            Order(
                cycle_id=cycle.id,
                inst_id=cycle.inst_id,
                client_order_id="cl-open-2",
                exchange_order_id="ex-2",
                side="buy",
                action="OPEN",
                status="SUBMITTED",
                target_sz=D("331"),
            )
        )
        await session.flush()
        client = _FakeCancelClient("filled", filled_sz="331")
        executor = DemoExecutor(client, demo_config())
        safe = await executor.cancel_entry_orders(session, cycle)
        assert safe is False
        row = (await session.scalars(select(Order))).one()
        assert row.status == "FILLED"
    await engine.dispose()


@pytest.mark.asyncio
async def test_cancel_entry_orders_refuses_when_status_unknown():
    """撤单失败且查不到状态时，不能乐观标 CANCELED。"""
    from sqlalchemy import select

    from app.execution.demo_executor import DemoExecutor
    from app.exchange.errors import OkxApiError
    from app.models.tables import Base, Order, StrategyCycle, StrategyLedger
    from app.strategy.state_machine import CycleStatus
    from tests.conftest import demo_config

    class BoomClient:
        async def cancel_order(self, *args, **kwargs):
            raise OkxApiError(code="50011", msg="rate limit")

        async def get_order(self, *args, **kwargs):
            raise OkxApiError(code="50011", msg="rate limit")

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
            short_id="TEST03",
            ledger_id=ledger.id,
            inst_id="CRO-USDT-SWAP",
            status=CycleStatus.ENTRY_PENDING.value,
            position_contracts=D("0"),
            anchor_price=D("0.06"),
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
        session.add(
            Order(
                cycle_id=cycle.id,
                inst_id=cycle.inst_id,
                client_order_id="cl-open-3",
                exchange_order_id="ex-3",
                side="buy",
                action="OPEN",
                status="SUBMITTED",
                target_sz=D("331"),
            )
        )
        await session.flush()
        executor = DemoExecutor(BoomClient(), demo_config())
        safe = await executor.cancel_entry_orders(session, cycle)
        assert safe is False
        row = (await session.scalars(select(Order))).one()
        assert row.status == "CANCEL_PENDING"
    await engine.dispose()


@pytest.mark.asyncio
async def test_cancel_entry_orders_refuses_when_still_live():
    """撤单 API 成功但查单仍 live：不能当成已撤干净。"""
    from sqlalchemy import select

    from app.execution.demo_executor import DemoExecutor
    from app.models.tables import Base, Order, StrategyCycle, StrategyLedger
    from app.strategy.state_machine import CycleStatus
    from tests.conftest import demo_config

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
            short_id="TEST04",
            ledger_id=ledger.id,
            inst_id="CRO-USDT-SWAP",
            status=CycleStatus.ENTRY_PENDING.value,
            position_contracts=D("0"),
            anchor_price=D("0.06"),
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
        session.add(
            Order(
                cycle_id=cycle.id,
                inst_id=cycle.inst_id,
                client_order_id="cl-open-4",
                exchange_order_id="ex-4",
                side="buy",
                action="OPEN",
                status="SUBMITTED",
                target_sz=D("331"),
            )
        )
        await session.flush()
        client = _FakeCancelClient("live")
        executor = DemoExecutor(client, demo_config())
        safe = await executor.cancel_entry_orders(session, cycle)
        assert safe is False
        assert await executor.has_working_entry_orders(session, cycle) is True
        row = (await session.scalars(select(Order))).one()
        assert row.status == "SUBMITTED"
    await engine.dispose()


@pytest.mark.asyncio
async def test_reconcile_cancels_pending_order_of_closed_cycle():
    from app.reconciliation.service import ReconciliationService
    from app.models.tables import Base, InstrumentGuard, Order, StrategyCycle, StrategyLedger
    from app.strategy.state_machine import CycleStatus
    from tests.conftest import demo_config

    class FakeReconClient:
        def __init__(self) -> None:
            self.canceled: list[str] = []

        async def get_account_config(self):
            return {"posMode": "long_short_mode"}

        async def get_pending_orders(self, inst_type="SWAP"):
            return [
                {
                    "instId": "CRO-USDT-SWAP",
                    "ordId": "stale-1",
                    "clOrdId": "cl-stale",
                    "state": "live",
                }
            ]

        async def get_positions(self, inst_type="SWAP"):
            return []

        async def get_fills(self, inst_type="SWAP"):
            return []

        async def get_bills(self, **kwargs):
            return []

        async def cancel_order(self, inst_id, *, ord_id=None, cl_ord_id=None):
            self.canceled.append(ord_id or cl_ord_id or "")
            return [{}]

        async def close_position(self, inst_id, mgn_mode, pos_side=None):
            return [{}]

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
            short_id="STALE1",
            ledger_id=ledger.id,
            inst_id="CRO-USDT-SWAP",
            status=CycleStatus.CLOSED.value,
            position_contracts=D("0"),
            anchor_price=D("0.06"),
            wave_gap_pct=D("2"),
            max_levels=1,
            calculation_mode="geometric",
            sizing_mode="equity_margin_pct",
            take_profit_mode="net_profit",
            config_snapshot_json={},
            started_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
            closed_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
            close_reason="pullback_timeout",
        )
        session.add(cycle)
        await session.flush()
        session.add(
            Order(
                cycle_id=cycle.id,
                inst_id=cycle.inst_id,
                client_order_id="cl-stale",
                exchange_order_id="stale-1",
                side="buy",
                action="OPEN",
                status="SUBMITTED",
                target_sz=D("10"),
            )
        )
        await session.flush()
        client = FakeReconClient()
        config = demo_config().model_copy(update={"execution_phase": "demo_order"})
        run = await ReconciliationService(client, config).run(session)
        assert "stale-1" in client.canceled
        assert run.status == "OK"
        assert any("已关闭周期挂单" in n for n in (run.notes or "").split("; ") if n)
    await engine.dispose()


class _FakeCloseClient:
    def __init__(self, *, reject_scode: str | None = None) -> None:
        self.reject_scode = reject_scode
        self.placed: list[dict] = []
        self.closed: list[tuple[str, str, str | None]] = []

    async def place_order(self, body):
        self.placed.append(body)
        if self.reject_scode:
            return [{"sCode": self.reject_scode, "sMsg": "Order quantity must be a multiple of the lot size."}]
        return [{"sCode": "0", "ordId": "close-1"}]

    async def close_position(self, inst_id, mgn_mode, pos_side=None):
        self.closed.append((inst_id, mgn_mode, pos_side))
        return [{}]

    async def cancel_order(self, inst_id, *, ord_id=None, cl_ord_id=None):
        return [{}]

    async def get_order(self, inst_id, *, ord_id=None, cl_ord_id=None):
        return None


async def _close_cycle_fixture(session, *, position: str, inst_id: str = "H-USDT-SWAP"):
    from app.models.tables import ControlState, InstrumentMetadata, StrategyCycle, StrategyLedger
    from app.strategy.state_machine import CycleStatus

    session.add(
        ControlState(
            id="global",
            strategy_ready=True,
            ws_connected=True,
            pause_all=False,
        )
    )
    session.add(
        InstrumentMetadata(
            inst_id=inst_id,
            inst_type="SWAP",
            base_ccy="H",
            quote_ccy="USDT",
            settle_ccy="USDT",
            lot_sz="0.1",
            min_sz="0.1",
            tick_sz="0.00001",
            state="live",
        )
    )
    ledger = StrategyLedger(
        name="pullback",
        initial_equity=D("1000"),
        current_equity=D("1000"),
        available_equity=D("1000"),
        peak_equity=D("1000"),
        started_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )
    session.add(ledger)
    await session.flush()
    cycle = StrategyCycle(
        short_id="E27479",
        ledger_id=ledger.id,
        inst_id=inst_id,
        status=CycleStatus.OPEN.value,
        position_contracts=D(position),
        anchor_price=D("0.05"),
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
    return cycle


@pytest.mark.asyncio
async def test_close_cycle_quantizes_sz_to_lot():
    from app.execution.demo_executor import DemoExecutor
    from app.models.tables import Base
    from tests.conftest import demo_config

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        cycle = await _close_cycle_fixture(session, position="292.899999999999977")
        client = _FakeCloseClient()
        executor = DemoExecutor(client, demo_config())
        now_ms = int(time.time() * 1000)
        quote = QuoteGuard(last=D("0.05"), bid=D("0.049"), ask=D("0.051"), ts_ms=now_ms, trigger_price=D("0.05"))
        order = await executor.close_cycle(
            session, cycle, D("292.899999999999977"), quote, close_reason="max_hold"
        )
        assert order is not None
        assert order.status == "SUBMITTED"
        assert client.placed[0]["sz"] == "292.9"
        assert cycle.status == "CLOSING"
    await engine.dispose()


@pytest.mark.asyncio
async def test_close_cycle_falls_back_to_close_position_on_lot_reject():
    from app.execution.demo_executor import DemoExecutor
    from app.models.tables import Base
    from tests.conftest import demo_config

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        cycle = await _close_cycle_fixture(session, position="292.9")
        client = _FakeCloseClient(reject_scode="51121")
        executor = DemoExecutor(client, demo_config())
        now_ms = int(time.time() * 1000)
        quote = QuoteGuard(last=D("0.05"), bid=D("0.049"), ask=D("0.051"), ts_ms=now_ms, trigger_price=D("0.05"))
        order = await executor.close_cycle(session, cycle, D("292.9"), quote, close_reason="max_hold")
        assert order is not None
        assert order.status == "SUBMITTED"
        assert client.closed == [("H-USDT-SWAP", "isolated", "long")]
    await engine.dispose()


@pytest.mark.asyncio
async def test_close_cycle_uses_new_cl_ord_id_after_rejected():
    from sqlalchemy import select

    from app.execution.client_order_id import make_cl_ord_id
    from app.execution.demo_executor import DemoExecutor
    from app.models.tables import Base, Order
    from tests.conftest import demo_config

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        cycle = await _close_cycle_fixture(session, position="292.9")
        first_id = make_cl_ord_id(cycle.short_id, "MH", "CLOSE", 1)
        session.add(
            Order(
                cycle_id=cycle.id,
                inst_id=cycle.inst_id,
                client_order_id=first_id,
                side="sell",
                action="CLOSE",
                status="REJECTED",
                target_sz=D("292.9"),
                updated_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
            )
        )
        await session.flush()
        client = _FakeCloseClient()
        executor = DemoExecutor(client, demo_config())
        now_ms = int(time.time() * 1000)
        quote = QuoteGuard(last=D("0.05"), bid=D("0.049"), ask=D("0.051"), ts_ms=now_ms, trigger_price=D("0.05"))
        order = await executor.close_cycle(session, cycle, D("292.9"), quote, close_reason="max_hold")
        assert order is not None
        assert order.client_order_id == make_cl_ord_id(cycle.short_id, "MH", "CLOSE", 2)
        assert client.placed[0]["clOrdId"] == order.client_order_id
        rows = (await session.scalars(select(Order).where(Order.action == "CLOSE"))).all()
        assert len(rows) == 2
    await engine.dispose()


@pytest.mark.asyncio
async def test_close_cycle_reuses_failed_cl_ord_id_after_99_attempts():
    from sqlalchemy import select

    from app.execution.client_order_id import make_cl_ord_id
    from app.execution.demo_executor import DemoExecutor
    from app.models.tables import Base, Order
    from tests.conftest import demo_config

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        cycle = await _close_cycle_fixture(session, position="292.9")
        for attempt in range(1, 100):
            session.add(
                Order(
                    cycle_id=cycle.id,
                    inst_id=cycle.inst_id,
                    client_order_id=make_cl_ord_id(cycle.short_id, "MH", "CLOSE", attempt),
                    side="sell",
                    action="CLOSE",
                    status="FAILED",
                    target_sz=D("292.9"),
                    updated_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
                )
            )
        await session.flush()
        client = _FakeCloseClient()
        executor = DemoExecutor(client, demo_config())
        now_ms = int(time.time() * 1000)
        quote = QuoteGuard(last=D("0.05"), bid=D("0.049"), ask=D("0.051"), ts_ms=now_ms, trigger_price=D("0.05"))
        order = await executor.close_cycle(session, cycle, D("292.9"), quote, close_reason="max_hold")
        assert order is not None
        assert order.client_order_id == make_cl_ord_id(cycle.short_id, "MH", "CLOSE", 1)
        assert order.status == "SUBMITTED"
        rows = (await session.scalars(select(Order).where(Order.action == "CLOSE"))).all()
        assert len(rows) == 99
    await engine.dispose()
