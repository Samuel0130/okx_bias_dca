from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.decimal_utils import D, ONE, ZERO
from app.execution.fill_sync import parse_fill_time
from app.models.tables import AccountBill, Fill, Order, StrategyCycle, StrategyLedger

_LAST_SYNC_MONO = 0.0
_SYNC_INTERVAL_SEC = 30.0
_FUNDING_TYPES = frozenset({"8", "fund"})
_PNL_TYPES = frozenset({"2", "pnl"})
_LIQ_TYPES = frozenset({"5"})
# 平仓成交入账后，Gate account_book 的 pnl 可能晚几秒才出来。
_CLOSE_BILL_SLACK = timedelta(minutes=5)


def split_by_weights(amount: Decimal, weights: dict[str, Decimal]) -> dict[str, Decimal]:
    items = [(key, weight) for key, weight in weights.items() if weight > ZERO]
    if not items:
        items = [(key, ONE) for key in weights]
    if not items:
        return {}
    total = sum((weight for _, weight in items), ZERO)
    out: dict[str, Decimal] = {}
    allocated = ZERO
    for index, (key, weight) in enumerate(items):
        if index == len(items) - 1:
            out[key] = amount - allocated
        else:
            part = amount * weight / total
            out[key] = part
            allocated += part
    return out


def recompute_ledger_equity(ledger: StrategyLedger) -> None:
    liq = D(str(ledger.total_liquidation_fee or 0))
    ledger.current_equity = (
        D(str(ledger.initial_equity))
        + D(str(ledger.realized_pnl))
        + D(str(ledger.unrealized_pnl))
        - D(str(ledger.total_fee))
        - liq
        + D(str(ledger.total_funding))
    )


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


async def ingest_bill(session: AsyncSession, payload: dict[str, Any]) -> bool:
    bill_id = str(payload.get("billId") or "")
    if not bill_id:
        return False
    existing = await session.scalar(select(AccountBill).where(AccountBill.bill_id == bill_id))
    if existing is not None:
        return False
    bill_type = str(payload.get("type") or "")
    pnl = D(payload.get("pnl") or "0")
    fee = D(payload.get("fee") or "0")
    inst_id = str(payload.get("instId") or "")
    bill_time = parse_fill_time(payload.get("ts") or payload.get("fillTime"))
    size = abs(D(payload.get("sz") or "0"))
    bill = AccountBill(
        bill_id=bill_id,
        inst_id=inst_id,
        bill_type=bill_type,
        sub_type=str(payload.get("subType") or ""),
        pnl=pnl,
        fee=fee,
        size=size,
        bill_time=bill_time,
        raw_response_json=payload,
    )
    session.add(bill)
    allocated: dict[str, Decimal] = {}
    if bill_type in _FUNDING_TYPES:
        allocated = await _allocate(session, inst_id, bill_time, pnl)
        await _apply_to_ledgers(session, allocated, funding=True)
    elif bill_type in _LIQ_TYPES:
        cost = abs(fee)
        if cost > ZERO:
            allocated = await _allocate(session, inst_id, bill_time, cost)
            await _apply_to_ledgers(session, allocated, funding=False)
    elif bill_type in _PNL_TYPES:
        allocated = await _allocate(session, inst_id, bill_time, pnl)
        if not allocated:
            allocated = await _allocate_any_ledger(session, inst_id, bill_time, pnl)
        # 账本 realized 由 rebuild_realized_pnl_from_bills 按账单 SET，避免和成交重算双计。
    bill.allocated_json = {key: str(value) for key, value in allocated.items()}
    await session.flush()
    return True


async def _apply_to_ledgers(
    session: AsyncSession,
    allocated: dict[str, Decimal],
    *,
    funding: bool,
) -> None:
    if not allocated:
        return
    ledgers = {row.id: row for row in (await session.scalars(select(StrategyLedger))).all()}
    for ledger_id, amount in allocated.items():
        ledger = ledgers.get(ledger_id)
        if ledger is None:
            continue
        if funding:
            ledger.total_funding = D(str(ledger.total_funding)) + amount
        else:
            ledger.total_liquidation_fee = D(str(ledger.total_liquidation_fee or 0)) + amount
        recompute_ledger_equity(ledger)


async def _allocate(
    session: AsyncSession,
    inst_id: str,
    bill_time: datetime,
    amount: Decimal,
) -> dict[str, Decimal]:
    if amount == ZERO or not inst_id:
        return {}
    cycles = (
        await session.scalars(select(StrategyCycle).where(StrategyCycle.inst_id == inst_id))
    ).all()
    live: dict[str, Decimal] = {}
    stale: dict[str, Decimal] = {}
    for cycle in cycles:
        ledger = await session.get(StrategyLedger, cycle.ledger_id)
        if ledger is not None:
            started = _aware(ledger.started_at)
            billed = _aware(bill_time)
            if started is not None and billed is not None and billed < started:
                continue
        if not _cycle_covers(cycle, bill_time):
            continue
        qty = D(str(cycle.position_contracts or "0"))
        if qty > ZERO:
            live[cycle.ledger_id] = D(str(live.get(cycle.ledger_id) or "0")) + qty
        else:
            stale[cycle.ledger_id] = D(str(stale.get(cycle.ledger_id) or "0")) + ONE
    return split_by_weights(amount, live or stale)


def _cycle_covers(cycle: StrategyCycle, bill_time: datetime) -> bool:
    started = _aware(cycle.started_at)
    closed = _aware(cycle.closed_at)
    billed = _aware(bill_time)
    if billed is None:
        return True
    if started is not None and started > billed:
        return False
    if closed is not None and closed + _CLOSE_BILL_SLACK < billed:
        return False
    return True


async def _allocate_any_ledger(
    session: AsyncSession,
    inst_id: str,
    bill_time: datetime,
    amount: Decimal,
) -> dict[str, Decimal]:
    """关仓后账单对不上周期时，记到该币有过仓、且账本已启动的账本上。"""
    if amount == ZERO:
        return {}
    billed = _aware(bill_time)
    weights: dict[str, Decimal] = {}
    cycles = (await session.scalars(select(StrategyCycle))).all()
    for cycle in cycles:
        if inst_id and cycle.inst_id != inst_id:
            continue
        ledger = await session.get(StrategyLedger, cycle.ledger_id)
        if ledger is None:
            continue
        started = _aware(ledger.started_at)
        if started is not None and billed is not None and billed < started:
            continue
        weights[cycle.ledger_id] = D(str(weights.get(cycle.ledger_id) or 0)) + ONE
    if not weights:
        for ledger in (await session.scalars(select(StrategyLedger))).all():
            started = _aware(ledger.started_at)
            if started is not None and billed is not None and billed < started:
                continue
            weights[ledger.id] = ONE
    return split_by_weights(amount, weights)


async def sync_account_bills(session: AsyncSession, client: Any, *, force: bool = False) -> int:
    global _LAST_SYNC_MONO
    now = time.monotonic()
    if not force and _LAST_SYNC_MONO and now - _LAST_SYNC_MONO < _SYNC_INTERVAL_SEC:
        return 0
    _LAST_SYNC_MONO = now
    applied = 0
    for bill_type in ("8", "5"):
        after: str | None = None
        for _ in range(10):
            try:
                rows = await client.get_bills(inst_type="SWAP", bill_type=bill_type, after=after, limit=100)
            except Exception:
                break
            if not rows:
                break
            page_new = 0
            for item in rows:
                if await ingest_bill(session, item):
                    applied += 1
                    page_new += 1
            if page_new == 0 and after is None:
                break
            after = str(rows[-1].get("billId") or "")
            if not after or len(rows) < 100:
                break
    await rebuild_trading_fees_from_fills(session)
    from app.execution.fill_sync import rebuild_realized_pnl_from_fills

    await apply_unallocated_funding_bills(session)
    await rebuild_realized_pnl_from_fills(session)
    await apply_unallocated_pnl_bills(session)
    await rebuild_realized_pnl_from_bills(session)
    return applied


async def apply_unallocated_pnl_bills(session: AsyncSession) -> int:
    bills = (
        await session.scalars(select(AccountBill).where(AccountBill.bill_type.in_(tuple(_PNL_TYPES))))
    ).all()
    applied = 0
    for bill in bills:
        allocated = bill.allocated_json if isinstance(bill.allocated_json, dict) else {}
        if allocated:
            continue
        amount = D(str(bill.pnl or 0))
        if amount == ZERO:
            continue
        parts = await _allocate(session, bill.inst_id, bill.bill_time, amount)
        if not parts:
            parts = await _allocate_any_ledger(session, bill.inst_id, bill.bill_time, amount)
        if not parts:
            continue
        bill.allocated_json = {key: str(value) for key, value in parts.items()}
        applied += 1
    if applied:
        await session.flush()
    return applied


async def rebuild_realized_pnl_from_bills(session: AsyncSession) -> bool:
    """有交易所 pnl 账单时，账本已实现以账单为准，不再用均价估算。"""
    bills = (
        await session.scalars(select(AccountBill).where(AccountBill.bill_type.in_(tuple(_PNL_TYPES))))
    ).all()
    if not bills:
        return False
    by_ledger: dict[str, Decimal] = defaultdict(lambda: ZERO)
    allocated_any = False
    for bill in bills:
        allocated = bill.allocated_json if isinstance(bill.allocated_json, dict) else {}
        if not allocated:
            continue
        allocated_any = True
        for ledger_id, amount in allocated.items():
            by_ledger[str(ledger_id)] += D(amount)
    if not allocated_any:
        return False
    for ledger in (await session.scalars(select(StrategyLedger))).all():
        target = by_ledger.get(ledger.id, ZERO)
        if D(str(ledger.realized_pnl or 0)) == target:
            continue
        ledger.realized_pnl = target
        recompute_ledger_equity(ledger)
    await session.flush()
    return True


async def apply_unallocated_funding_bills(session: AsyncSession) -> int:
    """Gate account_book 的 fund 与 OKX type=8 一样要进账本。"""
    bills = (
        await session.scalars(
            select(AccountBill).where(AccountBill.bill_type.in_(tuple(_FUNDING_TYPES)))
        )
    ).all()
    applied = 0
    for bill in bills:
        allocated = bill.allocated_json if isinstance(bill.allocated_json, dict) else {}
        if allocated:
            continue
        amount = D(str(bill.pnl or 0))
        if amount == ZERO:
            continue
        parts = await _allocate(session, bill.inst_id, bill.bill_time, amount)
        if not parts:
            continue
        await _apply_to_ledgers(session, parts, funding=True)
        bill.allocated_json = {key: str(value) for key, value in parts.items()}
        applied += 1
    if applied:
        await session.flush()
    return applied


async def rebuild_trading_fees_from_fills(session: AsyncSession) -> None:
    """用已关联订单的成交手续费重算账本，避免漏记。"""
    rows = (
        await session.execute(
            select(StrategyCycle.ledger_id, func.coalesce(func.sum(Fill.fee), 0)).join(
                Order, Fill.order_id == Order.id
            ).join(StrategyCycle, Order.cycle_id == StrategyCycle.id).group_by(StrategyCycle.ledger_id)
        )
    ).all()
    by_ledger = {ledger_id: D(str(total if total is not None else 0)) for ledger_id, total in rows}
    # ``close-position`` 成交没有本地 client order。fill_sync 会把其精确的
    # 分账结果写入 raw_response_json，重建手续费时也要纳入，否则下一次
    # 对账会把刚记入的手动平仓手续费重置为 0。
    orphan_fills = (
        await session.scalars(select(Fill).where(Fill.order_id.is_(None)))
    ).all()
    for fill in orphan_fills:
        raw = fill.raw_response_json if isinstance(fill.raw_response_json, dict) else {}
        allocations = raw.get("_local_fee_allocations")
        if not isinstance(allocations, dict):
            continue
        for ledger_id, amount in allocations.items():
            by_ledger[str(ledger_id)] = D(str(by_ledger.get(str(ledger_id)) or 0)) + D(amount)
    for ledger in (await session.scalars(select(StrategyLedger))).all():
        target = by_ledger.get(ledger.id, ZERO)
        if D(str(ledger.total_fee or 0)) == target:
            continue
        ledger.total_fee = target
        recompute_ledger_equity(ledger)
