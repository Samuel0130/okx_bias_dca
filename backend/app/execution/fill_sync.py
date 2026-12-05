from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.decimal_utils import D, ZERO, pct_to_ratio
from app.execution.order_state import map_okx_state
from app.models.tables import Fill, InstrumentMetadata, Order, StrategyCycle, StrategyLedger, WaveLevel
from app.strategy.contract_size import InstrumentSpec
from app.strategy.direction import is_short, trade_side
from app.execution.client_order_id import close_reason_from_client_order_id
from app.strategy.liquidation import FORCED_CLOSE, keep_forced_close, remember_forced_close
from app.strategy.pnl import unrealized_usdt
from app.strategy.state_machine import CycleStatus


# 与 execution.max_slippage_pct 对齐：成交价偏离标记价超过此值时，仓位记账用标记价。
MAX_FILL_MARK_DEVIATION_PCT = D("5")
# 本地无对应仓位时的平仓入账（部署强平 / 无主仓市价平），不算交易所强平封禁。
MANUAL_FLATTEN = "manual_flatten"
MIN_POSITION_EPSILON = D("1e-12")
# OKX fills/bills subType：5/6 是普通平多/平空（含 close-position）。
# 100–112 强平家族，125–126 ADL。只有这些才写入 skip_after_liquidation 封禁。
_LIQUIDATION_SUBTYPES = frozenset({str(i) for i in range(100, 113)} | {"125", "126"})
# 刚开出来的策略仓：对账至少保护这么久，避免 60s 对账窗口把仓当无主仓。
RECENT_ENTRY_SECONDS = 15 * 60
# 交易所仓位 cTime 在此之内，即使本地还没对上也不准自动市价平。
FRESH_POSITION_SECONDS = 15 * 60


def close_reason_from_fill_payload(payload: dict | None) -> str:
    """无本地订单号的平仓：默认 manual_flatten，仅清算/ADL 记强平封禁。"""
    sub = str((payload or {}).get("subType") or "").strip()
    if sub in _LIQUIDATION_SUBTYPES:
        return FORCED_CLOSE
    return MANUAL_FLATTEN


def orphan_close_client_order_id(fill_id: str) -> str:
    digest = hashlib.sha1(str(fill_id).encode("utf-8")).hexdigest()[:29]
    return f"ORF{digest}"


_INFLIGHT_ORDER_STATUS = frozenset({"SUBMITTING", "SUBMITTED", "LIVE", "PARTIALLY_FILLED"})


async def _lookup_order(
    session: AsyncSession,
    cl_ord_id: str | None,
    exchange_order_id: str | None,
    payload: dict,
) -> Order | None:
    order = None
    if cl_ord_id:
        order = await session.scalar(select(Order).where(Order.client_order_id == cl_ord_id))
    if order is None and exchange_order_id:
        order = await session.scalar(select(Order).where(Order.exchange_order_id == exchange_order_id))
    if order is None:
        order = await _match_inflight_order(session, payload)
    return order


async def _match_inflight_order(session: AsyncSession, payload: dict) -> Order | None:
    inst_id = str(payload.get("instId") or "")
    side = str(payload.get("side") or "").lower()
    if not inst_id or side not in {"buy", "sell"}:
        return None
    rows = (
        await session.scalars(
            select(Order)
            .where(
                Order.inst_id == inst_id,
                Order.side == side,
                Order.action.in_(["CLOSE", "TP", "OPEN", "DCA"]),
                Order.status.in_(list(_INFLIGHT_ORDER_STATUS)),
            )
            .order_by(Order.created_at.desc())
        )
    ).all()
    if not rows:
        return None
    closes = [row for row in rows if row.action in {"CLOSE", "TP"}]
    if len(closes) == 1:
        return closes[0]
    if closes:
        return closes[0]
    return rows[0] if len(rows) == 1 else None


def _effective_fill_size(
    payload: dict,
    order: Order | None,
    *,
    booked: Decimal | None = None,
) -> Decimal:
    """Gate 偶发把已成交拆成 size=0 的成交；有手续费时用订单剩余张数补上。"""
    sz = abs(D(payload.get("fillSz") or payload.get("sz") or "0"))
    if sz > ZERO:
        return sz
    fee = abs(D(payload.get("fee") or "0"))
    if order is None or fee <= ZERO:
        return sz
    used = booked if booked is not None else D(str(order.filled_sz or 0))
    leftover = D(str(order.target_sz or 0)) - used
    return leftover if leftover > ZERO else sz


async def _booked_order_qty(session: AsyncSession, order: Order) -> Decimal:
    fill_qty, _ = await _fill_size_and_avg(session, order.id)
    return max(D(str(order.filled_sz or 0)), fill_qty)


async def _repair_zero_size_fill(session: AsyncSession, fill: Fill, order: Order) -> bool:
    if D(str(fill.size or 0)) > ZERO:
        return False
    payload = dict(fill.raw_response_json or {})
    payload.setdefault("fillSz", str(fill.size or 0))
    payload.setdefault("fee", str(fill.fee or 0))
    sz = _effective_fill_size(payload, order, booked=await _booked_order_qty(session, order))
    if sz <= ZERO:
        return False
    fill.size = sz
    filled = D(str(order.filled_sz or 0)) + sz
    target = D(str(order.target_sz or 0))
    order.filled_sz = min(filled, target) if target > ZERO else filled
    px = D(str(fill.price or 0))
    if px > ZERO and (order.avg_px is None or D(str(order.avg_px or 0)) <= ZERO):
        order.avg_px = px
    return True


def _close_reason_for_order(order: Order, current: str | None) -> str:
    tagged = close_reason_from_client_order_id(order.client_order_id)
    if tagged:
        return keep_forced_close(current, tagged)
    if current in {
        "stop_loss",
        "trail_stop",
        "dropped_from_ranking",
        "time_stop",
        "max_hold",
        FORCED_CLOSE,
    }:
        return str(current)
    return keep_forced_close(current, "take_profit")


def parse_fill_time(raw: str | int | None) -> datetime:
    if raw is None or raw == "":
        return datetime.now(timezone.utc)
    ms = int(raw)
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _position_epsilon(inst: InstrumentMetadata | None) -> Decimal:
    candidates = [MIN_POSITION_EPSILON]
    if inst is not None:
        for raw in (inst.lot_sz, inst.min_sz):
            try:
                value = D(str(raw or "0"))
            except Exception:
                value = ZERO
            if value > ZERO:
                candidates.append(value / D("1000"))
    return max(candidates)


def _snap_position_qty(qty: Decimal, inst: InstrumentMetadata | None) -> Decimal:
    value = D(str(qty or "0"))
    return ZERO if abs(value) <= _position_epsilon(inst) else value


def resolve_fill_price_for_position(
    payload: dict,
    *,
    max_deviation_pct: Decimal = MAX_FILL_MARK_DEVIATION_PCT,
) -> tuple[Decimal, bool]:
    """返回用于本地持仓记账的价格；偏离过大时用标记价，避免止损/强平线算错。

    只用 ``fillMarkPx`` 做偏离判断与替换。``fillIdxPx``（指数）常与成交价有正常基差，
    不能当标记价，否则会把真实成交均价错写成指数价，浮动盈亏全面失真。
    """
    fill_px = D(payload.get("fillPx") or payload.get("px") or "0")
    if fill_px <= ZERO:
        return fill_px, False
    mark_px = D(payload.get("fillMarkPx") or "0")
    if mark_px <= ZERO:
        return fill_px, False
    deviation = abs(fill_px - mark_px) / mark_px
    if max_deviation_pct > ZERO and deviation > pct_to_ratio(max_deviation_pct):
        return mark_px, True
    return fill_px, False


async def _fill_size_and_avg(session: AsyncSession, order_id: str) -> tuple[Decimal, Decimal]:
    """按真实 fill.price 加权，得到订单已成交张数与均价。"""
    rows = (
        await session.scalars(select(Fill).where(Fill.order_id == order_id).order_by(Fill.fill_time.asc()))
    ).all()
    total = ZERO
    weighted = ZERO
    for row in rows:
        sz = D(str(row.size or "0"))
        px = D(str(row.price or "0"))
        if sz <= ZERO or px <= ZERO:
            continue
        total += sz
        weighted += sz * px
    if total <= ZERO:
        return ZERO, ZERO
    return total, weighted / total


async def ingest_fill(
    session: AsyncSession,
    payload: dict,
    *,
    unmatched_close_reason: str | None = None,
    matched_only: bool = False,
) -> Fill | None:
    """入账一笔交易所成交。

    ``unmatched_close_reason`` 只用于没有本地订单号的平仓成交（例如手动
    全平接口发出的 ``close-position``）。默认仍按交易所外部/强平成交处理，
    因而不会改变原有 websocket/对账调用方的语义。

    ``matched_only=True`` 时只入账能对上本地订单的成交，避免对账先被历史
    close-position 把刚开的仓扣成 0，下一步再当成无主仓市价平掉。
    """
    fill_id = str(payload.get("tradeId") or payload.get("fillId") or "")
    if not fill_id:
        fill_id = "-".join(
            [
                "orphan",
                str(payload.get("instId") or ""),
                str(payload.get("ts") or payload.get("fillTime") or ""),
                str(payload.get("side") or ""),
                str(payload.get("fillSz") or payload.get("sz") or ""),
                str(payload.get("fillPx") or payload.get("px") or ""),
            ]
        )
    existing = await session.scalar(select(Fill).where(Fill.fill_id == fill_id))
    cl_ord_id = payload.get("clOrdId") or None
    exchange_order_id = payload.get("ordId") or None
    order = await _lookup_order(session, cl_ord_id, exchange_order_id, payload)
    if existing is not None:
        if existing.order_id is None and order is not None:
            existing.order_id = order.id
            existing.client_order_id = cl_ord_id or existing.client_order_id
            existing.exchange_order_id = exchange_order_id or existing.exchange_order_id
            await _touch_cycle(session, order, existing)
        if order is not None and D(str(existing.size or 0)) <= ZERO:
            if await _repair_zero_size_fill(session, existing, order):
                await sync_open_order_to_cycle(session, order)
        return existing
    if order is None and matched_only:
        return None

    fill = Fill(
        fill_id=fill_id,
        order_id=None if order is None else order.id,
        exchange_order_id=exchange_order_id,
        client_order_id=cl_ord_id,
        inst_id=str(payload.get("instId") or ""),
        side=str(payload.get("side") or ""),
        position_side=str(payload.get("posSide") or "long"),
        price=D(payload.get("fillPx") or payload.get("px") or "0"),
        size=_effective_fill_size(
            payload,
            order,
            booked=await _booked_order_qty(session, order) if order is not None else ZERO,
        ),
        fee=abs(D(payload.get("fee") or "0")),
        fee_currency=str(payload.get("feeCcy") or "USDT"),
        realized_pnl=D(payload.get("fillPnl") or payload.get("pnl") or "0"),
        fill_time=parse_fill_time(payload.get("ts") or payload.get("fillTime")),
        raw_response_json=payload,
    )
    try:
        async with session.begin_nested():
            session.add(fill)
            await session.flush()
    except IntegrityError:
        existing = await session.scalar(select(Fill).where(Fill.fill_id == fill_id))
        if existing is not None:
            if existing.order_id is None and order is not None:
                existing.order_id = order.id
                existing.client_order_id = cl_ord_id or existing.client_order_id
                existing.exchange_order_id = exchange_order_id or existing.exchange_order_id
                await _touch_cycle(session, order, existing)
            return existing
        raise

    if order is None:
        side = fill.side.lower()
        tagged = close_reason_from_client_order_id(cl_ord_id)
        close_reason = unmatched_close_reason or tagged or close_reason_from_fill_payload(payload)
        td_mode = str(payload.get("tdMode") or "").strip().lower() or None
        if td_mode not in {"isolated", "cross"}:
            td_mode = None
        before = await _open_cycle_snapshot(session, fill.inst_id, fill.position_side)
        # 流浪 close-position（空 clOrdId、普通 subtype）不得打到还活着的策略仓。
        # 只有对账/全平在自己发出平仓之后才会带 unmatched_close_reason；
        # 强平/ADL 仍立即扣仓并封禁。
        # 我们自己的 TPCLOSE/SLCLOSE 即使订单还没提交入库，也按策略出场入账。
        stray_close = (
            unmatched_close_reason is None
            and close_reason != FORCED_CLOSE
            and tagged is None
        )
        if stray_close and before:
            return fill
        remaining = fill.size
        if side == "sell" and fill.size > ZERO:
            remaining = await reduce_open_positions(
                session,
                fill.inst_id,
                fill.size,
                fill.price,
                reason=close_reason,
                sides={"long"},
                mgn_mode=td_mode,
                fill_time=fill.fill_time,
            )
        elif side == "buy" and fill.size > ZERO:
            remaining = await reduce_open_positions(
                session,
                fill.inst_id,
                fill.size,
                fill.price,
                reason=close_reason,
                sides={"short"},
                mgn_mode=td_mode,
                fill_time=fill.fill_time,
            )
        await _allocate_unmatched_fill_fee(session, before, fill)
        # 本地无仓可扣：用交易所 fillPnl 记入账本，避免手动强平/无主仓平仓丢账。
        if remaining >= fill.size and fill.realized_pnl != ZERO:
            await book_unmatched_close_fill(
                session,
                fill,
                close_reason=unmatched_close_reason or MANUAL_FLATTEN,
            )
        return fill

    acc_raw = payload.get("accFillSz")
    acc_qty = D(acc_raw) if acc_raw not in (None, "") else None
    if acc_qty is not None and acc_qty > ZERO:
        order.filled_sz = acc_qty
    else:
        filled = D(str(order.filled_sz)) + fill.size
        target = D(str(order.target_sz or "0"))
        order.filled_sz = min(filled, target) if target > ZERO else filled
    if payload.get("avgPx"):
        order.avg_px = D(payload["avgPx"])
    state = payload.get("state")
    if state:
        order.status = map_okx_state(str(state))
    elif D(str(order.target_sz or "0")) > ZERO and D(str(order.filled_sz)) >= D(str(order.target_sz)):
        order.status = "FILLED"
    else:
        order.status = "PARTIALLY_FILLED"
    await _touch_cycle(session, order, fill)
    return fill


async def book_unmatched_close_fill(
    session: AsyncSession,
    fill: Fill,
    *,
    close_reason: str = MANUAL_FLATTEN,
) -> StrategyCycle | None:
    """本地无对应仓位时，把交易所平仓盈亏记成一笔已关闭周期。"""
    pnl = D(str(fill.realized_pnl or 0))
    fee = abs(D(str(fill.fee or 0)))
    if pnl == ZERO and fee == ZERO:
        return None
    if fill.order_id is not None:
        return None
    cl_ord_id = orphan_close_client_order_id(fill.fill_id)
    existing_order = await session.scalar(select(Order).where(Order.client_order_id == cl_ord_id))
    if existing_order is not None:
        fill.order_id = existing_order.id
        fill.client_order_id = cl_ord_id
        return await session.get(StrategyCycle, existing_order.cycle_id) if existing_order.cycle_id else None

    ledger = await _resolve_ledger_for_orphan_fill(session, fill)
    if ledger is None:
        return None
    started = _aware(ledger.started_at)
    fill_time = _aware(fill.fill_time)
    # 账本重置后：交易所历史成交仍会被同步进来，但不得打进新账本。
    if started is not None and fill_time is not None and fill_time < started:
        return None
    pos_side = str(fill.position_side or "long").lower()
    direction = "short" if pos_side == "short" else "long"
    short_id = uuid4().hex[:6].upper()
    while await session.scalar(select(StrategyCycle.id).where(StrategyCycle.short_id == short_id)):
        short_id = uuid4().hex[:6].upper()
    when = fill.fill_time or datetime.now(timezone.utc)
    cycle = StrategyCycle(
        short_id=short_id,
        ledger_id=ledger.id,
        inst_id=fill.inst_id,
        direction=direction,
        status=CycleStatus.CLOSED.value,
        position_contracts=ZERO,
        average_price=fill.price if fill.price > ZERO else None,
        anchor_price=fill.price if fill.price > ZERO else D("0"),
        wave_gap_pct=ZERO,
        max_levels=1,
        calculation_mode="geometric",
        sizing_mode="equity_margin_pct",
        take_profit_mode="net_profit",
        realized_pnl=pnl,
        total_fee=fee,
        close_reason=close_reason,
        started_at=when,
        closed_at=when,
        config_snapshot_json={"source": "unmatched_close_fill", "fill_id": fill.fill_id},
    )
    session.add(cycle)
    await session.flush()
    order = Order(
        cycle_id=cycle.id,
        inst_id=fill.inst_id,
        client_order_id=cl_ord_id,
        exchange_order_id=fill.exchange_order_id,
        side=str(fill.side or "").lower() or ("buy" if direction == "short" else "sell"),
        position_side=pos_side,
        action="CLOSE",
        ord_type="market",
        status="FILLED",
        target_sz=fill.size,
        filled_sz=fill.size,
        avg_px=fill.price if fill.price > ZERO else None,
        raw_response_json={"source": "unmatched_close_fill", "fill_id": fill.fill_id},
    )
    session.add(order)
    await session.flush()
    fill.order_id = order.id
    fill.client_order_id = cl_ord_id
    ledger.realized_pnl = D(str(ledger.realized_pnl or 0)) + pnl
    ledger.total_fee = D(str(ledger.total_fee or 0)) + fee
    _recompute_ledger_equity(ledger)
    return cycle


async def _open_cycle_snapshot(
    session: AsyncSession,
    inst_id: str,
    position_side: str,
) -> dict[str, tuple[str, Decimal]]:
    """Capture local quantities before applying an unmatched close fill."""
    side = str(position_side or "long").lower()
    rows = (
        await session.scalars(
            select(StrategyCycle).where(
                StrategyCycle.inst_id == inst_id,
                StrategyCycle.status.notin_([CycleStatus.CLOSED.value]),
            )
        )
    ).all()
    return {
        row.id: (row.ledger_id, D(str(row.position_contracts or "0")))
        for row in rows
        if trade_side(row.direction) == side and D(str(row.position_contracts or "0")) > ZERO
    }


async def _allocate_unmatched_fill_fee(
    session: AsyncSession,
    before: dict[str, tuple[str, Decimal]],
    fill: Fill,
) -> None:
    """Allocate a fee from an order-less close across cycles it reduced.

    OKX's ``close-position`` fills do not carry one of our client order IDs.
    Without this allocation, realized PnL is updated but the trading fee is
    silently omitted from the affected strategy ledger.
    """
    fee = abs(D(str(fill.fee or "0")))
    if fee <= ZERO or not before:
        return
    rows = (
        await session.scalars(
            select(StrategyCycle).where(StrategyCycle.id.in_(list(before)))
        )
    ).all()
    reduced: list[tuple[StrategyCycle, str, Decimal]] = []
    total = ZERO
    for row in rows:
        _ledger_id, old_qty = before[row.id]
        new_qty = D(str(row.position_contracts or "0"))
        amount = old_qty - max(new_qty, ZERO)
        if amount > ZERO:
            reduced.append((row, _ledger_id, amount))
            total += amount
    if total <= ZERO:
        return
    ledgers: dict[str, StrategyLedger] = {}
    allocations: dict[str, Decimal] = {}
    for row, ledger_id, amount in reduced:
        share = fee * amount / total
        # Keep the final ledger total equal to the exchange fee despite
        # Decimal quantization/SQLite numeric conversion on fractional shares.
        if row is reduced[-1][0]:
            share = fee - sum(allocations.values(), ZERO)
        row.total_fee = D(str(row.total_fee or "0")) + share
        ledger = ledgers.get(ledger_id)
        if ledger is None:
            ledger = await session.get(StrategyLedger, ledger_id)
            if ledger is None:
                continue
            ledgers[ledger_id] = ledger
        ledger.total_fee = D(str(ledger.total_fee or "0")) + share
        allocations[ledger_id] = D(str(allocations.get(ledger_id) or "0")) + share
    for ledger in ledgers.values():
        _recompute_ledger_equity(ledger)
    if allocations:
        raw = dict(fill.raw_response_json or {})
        raw["_local_fee_allocations"] = {
            ledger_id: str(amount) for ledger_id, amount in allocations.items()
        }
        fill.raw_response_json = raw


async def _resolve_ledger_for_orphan_fill(
    session: AsyncSession, fill: Fill
) -> StrategyLedger | None:
    pos_side = str(fill.position_side or "").lower()
    fill_time = _aware(fill.fill_time)
    cycles = (
        await session.scalars(
            select(StrategyCycle)
            .where(StrategyCycle.inst_id == fill.inst_id)
            .order_by(StrategyCycle.started_at.desc())
        )
    ).all()

    def _ledger_covers(ledger: StrategyLedger | None) -> bool:
        if ledger is None:
            return False
        started = _aware(ledger.started_at)
        if started is not None and fill_time is not None and fill_time < started:
            return False
        return True

    for cycle in cycles:
        if pos_side and trade_side(cycle.direction) != pos_side:
            continue
        ledger = await session.get(StrategyLedger, cycle.ledger_id)
        if _ledger_covers(ledger):
            return ledger
    for cycle in cycles:
        ledger = await session.get(StrategyLedger, cycle.ledger_id)
        if _ledger_covers(ledger):
            return ledger
    for ledger in (await session.scalars(select(StrategyLedger).order_by(StrategyLedger.name.asc()))).all():
        if _ledger_covers(ledger):
            return ledger
    return None


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _recompute_ledger_equity(ledger: StrategyLedger) -> None:
    liq = D(str(ledger.total_liquidation_fee or 0))
    ledger.current_equity = (
        D(str(ledger.initial_equity))
        + D(str(ledger.realized_pnl))
        + D(str(ledger.unrealized_pnl))
        - D(str(ledger.total_fee))
        - liq
        + D(str(ledger.total_funding))
    )


def _meta_spec(inst: InstrumentMetadata | None) -> InstrumentSpec | None:
    if inst is None:
        return None
    return InstrumentSpec(
        inst_id=inst.inst_id,
        ct_val=D(str(inst.ct_val or "1")),
        ct_mult=D(str(inst.ct_mult or "1")),
        ct_type=inst.ct_type or "linear",
        lot_sz=D(str(inst.lot_sz or "1")),
        min_sz=D(str(inst.min_sz or "1")),
        tick_sz=D(str(inst.tick_sz or "0.0001")),
    )


def _close_pnl_from_average(
    cycle: StrategyCycle,
    price: Decimal,
    qty: Decimal,
    inst: InstrumentMetadata | None,
    *,
    average: Decimal | None = None,
) -> Decimal:
    """Gate my_trades 没有 fillPnl；用持仓均价对平仓价算已实现。"""
    avg = average if average is not None else D(str(cycle.average_price or "0"))
    if avg <= ZERO or qty <= ZERO or price <= ZERO:
        return ZERO
    piece = unrealized_usdt(
        average=avg,
        mark=price,
        contracts=qty,
        spec=_meta_spec(inst),
        short=is_short(cycle.direction),
    )
    return piece if piece is not None else ZERO


def _average_from_open_fills(fills: list[Fill]) -> Decimal:
    qty = ZERO
    weighted = ZERO
    for fill in fills:
        sz = D(str(fill.size or "0"))
        px = D(str(fill.price or "0"))
        if sz <= ZERO or px <= ZERO:
            continue
        qty += sz
        weighted += sz * px
    return weighted / qty if qty > ZERO else ZERO


async def rebuild_realized_pnl_from_fills(session: AsyncSession) -> int:
    """已平仓但交易所成交 pnl=0 时，按均价把已实现补回周期和账本。"""
    rows = (
        await session.execute(
            select(Fill, Order, StrategyCycle)
            .join(Order, Fill.order_id == Order.id)
            .join(StrategyCycle, Order.cycle_id == StrategyCycle.id)
        )
    ).all()
    by_cycle: dict[str, dict[str, object]] = {}
    for fill, order, cycle in rows:
        bucket = by_cycle.setdefault(cycle.id, {"cycle": cycle, "opens": [], "closes": []})
        opens = bucket["opens"]
        closes = bucket["closes"]
        assert isinstance(opens, list) and isinstance(closes, list)
        if order.action in {"OPEN", "DCA"}:
            opens.append(fill)
        elif order.action in {"CLOSE", "TP"}:
            closes.append(fill)
    changed = 0
    touched: set[str] = set()
    inst_cache: dict[str, InstrumentMetadata | None] = {}
    for bucket in by_cycle.values():
        cycle = bucket["cycle"]
        assert isinstance(cycle, StrategyCycle)
        closes = bucket["closes"]
        opens = bucket["opens"]
        assert isinstance(closes, list) and isinstance(opens, list)
        if not closes:
            continue
        avg = D(str(cycle.average_price or "0")) if cycle.average_price is not None else ZERO
        if avg <= ZERO:
            avg = _average_from_open_fills(opens)
        if avg <= ZERO:
            continue
        if cycle.inst_id not in inst_cache:
            inst_cache[cycle.inst_id] = await session.get(InstrumentMetadata, cycle.inst_id)
        inst = inst_cache[cycle.inst_id]
        computed = ZERO
        for fill in closes:
            assert isinstance(fill, Fill)
            sz = D(str(fill.size or "0"))
            px = D(str(fill.price or "0"))
            piece = _close_pnl_from_average(cycle, px, sz, inst, average=avg)
            computed += piece
            if D(str(fill.realized_pnl or "0")) == ZERO and piece != ZERO:
                fill.realized_pnl = piece
        old = D(str(cycle.realized_pnl or "0"))
        if old == computed:
            continue
        cycle.realized_pnl = computed
        ledger = await session.get(StrategyLedger, cycle.ledger_id)
        if ledger is not None:
            ledger.realized_pnl = D(str(ledger.realized_pnl or "0")) + (computed - old)
            touched.add(ledger.id)
        changed += 1
    for ledger_id in touched:
        ledger = await session.get(StrategyLedger, ledger_id)
        if ledger is not None:
            _recompute_ledger_equity(ledger)
    return changed


async def reduce_open_longs(
    session: AsyncSession,
    inst_id: str,
    qty: Decimal,
    price: Decimal,
    reason: str = FORCED_CLOSE,
) -> Decimal:
    """兼容旧调用：只扣减本地多仓。"""
    return await reduce_open_positions(
        session, inst_id, qty, price, reason=reason, sides={"long"}
    )


async def reduce_open_positions(
    session: AsyncSession,
    inst_id: str,
    qty: Decimal,
    price: Decimal,
    reason: str = FORCED_CLOSE,
    sides: set[str] | None = None,
    *,
    mgn_mode: str | None = None,
    fill_time: datetime | None = None,
) -> Decimal:
    """交易所强平/无订单号成交：按开仓时间从旧到新扣减本地仓位。"""
    remaining = D(str(qty))
    if remaining <= ZERO:
        return remaining
    allowed = sides or {"long", "short"}
    cycles = (
        await session.scalars(
            select(StrategyCycle)
            .where(
                StrategyCycle.inst_id == inst_id,
                StrategyCycle.status.notin_([CycleStatus.CLOSED.value]),
            )
            .order_by(StrategyCycle.started_at.asc())
        )
    ).all()
    if mgn_mode in {"isolated", "cross"}:
        modes = await margin_modes_for_cycles(session, list(cycles))
        cycles = [c for c in cycles if modes.get(c.id) == mgn_mode]
    inst = await session.get(InstrumentMetadata, inst_id)
    ct_val = D(inst.ct_val or "1") if inst is not None else D("1")
    ct_mult = D(inst.ct_mult or "1") if inst is not None else D("1")
    for cycle in cycles:
        if remaining <= ZERO:
            break
        if trade_side(cycle.direction) not in allowed:
            continue
        if fill_time is not None and await _cycle_opened_after(session, cycle, fill_time):
            continue
        remaining = await _reduce_cycle(session, cycle, remaining, price, ct_val * ct_mult, reason)
    return _snap_position_qty(remaining, inst)


async def _cycle_opened_after(
    session: AsyncSession,
    cycle: StrategyCycle,
    fill_time: datetime,
) -> bool:
    """历史 close-position 成交不得打到该笔成交之后才开出来的新周期。"""
    fill_at = _aware(fill_time)
    if fill_at is None:
        return False
    orders = (
        await session.scalars(
            select(Order).where(
                Order.cycle_id == cycle.id,
                Order.action.in_(["OPEN", "DCA"]),
            )
        )
    ).all()
    order_ids = [order.id for order in orders]
    fill_times: list[datetime] = []
    if order_ids:
        fill_times = [
            ts
            for ts in (
                _aware(row)
                for row in (
                    await session.scalars(
                        select(Fill.fill_time).where(Fill.order_id.in_(order_ids))
                    )
                ).all()
            )
            if ts is not None
        ]
    created_times = [_aware(order.created_at) for order in orders]
    started = _aware(cycle.started_at)
    # 优先用真实开仓成交时间；没有成交时才退回订单/周期时间。
    candidates = fill_times or [ts for ts in created_times + [started] if ts is not None]
    if not candidates:
        return False
    return min(candidates) > fill_at


async def has_recent_local_entry(
    session: AsyncSession,
    inst_id: str,
    pos_side: str,
    mgn_mode: str,
    *,
    now: datetime | None = None,
    any_margin_mode: bool = False,
) -> bool:
    """刚提交的开仓单：对账不得当成无主仓市价平掉。"""
    now_at = _aware(now) or datetime.now(timezone.utc)
    cutoff = now_at - timedelta(seconds=RECENT_ENTRY_SECONDS)
    orders = (
        await session.scalars(
            select(Order).where(
                Order.inst_id == inst_id,
                Order.action.in_(["OPEN", "DCA"]),
                Order.status.notin_(["CANCELED", "REJECTED", "EXPIRED"]),
            )
        )
    ).all()
    wanted_side = str(pos_side or "long").lower()
    wanted_mode = str(mgn_mode or "isolated").strip().lower() or "isolated"
    for order in orders:
        created = _aware(order.created_at)
        if created is None or created < cutoff:
            continue
        if str(order.position_side or "long").lower() != wanted_side:
            continue
        if not order.cycle_id or any_margin_mode:
            return True
        cycle = await session.get(StrategyCycle, order.cycle_id)
        if cycle is None:
            return True
        ledger = await session.get(StrategyLedger, cycle.ledger_id) if cycle.ledger_id else None
        mode = ledger_margin_mode(
            ledger.name if ledger is not None else None,
            cycle.config_snapshot_json,
        )
        if mode == wanted_mode:
            return True
    return False


def position_open_age_seconds(pos: dict, *, now: datetime | None = None) -> float | None:
    raw = pos.get("cTime") or pos.get("uTime") or ""
    try:
        ms = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    opened = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    now_at = _aware(now) or datetime.now(timezone.utc)
    return (now_at - opened).total_seconds()


def should_skip_unknown_flatten(
    *,
    inst_id: str,
    local_qty: Decimal,
    has_cycles: bool,
    recent_entry: bool,
    universe: list[str] | set[str] | None,
    position_age_seconds: float | None,
    protect_age_seconds: float = FRESH_POSITION_SECONDS,
) -> str | None:
    """自动市价平无主仓之前的保护：返回跳过原因，None 才允许 flatten。"""
    if D(str(local_qty or "0")) > ZERO:
        return "local_qty"
    if has_cycles:
        return "active_cycles"
    if recent_entry:
        return "recent_entry"
    if inst_id in set(universe or []):
        return "strategy_universe"
    if position_age_seconds is not None and position_age_seconds < protect_age_seconds:
        return "fresh_position"
    return None


def resolve_trim_price(mark_price: Decimal, fallbacks: list[Decimal | None]) -> Decimal:
    """对账平仓禁止用 0 价，否则会把整笔名义金额记成亏损。"""
    mark = D(str(mark_price or "0"))
    if mark > ZERO:
        return mark
    for raw in fallbacks:
        if raw is None:
            continue
        px = D(str(raw))
        if px > ZERO:
            return px
    return ZERO


async def _last_fill_price(session: AsyncSession, inst_id: str) -> Decimal | None:
    row = await session.scalar(
        select(Fill.price).where(Fill.inst_id == inst_id).order_by(Fill.fill_time.desc())
    )
    if row is None:
        return None
    px = D(str(row))
    return px if px > ZERO else None


def ledger_margin_mode(ledger_name: str | None, snap: dict | None = None) -> str:
    """逐仓 / 混合在同一账户上是两套仓，对账必须按 tdMode 分开。"""
    if isinstance(snap, dict):
        mode = str(snap.get("margin_mode") or "").strip().lower()
        if mode in {"isolated", "cross"}:
            return mode
    name = (ledger_name or "").strip().lower()
    if name.endswith("_cross"):
        return "cross"
    return "isolated"


async def margin_modes_for_cycles(
    session: AsyncSession, cycles: list[StrategyCycle]
) -> dict[str, str]:
    ids = {cycle.ledger_id for cycle in cycles}
    names: dict[str, str] = {}
    if ids:
        rows = (
            await session.scalars(select(StrategyLedger).where(StrategyLedger.id.in_(ids)))
        ).all()
        names = {row.id: row.name for row in rows}
    return {
        cycle.id: ledger_margin_mode(names.get(cycle.ledger_id), cycle.config_snapshot_json)
        for cycle in cycles
    }


async def trim_to_exchange_qty(
    session: AsyncSession,
    inst_id: str,
    exchange_qty: Decimal,
    mark_price: Decimal,
    *,
    pos_side: str | None = None,
    mgn_mode: str | None = None,
) -> None:
    cycles = (
        await session.scalars(
            select(StrategyCycle).where(
                StrategyCycle.inst_id == inst_id,
                StrategyCycle.status.notin_([CycleStatus.CLOSED.value]),
            )
        )
    ).all()
    if pos_side is not None:
        cycles = [c for c in cycles if trade_side(c.direction) == pos_side]
    if mgn_mode is not None:
        modes = await margin_modes_for_cycles(session, cycles)
        cycles = [c for c in cycles if modes.get(c.id) == mgn_mode]
    local = sum((D(str(c.position_contracts or "0")) for c in cycles), ZERO)
    extra = local - D(str(exchange_qty or "0"))
    if extra <= ZERO:
        return
    price = resolve_trim_price(
        D(str(mark_price or "0")),
        [await _last_fill_price(session, inst_id)]
        + [D(str(c.average_price)) if c.average_price is not None else None for c in cycles]
        + [D(str(c.anchor_price)) if c.anchor_price is not None else None for c in cycles],
    )
    if price <= ZERO:
        return
    await reduce_open_positions(
        session,
        inst_id,
        extra,
        price,
        reason="reconcile_qty",
        sides={pos_side} if pos_side else None,
    )


async def sync_open_order_to_cycle(session: AsyncSession, order: Order) -> bool:
    """订单已成交但 fill 未入账时，从订单回报恢复 wave level 与 cycle 仓位。"""
    if not order.cycle_id or order.action not in {"OPEN", "DCA"}:
        return False
    filled = D(str(order.filled_sz or "0"))
    if filled <= ZERO:
        return False
    cycle = await session.get(StrategyCycle, order.cycle_id)
    if cycle is None:
        return False
    px = D(str(order.avg_px or "0"))
    fill_qty, fill_avg = await _fill_size_and_avg(session, order.id)
    if fill_qty > ZERO:
        filled = fill_qty
        if fill_avg > ZERO:
            px = fill_avg
    if px <= ZERO:
        # 没有真实成交价就不要用信号目标价冒充均价，否则浮动盈亏会系统性算错。
        return False
    if order.level_id:
        level = await session.get(WaveLevel, order.level_id)
        if level is not None:
            level.filled_contracts = filled
            level.fill_avg_price = px
            level.trigger_price = px
            level.status = "FILLED"
            if level.filled_at is None:
                level.filled_at = datetime.now(timezone.utc)
    await _rebuild_cycle_position(session, cycle)
    if D(str(cycle.position_contracts)) > ZERO:
        cycle.status = CycleStatus.OPEN.value
        cycle.closed_at = None
        return True
    return False


async def rebuild_cycle_from_open_orders(session: AsyncSession, cycle: StrategyCycle) -> bool:
    """从已成交开仓单恢复本地仓位，避免 WATCHING + pos=0 与交易所脱节。

    已关闭、或已经有平仓成交的周期禁止恢复：对账若先入账平仓再按开仓单加回，
    下一步就会把多出来的仓位 trim 成 reconcile_qty，把真实平仓盈亏覆盖掉。
    """
    if cycle.status == CycleStatus.CLOSED.value:
        return False
    close_filled = await _cycle_close_filled_qty(session, cycle.id)
    if close_filled > ZERO:
        open_filled = await _cycle_open_filled_qty(session, cycle.id)
        booked_close = await _cycle_close_booked_qty(session, cycle.id)
        inst = await session.get(InstrumentMetadata, cycle.inst_id)
        local = _snap_position_qty(D(str(cycle.position_contracts or "0")), inst)
        covered = (
            (open_filled > ZERO and booked_close + MIN_POSITION_EPSILON >= open_filled)
            or (local > ZERO and booked_close + MIN_POSITION_EPSILON >= local and close_filled >= local)
        )
        if close_filled >= open_filled and local <= ZERO:
            covered = True
        if covered:
            cycle.position_contracts = ZERO
            cycle.status = CycleStatus.CLOSED.value
            if not cycle.close_reason:
                cycle.close_reason = "take_profit"
            if cycle.closed_at is None:
                cycle.closed_at = datetime.now(timezone.utc)
        return False
    orders = (
        await session.scalars(
            select(Order)
            .where(
                Order.cycle_id == cycle.id,
                Order.action.in_(["OPEN", "DCA"]),
                Order.status.in_(["FILLED", "PARTIALLY_FILLED"]),
            )
            .order_by(Order.created_at.asc())
        )
    ).all()
    if not orders:
        return False
    changed = False
    for order in orders:
        zero_fills = (
            await session.scalars(select(Fill).where(Fill.order_id == order.id).order_by(Fill.fill_time.asc()))
        ).all()
        for fill in zero_fills:
            if await _repair_zero_size_fill(session, fill, order):
                changed = True
        if await sync_open_order_to_cycle(session, order):
            changed = True
    return changed


async def _cycle_open_filled_qty(session: AsyncSession, cycle_id: str) -> Decimal:
    orders = (
        await session.scalars(
            select(Order).where(
                Order.cycle_id == cycle_id,
                Order.action.in_(["OPEN", "DCA"]),
            )
        )
    ).all()
    return sum((D(str(o.filled_sz or "0")) for o in orders), ZERO)


async def _cycle_close_filled_qty(session: AsyncSession, cycle_id: str) -> Decimal:
    orders = (
        await session.scalars(
            select(Order).where(
                Order.cycle_id == cycle_id,
                Order.action.in_(["CLOSE", "TP"]),
            )
        )
    ).all()
    return sum((D(str(o.filled_sz or "0")) for o in orders), ZERO)


async def _cycle_close_booked_qty(session: AsyncSession, cycle_id: str) -> Decimal:
    orders = (
        await session.scalars(
            select(Order).where(
                Order.cycle_id == cycle_id,
                Order.action.in_(["CLOSE", "TP"]),
            )
        )
    ).all()
    ids = [order.id for order in orders]
    if not ids:
        return ZERO
    fills = (await session.scalars(select(Fill).where(Fill.order_id.in_(ids)))).all()
    return sum((D(str(f.size or "0")) for f in fills), ZERO)


async def _inflight_close_qty(
    session: AsyncSession,
    inst_id: str,
    pos_side: str,
) -> Decimal:
    """已提交但还未把本地仓减完的平仓量。这些仓位交易所可能已经是 0。

    含本地已标 FILLED、但成交回报尚未扣减仓位的平仓单：否则对账会提前
    reconcile_qty 估盈亏，把真实止损/止盈 PnL 盖掉。
    """
    cycles = (
        await session.scalars(
            select(StrategyCycle).where(
                StrategyCycle.inst_id == inst_id,
                StrategyCycle.status.notin_([CycleStatus.CLOSED.value]),
            )
        )
    ).all()
    open_by_id = {
        c.id: D(str(c.position_contracts or "0"))
        for c in cycles
        if trade_side(c.direction) == pos_side
    }
    ids = list(open_by_id)
    if not ids:
        return ZERO
    orders = (
        await session.scalars(
            select(Order).where(
                Order.cycle_id.in_(ids),
                Order.action.in_(["CLOSE", "TP"]),
                Order.status.in_(
                    [
                        "CREATED",
                        "SUBMITTED",
                        "LIVE",
                        "PARTIALLY_FILLED",
                        "FILLED",
                    ]
                ),
            )
        )
    ).all()
    total = ZERO
    for order in orders:
        cycle_pos = open_by_id.get(str(order.cycle_id) or "", ZERO)
        if cycle_pos <= ZERO and order.status == "FILLED":
            continue
        target = D(str(order.target_sz or "0"))
        filled = D(str(order.filled_sz or "0"))
        if order.status == "FILLED":
            # 已成交但本地仓未扣完：整笔仍视为 in-flight，阻止错误 trim。
            remaining = filled if filled > ZERO else target
            remaining = min(remaining, cycle_pos) if cycle_pos > ZERO else remaining
        else:
            remaining = (target - filled) if target > ZERO else ZERO
            if remaining <= ZERO:
                remaining = filled if target <= ZERO else ZERO
        total += max(remaining, ZERO)
    return total


async def apply_close_order_from_exchange(
    session: AsyncSession,
    order: Order,
    remote: dict,
) -> bool:
    """成交列表缺平仓 fill 时，用 get_order 快照入账（OKX 模拟盘常见）。"""
    if order.action not in {"CLOSE", "TP"} or not order.cycle_id:
        return False
    state = map_okx_state(str(remote.get("state") or ""))
    acc = D(remote.get("accFillSz") or "0")
    if acc <= ZERO and state == "FILLED":
        acc = D(remote.get("sz") or order.target_sz or "0")
    if remote.get("ordId"):
        order.exchange_order_id = str(remote.get("ordId"))
    if state:
        order.status = state
    if acc > ZERO:
        order.filled_sz = acc
    if remote.get("avgPx"):
        order.avg_px = D(remote["avgPx"])
    order.raw_response_json = remote
    if acc <= ZERO or state not in {"FILLED", "PARTIALLY_FILLED"}:
        return False

    # 同一订单若已有真实 fill 覆盖成交量，不再用订单快照重复记账。
    prior = (
        await session.scalars(select(Fill).where(Fill.order_id == order.id))
    ).all()
    prior_sz = sum((D(str(f.size or "0")) for f in prior), ZERO)
    if prior_sz + MIN_POSITION_EPSILON >= acc:
        return False
    cycle = await session.get(StrategyCycle, order.cycle_id)
    if cycle is None:
        return False
    # 仓位已平：说明手工修复或真实 fill 已入账，跳过快照。
    if D(str(cycle.position_contracts or "0")) <= ZERO:
        return False

    px = D(remote.get("avgPx") or remote.get("fillPx") or order.avg_px or "0")
    if px <= ZERO:
        return False
    # 固定用 ORDCLOSE 前缀，避免用单个 tradeId 占住真实成交 id 后，其余分笔 fill 仍继续加盈亏。
    fill_id = f"ORDCLOSE-{order.client_order_id}"
    existing = await session.scalar(select(Fill).where(Fill.fill_id == fill_id))
    if existing is not None:
        return False
    fill = Fill(
        fill_id=fill_id,
        order_id=order.id,
        exchange_order_id=order.exchange_order_id,
        client_order_id=order.client_order_id,
        inst_id=order.inst_id,
        side=str(order.side or remote.get("side") or "").lower(),
        position_side=str(order.position_side or remote.get("posSide") or "long").lower(),
        price=px,
        size=acc - prior_sz if prior_sz > ZERO else acc,
        fee=abs(D(remote.get("fee") or "0")),
        fee_currency=str(remote.get("feeCcy") or "USDT"),
        realized_pnl=D(remote.get("pnl") or remote.get("fillPnl") or "0"),
        fill_time=parse_fill_time(remote.get("uTime") or remote.get("fillTime") or remote.get("cTime")),
        raw_response_json={"source": "exchange_order_snapshot", "order": remote},
    )
    if fill.size <= ZERO:
        return False
    # 若订单快照是整笔累计费/盈亏，且已有部分 fill，只在首次快照入账时用全额。
    if prior_sz > ZERO:
        fill.fee = ZERO
        fill.realized_pnl = ZERO
    session.add(fill)
    await _touch_cycle(session, order, fill)
    cycle = await session.get(StrategyCycle, order.cycle_id)
    if cycle is not None and D(str(cycle.position_contracts or "0")) <= ZERO:
        levels = (
            await session.scalars(
                select(WaveLevel).where(
                    WaveLevel.cycle_id == cycle.id,
                    WaveLevel.status == "FILLED",
                )
            )
        ).all()
        for level in levels:
            level.status = "CLOSED"
            level.filled_contracts = ZERO
        if not cycle.close_reason:
            cycle.close_reason = "take_profit"
    return True


async def sync_close_orders_from_exchange(session: AsyncSession, client: object) -> int:
    """轮询未完成入账的平仓单，用交易所订单快照补记账。"""
    get_order = getattr(client, "get_order", None)
    if get_order is None:
        return 0
    orders = (
        await session.scalars(
            select(Order).where(
                Order.action.in_(["CLOSE", "TP"]),
                Order.status.in_(
                    [
                        "SUBMITTING",
                        "SUBMITTED",
                        "LIVE",
                        "PARTIALLY_FILLED",
                        "FILLED",
                        "UNKNOWN",
                    ]
                ),
            )
        )
    ).all()
    applied = 0
    for order in orders:
        if not order.cycle_id:
            continue
        cycle = await session.get(StrategyCycle, order.cycle_id)
        if cycle is None:
            continue
        # 已关且仓位为 0：无需再拉。
        if (
            cycle.status == CycleStatus.CLOSED.value
            and D(str(cycle.position_contracts or "0")) <= ZERO
        ):
            continue
        # FILLED 但仓位仍在 / 或仍在途：需要快照。
        needs = D(str(cycle.position_contracts or "0")) > ZERO or order.status != "FILLED"
        if not needs:
            continue
        try:
            remote = await get_order(
                order.inst_id,
                ord_id=order.exchange_order_id,
                cl_ord_id=order.client_order_id,
            )
        except Exception:
            continue
        if not remote:
            continue
        if await apply_close_order_from_exchange(session, order, remote):
            applied += 1
    return applied


async def _adopt_gap_to_cycles(
    session: AsyncSession,
    cycles: list[StrategyCycle],
    gap: Decimal,
    mark_px: Decimal,
) -> bool:
    if gap <= ZERO or not cycles:
        return False
    weights: list[tuple[StrategyCycle, Decimal]] = []
    for cycle in cycles:
        orders = (
            await session.scalars(
                select(Order).where(
                    Order.cycle_id == cycle.id,
                    Order.action.in_(["OPEN", "DCA"]),
                    Order.status.in_(["FILLED", "PARTIALLY_FILLED"]),
                )
            )
        ).all()
        w = sum(D(str(o.filled_sz or "0")) for o in orders)
        if w > ZERO:
            weights.append((cycle, w))
    if not weights:
        return False
    total_w = sum(w for _, w in weights)
    px = resolve_trim_price(
        D(str(mark_px or "0")),
        [D(str(c.average_price)) if c.average_price is not None else None for c, _ in weights]
        + [D(str(c.anchor_price)) if c.anchor_price is not None else None for c, _ in weights],
    )
    if px <= ZERO:
        return False
    remaining = gap
    for i, (cycle, w) in enumerate(weights):
        share = gap * w / total_w if total_w > ZERO else gap / len(weights)
        if i == len(weights) - 1:
            share = remaining
        remaining -= share
        if share <= ZERO:
            continue
        level = await session.scalar(
            select(WaveLevel)
            .where(WaveLevel.cycle_id == cycle.id, WaveLevel.level_number == 1)
        )
        if level is None:
            continue
        level.filled_contracts = D(str(level.filled_contracts or "0")) + share
        level.fill_avg_price = px
        level.trigger_price = px
        level.status = "FILLED"
        if level.filled_at is None:
            level.filled_at = datetime.now(timezone.utc)
        await _rebuild_cycle_position(session, cycle)
        cycle.status = CycleStatus.OPEN.value
        cycle.closed_at = None
    return True


async def align_positions_with_exchange(
    session: AsyncSession,
    positions: list[dict],
    active_cycles: list[StrategyCycle],
) -> None:
    """按 (instId, posSide) 对齐本地仓位与交易所，多空分开统计。"""
    ex_map: dict[tuple[str, str, str], dict[str, Decimal]] = {}
    for pos in positions:
        qty = D(pos.get("pos") or "0")
        if qty == ZERO:
            continue
        inst_id = str(pos.get("instId") or "")
        pos_side = str(pos.get("posSide") or "long")
        mgn_mode = str(pos.get("mgnMode") or "isolated").strip().lower() or "isolated"
        ex_map[(inst_id, pos_side, mgn_mode)] = {
            "qty": qty,
            "mark": D(pos.get("markPx") or pos.get("avgPx") or "0"),
        }

    modes = await margin_modes_for_cycles(session, active_cycles)
    by_key: dict[tuple[str, str, str], list[StrategyCycle]] = {}
    for cycle in active_cycles:
        key = (
            cycle.inst_id,
            trade_side(cycle.direction),
            modes.get(cycle.id, "isolated"),
        )
        by_key.setdefault(key, []).append(cycle)

    all_keys = set(ex_map.keys()) | set(by_key.keys())
    for key in all_keys:
        inst_id, pos_side, mgn_mode = key
        cycles = [c for c in by_key.get(key, []) if c.status != CycleStatus.CLOSED.value]
        if not cycles:
            continue
        for cycle in cycles:
            await rebuild_cycle_from_open_orders(session, cycle)
        cycles = [c for c in cycles if c.status != CycleStatus.CLOSED.value]
        if not cycles:
            continue
        local = sum(D(str(c.position_contracts or "0")) for c in cycles)
        ex_data = ex_map.get(key)
        ex_qty = ex_data["qty"] if ex_data else ZERO
        mark = ex_data["mark"] if ex_data else ZERO
        if local > ex_qty:
            extra = local - ex_qty
            inflight = await _inflight_close_qty(session, inst_id, pos_side)
            if inflight >= extra:
                continue
            # 交易所快照为空时，刚成交的开仓单经常还没出现在持仓里。
            # 这时 trim 成 reconcile_qty 会把活仓本地抹掉，下一步再被当成无主仓。
            if ex_qty <= ZERO and await has_recent_local_entry(
                session, inst_id, pos_side, mgn_mode, any_margin_mode=True
            ):
                continue
            await trim_to_exchange_qty(
                session, inst_id, ex_qty, mark, pos_side=pos_side, mgn_mode=mgn_mode
            )
        elif local < ex_qty and ex_data is not None:
            await _adopt_gap_to_cycles(session, cycles, ex_qty - local, mark)


async def _reduce_cycle(
    session: AsyncSession,
    cycle: StrategyCycle,
    qty: Decimal,
    price: Decimal,
    unit: Decimal,
    reason: str,
) -> Decimal:
    leftover = D(str(qty))
    inst = await session.get(InstrumentMetadata, cycle.inst_id)
    levels = (
        await session.scalars(
            select(WaveLevel)
            .where(WaveLevel.cycle_id == cycle.id, WaveLevel.status == "FILLED")
            .order_by(WaveLevel.level_number.asc())
        )
    ).all()
    closed_pnl = ZERO
    reduced = ZERO
    short = is_short(cycle.direction)
    for level in levels:
        if leftover <= ZERO:
            break
        have = D(str(level.filled_contracts or "0"))
        if have <= ZERO:
            continue
        take = min(have, leftover)
        avg = D(str(level.fill_avg_price or level.target_price or cycle.average_price or price))
        if short:
            closed_pnl += (avg - price) * take * unit
        else:
            closed_pnl += (price - avg) * take * unit
        level.filled_contracts = _snap_position_qty(have - take, inst)
        leftover = _snap_position_qty(leftover - take, inst)
        reduced = D(str(qty)) - leftover
        if D(str(level.filled_contracts)) <= ZERO:
            level.status = "CLOSED"
            level.filled_contracts = ZERO
    # 本地本来就没仓：不要误关 WATCHING / 误记强平封禁。
    if reduced <= ZERO:
        return leftover
    await _rebuild_cycle_position(session, cycle)
    cycle.realized_pnl = D(str(cycle.realized_pnl)) + closed_pnl
    ledger = await session.get(StrategyLedger, cycle.ledger_id)
    if ledger is not None:
        ledger.realized_pnl = D(str(ledger.realized_pnl)) + closed_pnl
    cycle.position_contracts = _snap_position_qty(D(str(cycle.position_contracts)), inst)
    if D(str(cycle.position_contracts)) <= ZERO:
        cycle.status = CycleStatus.CLOSED.value
        cycle.close_reason = keep_forced_close(cycle.close_reason, reason)
        cycle.closed_at = datetime.now(timezone.utc)
        cycle.position_contracts = ZERO
        if cycle.close_reason == FORCED_CLOSE:
            remember_forced_close(ledger, cycle.inst_id)
    return leftover


async def _rebuild_cycle_position(session: AsyncSession, cycle: StrategyCycle) -> None:
    levels = (
        await session.scalars(
            select(WaveLevel)
            .where(WaveLevel.cycle_id == cycle.id, WaveLevel.status == "FILLED")
            .order_by(WaveLevel.level_number.asc())
        )
    ).all()
    # 只校正均价，绝不按历史开仓成交回填 filled_contracts。
    # reduce 后同一 session 未 flush 时，SELECT status=FILLED 仍可能捞到已标 CLOSED
    # 的档位；若此时把 filled_contracts 写回开仓量，仓位「复活」，盈亏会被记两次。
    for level in levels:
        if str(level.status or "") == "CLOSED":
            continue
        order = await session.scalar(
            select(Order).where(
                Order.level_id == level.id,
                Order.action.in_(["OPEN", "DCA"]),
                Order.status.in_(["FILLED", "PARTIALLY_FILLED"]),
            )
        )
        if order is None:
            continue
        fill_qty, fill_avg = await _fill_size_and_avg(session, order.id)
        if fill_qty > ZERO and fill_avg > ZERO:
            level.fill_avg_price = fill_avg
            if order.avg_px is None or D(str(order.avg_px or "0")) <= ZERO:
                order.avg_px = fill_avg
    total = ZERO
    weighted = ZERO
    max_lv = 0
    for level in levels:
        if str(level.status or "") == "CLOSED":
            continue
        qty = D(str(level.filled_contracts or "0"))
        if qty <= ZERO:
            continue
        px = D(str(level.fill_avg_price or "0"))
        if px <= ZERO:
            # 没有真实成交均价时宁可不计入，也不要用 target_price 冒充。
            continue
        total += qty
        weighted += qty * px
        max_lv = max(max_lv, int(level.level_number))
    inst = await session.get(InstrumentMetadata, cycle.inst_id)
    total = _snap_position_qty(total, inst)
    cycle.position_contracts = total
    cycle.average_price = None if total <= ZERO else weighted / total
    cycle.current_level = max_lv


async def _touch_cycle(session: AsyncSession, order: Order, fill: Fill) -> None:
    if not order.cycle_id:
        return
    cycle = await session.get(StrategyCycle, order.cycle_id)
    if cycle is None:
        return
    if order.action in {"OPEN", "DCA"} and order.level_id:
        level = await session.get(WaveLevel, order.level_id)
        if level is not None:
            # 以该订单全部真实成交重建档位，避免 WS 先 sync 再用 fill 累加导致仓位翻倍、
            # 以及 fillIdxPx/信号价污染均价。
            fill_qty, fill_avg = await _fill_size_and_avg(session, order.id)
            if fill_qty > ZERO and fill_avg > ZERO:
                level.filled_contracts = fill_qty
                level.fill_avg_price = fill_avg
                level.trigger_price = fill_avg
                level.status = "FILLED"
                if level.filled_at is None:
                    level.filled_at = fill.fill_time or datetime.now(timezone.utc)
                if order.avg_px is None or D(str(order.avg_px or "0")) <= ZERO:
                    order.avg_px = fill_avg
            cycle.total_fee = D(str(cycle.total_fee)) + fill.fee
            await _rebuild_cycle_position(session, cycle)
            cycle.current_level = max(int(cycle.current_level or 0), int(level.level_number))
            if D(str(cycle.position_contracts)) > ZERO:
                cycle.status = CycleStatus.OPEN.value
            if order.status == "FILLED":
                level.status = "FILLED"
                level.filled_at = fill.fill_time or level.filled_at
    if order.action in {"CLOSE", "TP"}:
        prev = D(str(cycle.position_contracts or "0"))
        fill_sz = D(str(fill.size or "0"))
        take = min(prev, fill_sz)
        # 本地已经平完时再入账同一笔平仓 fill/快照，会把止损盈亏记两遍。
        if take <= ZERO or fill_sz <= ZERO:
            if prev <= ZERO:
                cycle.position_contracts = ZERO
                cycle.status = CycleStatus.CLOSED.value
                if order.status not in {"FAILED", "CANCELED"}:
                    target = D(str(order.target_sz or "0"))
                    filled = D(str(order.filled_sz or "0"))
                    if filled <= ZERO and fill_sz > ZERO:
                        order.filled_sz = fill_sz
                        filled = fill_sz
                    if target <= ZERO or filled >= target:
                        order.status = "FILLED"
                cycle.close_reason = _close_reason_for_order(order, cycle.close_reason)
                cycle.closed_at = cycle.closed_at or fill.fill_time
            return
        ratio = take / fill_sz
        booked_pnl = D(str(fill.realized_pnl or "0")) * ratio
        booked_fee = D(str(fill.fee or "0")) * ratio
        inst = await session.get(InstrumentMetadata, cycle.inst_id)
        if booked_pnl == ZERO:
            local = _close_pnl_from_average(cycle, fill.price, take, inst)
            if local != ZERO:
                booked_pnl = local
                if D(str(fill.realized_pnl or "0")) == ZERO:
                    fill.realized_pnl = (
                        local
                        if take == fill_sz
                        else _close_pnl_from_average(cycle, fill.price, fill_sz, inst)
                    )
        cycle.position_contracts = _snap_position_qty(prev - take, inst)
        cycle.realized_pnl = D(str(cycle.realized_pnl)) + booked_pnl
        cycle.total_fee = D(str(cycle.total_fee)) + booked_fee
        ledger = await session.get(StrategyLedger, cycle.ledger_id)
        if ledger is not None:
            ledger.realized_pnl = D(str(ledger.realized_pnl)) + booked_pnl
            ledger.total_fee = D(str(ledger.total_fee)) + booked_fee
            _recompute_ledger_equity(ledger)
        # 本地仓已经扣完就关周期。不要等订单状态变成 FILLED：Gate 快照经常缺
        # accFillSz，订单会停在 PARTIALLY_FILLED，后面 DCA 会把已平档位加回来。
        if D(str(cycle.position_contracts)) <= ZERO:
            cycle.position_contracts = ZERO
            cycle.status = CycleStatus.CLOSED.value
            cycle.close_reason = _close_reason_for_order(order, cycle.close_reason)
            cycle.closed_at = fill.fill_time
        else:
            cycle.status = CycleStatus.OPEN.value
            cycle.closed_at = None
