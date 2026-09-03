from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.loader import StrategyConfig
from app.core.decimal_utils import D, ZERO
from app.execution.bill_sync import recompute_ledger_equity, sync_account_bills
from app.execution.fill_sync import MANUAL_FLATTEN, ingest_fill, reduce_open_positions
from app.exchange.base import ExchangeClient
from app.exchange.errors import OkxApiError
from app.market.service import utcnow
from app.models.tables import ControlState, Order, StrategyCycle, StrategyEvent, StrategyLedger
from app.strategy.direction import trade_side
from app.strategy.state_machine import CycleStatus


WORKING_ORDER_STATUSES = frozenset(
    {
        "CREATED",
        "SUBMITTING",
        "SUBMITTED",
        "PARTIALLY_FILLED",
        "UNKNOWN",
        "LIVE",
        "CANCEL_PENDING",
    }
)


class FlattenError(RuntimeError):
    """全平未能达到交易所、本地双重零状态。"""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details = details or {}


def _positive_positions(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for row in rows:
        try:
            qty = D(row.get("pos") or "0")
        except Exception:
            qty = ZERO
        # OKX normally reports ``pos`` as a positive quantity even in
        # long/short mode, but net-mode responses may use a signed value.
        # Treat either sign as an active position so "全平" cannot silently
        # leave a negative/net position behind.
        if abs(qty) > ZERO and row.get("instId"):
            result.append(row)
    return result


def _positive_mark_map(rows: list[dict[str, Any]]) -> dict[str, Decimal]:
    result: dict[str, Decimal] = {}
    for row in rows:
        inst_id = str(row.get("instId") or "")
        if not inst_id:
            continue
        px = D(row.get("markPx") or row.get("last") or row.get("lastPx") or "0")
        if px > ZERO:
            result[inst_id] = px
    return result


async def _control(session: AsyncSession) -> ControlState:
    row = await session.get(ControlState, "global")
    if row is None:
        row = ControlState(id="global", trading_env="demo")
        session.add(row)
        await session.flush()
    return row


async def _record_event(
    session: AsyncSession,
    event: str,
    reason: str,
    payload: dict[str, Any],
) -> None:
    session.add(
        StrategyEvent(
            event=event,
            inst_id=None,
            cycle_id=None,
            reason=reason,
            payload_json=payload,
        )
    )


async def _sync_manual_fills(session: AsyncSession, client: ExchangeClient) -> int:
    """同步成交，并把 order-less close-position 成交标为手动全平。"""
    rows = await client.get_fills("SWAP")
    count = 0
    for payload in rows:
        fill = await ingest_fill(
            session,
            payload,
            unmatched_close_reason=MANUAL_FLATTEN,
        )
        if fill is not None:
            count += 1
    return count


async def _cancel_pending(
    client: ExchangeClient,
    pending: list[dict[str, Any]],
    errors: list[str],
) -> int:
    canceled = 0
    for row in pending:
        inst_id = str(row.get("instId") or "")
        ord_id = str(row.get("ordId") or "") or None
        cl_ord_id = str(row.get("clOrdId") or "") or None
        if not inst_id or (ord_id is None and cl_ord_id is None):
            errors.append(f"无法识别挂单: {row}")
            continue
        try:
            result = await client.cancel_order(inst_id, ord_id=ord_id, cl_ord_id=cl_ord_id)
            bad = [item for item in (result or []) if str(item.get("sCode") or "0") not in {"", "0"}]
            if bad:
                errors.append(f"撤单返回失败 {inst_id}/{ord_id or cl_ord_id}: {bad[0]}")
            else:
                canceled += 1
        except OkxApiError as exc:
            # 订单可能在 worker/交易所竞态中刚好成交或撤掉；下一轮快照会确认。
            errors.append(f"撤单失败 {inst_id}/{ord_id or cl_ord_id}: {exc.code} {exc.msg}")
        except Exception as exc:
            errors.append(f"撤单异常 {inst_id}/{ord_id or cl_ord_id}: {exc}")
    return canceled


async def _close_positions(
    client: ExchangeClient,
    positions: list[dict[str, Any]],
    errors: list[str],
) -> int:
    requested = 0
    for row in positions:
        inst_id = str(row.get("instId") or "")
        if not inst_id:
            continue
        mgn_mode = str(row.get("mgnMode") or "isolated")
        pos_side = str(row.get("posSide") or "")
        # long_short_mode 使用 posSide；net 模式则让 OKX 自己选择方向。
        pos_arg = None if pos_side in {"", "net"} else pos_side
        try:
            result = await client.close_position(inst_id, mgn_mode, pos_arg)
            bad = [item for item in (result or []) if str(item.get("sCode") or "0") not in {"", "0"}]
            if bad:
                errors.append(f"平仓返回失败 {inst_id}/{pos_side}: {bad[0]}")
            else:
                requested += 1
        except OkxApiError as exc:
            errors.append(f"平仓失败 {inst_id}/{pos_side}: {exc.code} {exc.msg}")
        except Exception as exc:
            errors.append(f"平仓异常 {inst_id}/{pos_side}: {exc}")
    return requested


def _filter_inst(rows: list[dict[str, Any]], inst_ids: set[str] | None) -> list[dict[str, Any]]:
    if inst_ids is None:
        return rows
    return [row for row in rows if str(row.get("instId") or "") in inst_ids]


async def _exchange_flatten(
    session: AsyncSession,
    client: ExchangeClient,
    *,
    timeout_seconds: float,
    poll_seconds: float,
    inst_ids: set[str] | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    errors: list[str] = []
    canceled = 0
    close_requests = 0
    fills_synced = 0
    last_fill_sync = 0.0
    pending: list[dict[str, Any]] = []
    positions: list[dict[str, Any]] = []
    scope = "指定合约" if inst_ids is not None else "全账户"

    while True:
        try:
            pending = _filter_inst(await client.get_pending_orders("SWAP"), inst_ids)
            positions = _filter_inst(
                _positive_positions(await client.get_positions("SWAP")),
                inst_ids,
            )
        except Exception as exc:
            raise FlattenError("读取交易所挂单/持仓失败", details={"error": str(exc)}) from exc

        if pending:
            canceled += await _cancel_pending(client, pending, errors)
        if positions:
            close_requests += await _close_positions(client, positions, errors)

        # 成交列表既用于账本入账，也能让下一轮本地对账尽快看到平仓结果。
        now = time.monotonic()
        if now - last_fill_sync >= 0.8 or (not pending and not positions):
            try:
                fills_synced += await _sync_manual_fills(session, client)
                await session.commit()
            except Exception as exc:
                await session.rollback()
                errors.append(f"同步平仓成交失败: {exc}")
            last_fill_sync = now

        if not pending and not positions:
            break
        if time.monotonic() - started >= timeout_seconds:
            raise FlattenError(
                f"交易所{scope}平仓超时",
                details={
                    "instIds": sorted(inst_ids) if inst_ids is not None else None,
                    "pendingOrders": len(pending),
                    "activePositions": len(positions),
                    "errors": errors[-20:],
                    "canceled": canceled,
                    "closeRequests": close_requests,
                },
            )
        await asyncio.sleep(poll_seconds)

    # 最后再取一次快照，避免恰在循环边界出现新挂单/成交。
    try:
        pending = _filter_inst(await client.get_pending_orders("SWAP"), inst_ids)
        positions = _filter_inst(
            _positive_positions(await client.get_positions("SWAP")),
            inst_ids,
        )
    except Exception as exc:
        raise FlattenError("平仓后复核交易所状态失败", details={"error": str(exc)}) from exc
    if pending or positions:
        raise FlattenError(
            f"{scope}平仓复核仍发现交易所仓位或挂单",
            details={
                "instIds": sorted(inst_ids) if inst_ids is not None else None,
                "pendingOrders": len(pending),
                "activePositions": len(positions),
                "errors": errors[-20:],
            },
        )
    try:
        fills_synced += await _sync_manual_fills(session, client)
        await session.commit()
    except Exception as exc:
        await session.rollback()
        raise FlattenError("最后一次同步平仓成交失败", details={"error": str(exc)}) from exc
    return {
        "instIds": sorted(inst_ids) if inst_ids is not None else None,
        "pendingOrders": 0,
        "activePositions": 0,
        "canceled": canceled,
        "closeRequests": close_requests,
        "fillsSynced": fills_synced,
        "warnings": errors[-20:],
    }


async def _mark_local_flat(
    session: AsyncSession,
    client: ExchangeClient,
    config: StrategyConfig,
    *,
    inst_ids: set[str] | None = None,
) -> dict[str, Any]:
    """在交易所确认目标仓位已零后清理本地周期，绝不在此前伪造 CLOSED。"""
    try:
        marks = _positive_mark_map(await client.get_mark_prices("SWAP"))
    except Exception:
        marks = {}
    try:
        tickers = await client.get_tickers("SWAP")
        for inst_id, px in _positive_mark_map(tickers).items():
            marks.setdefault(inst_id, px)
    except Exception:
        pass

    active_q = select(StrategyCycle).where(StrategyCycle.status != CycleStatus.CLOSED.value)
    if inst_ids is not None:
        active_q = active_q.where(StrategyCycle.inst_id.in_(sorted(inst_ids)))
    active = (await session.scalars(active_q)).all()
    groups: dict[tuple[str, str], Decimal] = defaultdict(lambda: ZERO)
    for cycle in active:
        qty = D(str(cycle.position_contracts or "0"))
        if qty > ZERO:
            groups[(cycle.inst_id, trade_side(cycle.direction))] += qty

    # 交易所目标挂单已清；把本地仍标记为工作中的订单收敛为 CANCELED，之后才处理周期。
    working_q = select(Order).where(Order.status.in_(list(WORKING_ORDER_STATUSES)))
    if inst_ids is not None:
        working_q = working_q.where(Order.inst_id.in_(sorted(inst_ids)))
    working = (await session.scalars(working_q)).all()
    for order in working:
        order.status = "CANCELED"

    for (inst_id, side), qty in groups.items():
        price = marks.get(inst_id)
        if price is None or price <= ZERO:
            rows = [c for c in active if c.inst_id == inst_id and trade_side(c.direction) == side]
            for row in rows:
                for candidate in (row.mark_price, row.average_price, row.anchor_price):
                    if candidate is not None and D(str(candidate)) > ZERO:
                        price = D(str(candidate))
                        break
                if price is not None:
                    break
        if price is None or price <= ZERO:
            raise FlattenError(
                f"本地周期 {inst_id} 缺少可用标记价，拒绝伪造平仓入账",
                details={"instId": inst_id, "positionSide": side, "contracts": str(qty)},
            )
        remaining = await reduce_open_positions(
            session,
            inst_id,
            qty,
            price,
            reason=MANUAL_FLATTEN,
            sides={side},
        )
        if remaining > ZERO:
            raise FlattenError(
                f"本地周期无法完全扣减 {inst_id} 仓位",
                details={"instId": inst_id, "positionSide": side, "remaining": str(remaining)},
            )

    now = utcnow()
    active_after_q = select(StrategyCycle).where(StrategyCycle.status != CycleStatus.CLOSED.value)
    if inst_ids is not None:
        active_after_q = active_after_q.where(StrategyCycle.inst_id.in_(sorted(inst_ids)))
    active_after = (await session.scalars(active_after_q)).all()
    touched_ledger_ids: set[str] = set()
    for cycle in active_after:
        if D(str(cycle.position_contracts or "0")) > ZERO:
            raise FlattenError(
                f"本地仍有未清仓周期 {cycle.id}",
                details={"cycleId": cycle.id, "instId": cycle.inst_id},
            )
        cycle.position_contracts = ZERO
        cycle.status = CycleStatus.CLOSED.value
        cycle.close_reason = MANUAL_FLATTEN
        cycle.closed_at = cycle.closed_at or now
        cycle.mark_price = cycle.mark_price or marks.get(cycle.inst_id)
        touched_ledger_ids.add(cycle.ledger_id)
    for cycle in active:
        touched_ledger_ids.add(cycle.ledger_id)

    if inst_ids is None:
        ledgers = (await session.scalars(select(StrategyLedger))).all()
    elif touched_ledger_ids:
        ledgers = (
            await session.scalars(
                select(StrategyLedger).where(StrategyLedger.id.in_(sorted(touched_ledger_ids)))
            )
        ).all()
    else:
        ledgers = []
    for ledger in ledgers:
        if inst_ids is None:
            ledger.unrealized_pnl = ZERO
            ledger.used_margin = ZERO
            ledger.position_notional = ZERO
        recompute_ledger_equity(ledger)
        ledger.available_equity = ledger.current_equity

    try:
        await sync_account_bills(session, client, force=True)
    except Exception as exc:
        # 账单接口短暂不可用不应把已确认的仓位重新标成未平；记录警告，
        # 但交易手续费会在 worker 后续周期重建。
        await _record_event(session, "manual_flatten_warning", f"同步账单失败: {exc}", {})
    await session.flush()

    remaining_orders_q = select(Order).where(Order.status.in_(list(WORKING_ORDER_STATUSES)))
    remaining_positions_q = select(StrategyCycle).where(
        StrategyCycle.status != CycleStatus.CLOSED.value,
        StrategyCycle.position_contracts > ZERO,
    )
    if inst_ids is not None:
        remaining_orders_q = remaining_orders_q.where(Order.inst_id.in_(sorted(inst_ids)))
        remaining_positions_q = remaining_positions_q.where(
            StrategyCycle.inst_id.in_(sorted(inst_ids))
        )
    remaining_orders = (await session.scalars(remaining_orders_q)).all()
    remaining_positions = (await session.scalars(remaining_positions_q)).all()
    if remaining_orders or remaining_positions:
        raise FlattenError(
            "本地平仓复核失败",
            details={
                "instIds": sorted(inst_ids) if inst_ids is not None else None,
                "workingOrders": len(remaining_orders),
                "activePositions": len(remaining_positions),
            },
        )
    return {
        "instIds": sorted(inst_ids) if inst_ids is not None else None,
        "localWorkingOrders": 0,
        "localActivePositions": 0,
        "closedCycles": len(active_after),
    }


async def flatten_all(
    session: AsyncSession,
    client: ExchangeClient,
    config: StrategyConfig,
    *,
    timeout_seconds: float = 45.0,
    poll_seconds: float = 0.75,
) -> dict[str, Any]:
    """安全全平：先锁住控制状态，再撤单、平仓、同步、清理本地账本。"""
    if config.trading_environment != "demo" or config.execution_phase != "demo_order":
        raise FlattenError("手动全平要求 OKX 模拟盘 demo_order 阶段")

    control = await _control(session)
    control.flattening = True
    control.pause_all = True
    control.stop_new_entries = True
    control.strategy_ready = False
    control.last_error = None
    await session.commit()
    await _record_event(session, "manual_flatten_started", "用户请求全平", {})
    await session.commit()

    try:
        exchange = await _exchange_flatten(
            session,
            client,
            timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds,
        )
        local = await _mark_local_flat(session, client, config)
        control = await _control(session)
        control.flattening = False
        # 全平后继续暂停，避免按钮返回的一瞬间又重新开仓；用户可用「继续运行」解除。
        control.pause_all = True
        control.stop_new_entries = True
        control.strategy_ready = True
        control.last_error = None
        await _record_event(
            session,
            "manual_flatten_completed",
            "交易所与本地账本均已确认零仓",
            {"exchange": exchange, "local": local},
        )
        await session.commit()
        return {"status": "ok", "exchange": exchange, "local": local, "paused": True}
    except FlattenError as exc:
        await session.rollback()
        control = await _control(session)
        control.flattening = True
        control.pause_all = True
        control.stop_new_entries = True
        control.strategy_ready = False
        control.last_error = str(exc)
        await _record_event(session, "manual_flatten_failed", str(exc), exc.details)
        await session.commit()
        raise
    except Exception as exc:
        await session.rollback()
        control = await _control(session)
        control.flattening = True
        control.pause_all = True
        control.stop_new_entries = True
        control.strategy_ready = False
        control.last_error = str(exc)
        await _record_event(session, "manual_flatten_failed", str(exc), {"error": str(exc)})
        await session.commit()
        raise FlattenError("手动全平失败，已保持暂停并禁止开仓", details={"error": str(exc)}) from exc


async def flatten_instrument(
    session: AsyncSession,
    client: ExchangeClient,
    config: StrategyConfig,
    inst_id: str,
    *,
    timeout_seconds: float = 45.0,
    poll_seconds: float = 0.75,
) -> dict[str, Any]:
    """平掉单个合约：撤该币挂单、平该币仓位，并清理对应本地周期。

    与全平不同：不强制暂停策略；仅短暂置 ``flattening`` 防止 worker 抢跑下单，
    成功后恢复原先闸门状态。
    """
    if config.trading_environment != "demo" or config.execution_phase != "demo_order":
        raise FlattenError("手动平仓要求 OKX 模拟盘 demo_order 阶段")
    target = str(inst_id or "").strip().upper()
    if not target:
        raise FlattenError("缺少合约代码")
    scope = {target}

    control = await _control(session)
    prev_pause = bool(control.pause_all)
    prev_stop = bool(control.stop_new_entries)
    prev_ready = bool(control.strategy_ready)
    control.flattening = True
    control.strategy_ready = False
    control.last_error = None
    await session.commit()
    await _record_event(
        session,
        "manual_flatten_started",
        f"用户请求平仓 {target}",
        {"instId": target, "scope": "instrument"},
    )
    await session.commit()

    try:
        exchange = await _exchange_flatten(
            session,
            client,
            timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds,
            inst_ids=scope,
        )
        local = await _mark_local_flat(session, client, config, inst_ids=scope)
        control = await _control(session)
        control.flattening = False
        control.pause_all = prev_pause
        control.stop_new_entries = prev_stop
        control.strategy_ready = prev_ready if prev_ready else True
        control.last_error = None
        await _record_event(
            session,
            "manual_flatten_completed",
            f"已确认 {target} 交易所与本地账本均已平仓",
            {"exchange": exchange, "local": local, "instId": target},
        )
        await session.commit()
        return {
            "status": "ok",
            "instId": target,
            "exchange": exchange,
            "local": local,
            "paused": prev_pause,
        }
    except FlattenError as exc:
        await session.rollback()
        control = await _control(session)
        control.flattening = False
        control.pause_all = prev_pause
        control.stop_new_entries = prev_stop
        control.strategy_ready = prev_ready
        control.last_error = str(exc)
        await _record_event(
            session,
            "manual_flatten_failed",
            str(exc),
            {**exc.details, "instId": target},
        )
        await session.commit()
        raise
    except Exception as exc:
        await session.rollback()
        control = await _control(session)
        control.flattening = False
        control.pause_all = prev_pause
        control.stop_new_entries = prev_stop
        control.strategy_ready = prev_ready
        control.last_error = str(exc)
        await _record_event(
            session,
            "manual_flatten_failed",
            str(exc),
            {"error": str(exc), "instId": target},
        )
        await session.commit()
        raise FlattenError(f"手动平仓 {target} 失败", details={"error": str(exc), "instId": target}) from exc
