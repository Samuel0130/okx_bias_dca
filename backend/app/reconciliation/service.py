from __future__ import annotations

from app.config.loader import StrategyConfig
from app.core.decimal_utils import D, ZERO
from app.exchange.base import ExchangeClient
from app.exchange.errors import OkxApiError
from app.execution.bill_sync import sync_account_bills
from app.execution.fill_sync import (
    align_positions_with_exchange,
    has_recent_local_entry,
    ingest_fill,
    margin_modes_for_cycles,
    position_open_age_seconds,
    rebuild_cycle_from_open_orders,
    should_skip_unknown_flatten,
    sync_close_orders_from_exchange,
)
from app.execution.order_state import map_okx_state
from app.market.service import utcnow
from app.models.tables import (
    ControlState,
    Order,
    Position,
    ReconciliationRun,
    StrategyCycle,
    StrategyEvent,
    SystemEvent,
)
from app.strategy.direction import trade_side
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

            # 市价单成交后会离开 pending，WS 成交又可能漏。对账时把 SUBMITTED 开仓单拉成交易所状态。
            for order in local_orders:
                if order.action not in {"OPEN", "DCA"}:
                    continue
                if str(order.status or "") not in {
                    "SUBMITTED",
                    "SUBMITTING",
                    "LIVE",
                    "UNKNOWN",
                    "PARTIALLY_FILLED",
                }:
                    continue
                try:
                    remote = await self.client.get_order(
                        order.inst_id,
                        ord_id=order.exchange_order_id or None,
                        cl_ord_id=order.client_order_id or None,
                    )
                except Exception as exc:
                    notes.append(f"开仓单快照失败 {order.client_order_id}: {exc}")
                    continue
                if not remote:
                    continue
                order.status = map_okx_state(str(remote.get("state") or order.status))
                order.exchange_order_id = remote.get("ordId") or order.exchange_order_id
                if remote.get("accFillSz") not in (None, ""):
                    order.filled_sz = D(remote["accFillSz"])
                if remote.get("avgPx") not in (None, ""):
                    order.avg_px = D(remote["avgPx"])

            # 先按开仓单恢复本地仓，只入账对得上本地订单的成交。
            # 历史/流浪 close-position 必须等无主仓判定之后再入账，否则会先把
            # 刚开的仓扣成 0，下一步再当成无主仓市价平掉。
            active_cycles = (
                await session.scalars(
                    select(StrategyCycle).where(StrategyCycle.status.notin_(["CLOSED"]))
                )
            ).all()
            for cycle in active_cycles:
                await rebuild_cycle_from_open_orders(session, cycle)

            for fill in fills:
                await ingest_fill(session, fill, matched_only=True)

            try:
                await sync_close_orders_from_exchange(session, self.client)
            except Exception as exc:
                notes.append(f"平仓订单快照同步失败: {exc}")

            try:
                positions = await self.client.get_positions("SWAP")
            except Exception as exc:
                notes.append(f"成交入账后刷新持仓失败，沿用对账开始时快照: {exc}")

            active_cycles = (
                await session.scalars(
                    select(StrategyCycle).where(StrategyCycle.status.notin_(["CLOSED"]))
                )
            ).all()
            for cycle in active_cycles:
                await rebuild_cycle_from_open_orders(session, cycle)
            active_cycles = [c for c in active_cycles if c.status != CycleStatus.CLOSED.value]
            await align_positions_with_exchange(session, positions, active_cycles)

            modes = await margin_modes_for_cycles(session, active_cycles)
            by_key: dict[tuple[str, str, str], list[StrategyCycle]] = {}
            for cycle in active_cycles:
                key = (
                    cycle.inst_id,
                    trade_side(cycle.direction),
                    modes.get(cycle.id, "isolated"),
                )
                by_key.setdefault(key, []).append(cycle)

            leftover_unknown: list[str] = []
            flattened: list[str] = []
            universe = set(self.config.universe or [])
            for pos in positions:
                qty = D(pos.get("pos") or "0")
                if qty == ZERO:
                    continue
                inst_id = str(pos.get("instId") or "")
                pos_side = str(pos.get("posSide") or "long")
                mgn_mode = str(pos.get("mgnMode") or "isolated").strip().lower() or "isolated"
                key = (inst_id, pos_side, mgn_mode)
                cycles = by_key.get(key, [])
                local = sum(D(str(c.position_contracts or "0")) for c in cycles)
                recent = await has_recent_local_entry(
                    session, inst_id, pos_side, mgn_mode, any_margin_mode=True
                )
                skip = should_skip_unknown_flatten(
                    inst_id=inst_id,
                    local_qty=local,
                    has_cycles=bool(cycles),
                    recent_entry=recent,
                    universe=universe,
                    position_age_seconds=position_open_age_seconds(pos),
                )
                if skip:
                    notes.append(f"跳过无主仓 {inst_id} {pos_side} {mgn_mode} ({skip})")
                    continue
                # 不对账自动市价平。自动 close-position 会把正在跑的模拟仓打掉。
                notes.append(f"记录无主仓 {inst_id} {pos_side} {mgn_mode} {qty}（不对账市价平）")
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
                session.add(
                    StrategyEvent(
                        event="unrecognized_position",
                        inst_id=inst_id,
                        reason="对账发现无主仓位，仅记录，不对账市价平",
                        payload_json=pos,
                    )
                )
            unknown = leftover_unknown

            for fill in fills:
                await ingest_fill(session, fill)

            await sync_account_bills(session, self.client, force=True)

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
