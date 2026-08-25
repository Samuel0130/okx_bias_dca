from __future__ import annotations

from app.config.loader import StrategyConfig
from app.core.decimal_utils import D, ZERO
from app.exchange.base import ExchangeClient
from app.exchange.errors import OkxApiError
from app.execution.bill_sync import sync_account_bills
from app.execution.fill_sync import ingest_fill, trim_to_exchange_qty
from app.execution.order_state import map_okx_state
from app.reconciliation.match import unknown_exchange_positions
from app.market.service import utcnow
from app.models.tables import (
    ControlState,
    InstrumentGuard,
    Order,
    Position,
    ReconciliationRun,
    StrategyCycle,
    StrategyEvent,
    SystemEvent,
)
from app.strategy.state_machine import CycleStatus
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class ReconciliationService:
    def __init__(self, client: ExchangeClient, config: StrategyConfig) -> None:
        self.client = client
        self.config = config

    async def run(self, session: AsyncSession, *, block_trading: bool = False) -> ReconciliationRun:
        run = ReconciliationRun(status="RUNNING", notes="startup")
        session.add(run)
        control = await _control(session)
        if block_trading:
            control.strategy_ready = False
        await session.flush()
        notes: list[str] = []
        unknown: list[str] = []
        try:
            if self.config.execution_phase != "demo_order":
                control.strategy_ready = True
                control.last_reconcile_at = utcnow()
                run.status = "SKIPPED_LOCAL"
                run.notes = "signal_only/paper 不调用私有接口，仅允许本地策略"
                run.finished_at = utcnow()
                await session.commit()
                return run

            await self._ensure_account_mode(session, notes)
            pending = await self.client.get_pending_orders("SWAP")
            positions = await self.client.get_positions("SWAP")
            fills = await self.client.get_fills("SWAP")
            local_orders = (await session.scalars(select(Order))).all()
            by_cl = {o.client_order_id: o for o in local_orders}
            by_ex = {o.exchange_order_id: o for o in local_orders if o.exchange_order_id}

            for remote in pending:
                cl = remote.get("clOrdId") or ""
                oid = remote.get("ordId") or ""
                order = by_cl.get(cl) or by_ex.get(oid)
                if order is None:
                    inst_id = str(remote.get("instId") or "")
                    notes.append(f"未知挂单 {oid} {inst_id}")
                    if inst_id and (oid or cl):
                        try:
                            await self.client.cancel_order(
                                inst_id,
                                ord_id=oid or None,
                                cl_ord_id=cl or None,
                            )
                            notes.append(f"已撤销未知挂单 {oid or cl}")
                        except OkxApiError as exc:
                            notes.append(f"撤销未知挂单失败 {oid or cl}: {exc.code} {exc.msg}")
                    continue
                order.status = map_okx_state(str(remote.get("state") or "live"))
                order.exchange_order_id = oid or order.exchange_order_id
                # 本地周期已关掉但仍挂在交易所：必须撤掉，否则会成交成无主仓
                cycle = None
                if order.cycle_id:
                    cycle = await session.get(StrategyCycle, order.cycle_id)
                if cycle is None or cycle.status == CycleStatus.CLOSED.value:
                    inst_id = str(remote.get("instId") or order.inst_id or "")
                    if inst_id and (oid or cl):
                        try:
                            await self.client.cancel_order(
                                inst_id,
                                ord_id=oid or None,
                                cl_ord_id=cl or None,
                            )
                            order.status = "CANCELED"
                            tag = oid or cl
                            notes.append(f"已撤销已关闭周期挂单 {tag}")
                            session.add(
                                StrategyEvent(
                                    event="stale_order_canceled",
                                    inst_id=inst_id,
                                    cycle_id=order.cycle_id,
                                    reason="对账发现已关闭周期仍有交易所挂单，已撤销",
                                    payload_json=remote,
                                )
                            )
                        except OkxApiError as exc:
                            notes.append(
                                f"撤销已关闭周期挂单失败 {oid or cl}: {exc.code} {exc.msg}"
                            )

            active_cycles = (
                await session.scalars(
                    select(StrategyCycle).where(StrategyCycle.status.notin_(["CLOSED"]))
                )
            ).all()
            known_inst = {c.inst_id for c in active_cycles}
            leftover_unknown: list[str] = []
            flattened: list[str] = []
            for pos in unknown_exchange_positions(positions, known_inst):
                inst_id = str(pos.get("instId") or "")
                pos_side = str(pos.get("posSide") or "long")
                mgn_mode = str(pos.get("mgnMode") or self.config.margin_mode)
                qty = D(pos.get("pos") or "0")
                existing_unrec = await session.scalar(
                    select(Position).where(Position.inst_id == inst_id, Position.recognized.is_(False))
                )
                if existing_unrec is None:
                    session.add(
                        Position(
                            cycle_id=None,
                            inst_id=inst_id,
                            position_side=pos_side,
                            contracts=qty,
                            avg_px=D(pos.get("avgPx") or "0"),
                            margin=D(pos.get("margin") or "0"),
                            notional=D(pos.get("notionalUsd") or "0"),
                            unrealized_pnl=D(pos.get("upl") or "0"),
                            recognized=False,
                        )
                    )
                else:
                    existing_unrec.contracts = qty
                try:
                    await self.client.close_position(inst_id, mgn_mode, pos_side)
                    flattened.append(inst_id)
                    notes.append(f"已市价平未知仓 {inst_id} {pos_side} {qty}")
                    session.add(
                        StrategyEvent(
                            event="unrecognized_position_flattened",
                            inst_id=inst_id,
                            reason="对账发现无主仓位，市价平掉避免继续亏损",
                            payload_json=pos,
                        )
                    )
                    guard = await session.get(InstrumentGuard, inst_id)
                    if guard is not None and "外部仓位" in (guard.reason or ""):
                        guard.halted = False
                        guard.reason = "未知仓已市价平掉"
                except OkxApiError as exc:
                    leftover_unknown.append(inst_id)
                    notes.append(f"平未知仓失败 {inst_id}: {exc.code} {exc.msg}")
                    guard = await session.get(InstrumentGuard, inst_id)
                    if guard is None:
                        session.add(
                            InstrumentGuard(
                                inst_id=inst_id,
                                halted=True,
                                reason="发现本地无法识别的外部仓位，平仓失败，已暂停该交易对",
                            )
                        )
                    else:
                        guard.halted = True
                        guard.reason = "发现本地无法识别的外部仓位，平仓失败，已暂停该交易对"
                    session.add(
                        StrategyEvent(
                            event="unrecognized_position",
                            inst_id=inst_id,
                            reason="未知仓位平仓失败，暂停该交易对",
                            payload_json={"pos": pos, "error": str(exc)},
                        )
                    )
            unknown = leftover_unknown

            for pos in positions:
                qty = D(pos.get("pos") or "0")
                if qty == ZERO:
                    continue
                inst_id = str(pos.get("instId") or "")
                if inst_id not in known_inst:
                    continue
                pos_side = str(pos.get("posSide") or "long")
                cycle = next(c for c in active_cycles if c.inst_id == inst_id)
                existing = await session.scalar(
                    select(Position).where(Position.cycle_id == cycle.id, Position.inst_id == inst_id)
                )
                if existing is None:
                    existing = Position(cycle_id=cycle.id, inst_id=inst_id, position_side=pos_side)
                    session.add(existing)
                existing.contracts = qty
                existing.avg_px = D(pos.get("avgPx") or "0")
                existing.margin = D(pos.get("margin") or "0")
                existing.notional = D(pos.get("notionalUsd") or "0")
                existing.unrealized_pnl = D(pos.get("upl") or "0")
                existing.recognized = True

            for fill in fills:
                await ingest_fill(session, fill)

            await sync_account_bills(session, self.client, force=True)

            okx_qty: dict[str, object] = {}
            marks: dict[str, object] = {}
            for pos in positions:
                inst_id = str(pos.get("instId") or "")
                if not inst_id:
                    continue
                q = abs(D(pos.get("pos") or "0"))
                okx_qty[inst_id] = D(str(okx_qty.get(inst_id) or "0")) + q
                marks[inst_id] = D(pos.get("markPx") or pos.get("avgPx") or "0")
            for inst_id in {c.inst_id for c in active_cycles}:
                mark = D(str(marks.get(inst_id) or "0"))
                if mark <= ZERO:
                    for cycle in active_cycles:
                        if cycle.inst_id != inst_id:
                            continue
                        if cycle.average_price is not None and D(str(cycle.average_price)) > ZERO:
                            mark = D(str(cycle.average_price))
                            break
                await trim_to_exchange_qty(
                    session,
                    inst_id,
                    D(str(okx_qty.get(inst_id) or "0")),
                    mark,
                )

            control.strategy_ready = True
            control.last_reconcile_at = utcnow()
            control.last_error = None if not unknown else "存在未识别外部仓位且平仓失败"
            run.status = "OK" if not unknown else "OK_WITH_HALTS"
            run.notes = "; ".join(notes + [f"halted={unknown}", f"flattened={flattened}"])
            run.payload_json = {
                "unknownPositions": unknown,
                "flattenedPositions": flattened,
                "pending": len(pending),
            }
            run.finished_at = utcnow()
            session.add(SystemEvent(event="reconciliation_done", payload_json=run.payload_json or {}))
            await session.commit()
            return run
        except Exception as exc:
            control.strategy_ready = False
            control.last_error = str(exc)
            run.status = "FAILED"
            run.notes = str(exc)
            run.finished_at = utcnow()
            await session.commit()
            raise

    async def _ensure_account_mode(self, session: AsyncSession, notes: list[str]) -> None:
        cfg = await self.client.get_account_config()
        pos_mode = cfg.get("posMode")
        if pos_mode != "long_short_mode" and self.config.position_mode == "long_short":
            try:
                await self.client.set_position_mode("long_short_mode")
                notes.append("已请求设置 long_short_mode")
            except OkxApiError as exc:
                notes.append(f"设置持仓模式返回: {exc.code} {exc.msg}")
            cfg = await self.client.get_account_config()
            if cfg.get("posMode") != "long_short_mode":
                raise RuntimeError(f"账户持仓模式校验失败 posMode={cfg.get('posMode')}，禁止下单")
        notes.append(f"posMode={cfg.get('posMode')}")


async def _control(session: AsyncSession) -> ControlState:
    row = await session.get(ControlState, "global")
    if row is None:
        row = ControlState(id="global", trading_env="demo")
        session.add(row)
        await session.flush()
    return row
