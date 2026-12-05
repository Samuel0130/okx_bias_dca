from __future__ import annotations

import asyncio
from datetime import timezone
from decimal import Decimal
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.loader import StrategyConfig
from app.core.decimal_utils import D, ONE, ZERO, format_contract_sz
from app.core.retry import with_backoff
from app.exchange.base import ExchangeClient
from app.exchange.errors import OkxApiError, is_transient_okx_failure
from app.exchange.leverage import leverage_body
from app.execution.client_order_id import make_cl_ord_id
from app.execution.fill_sync import sync_open_order_to_cycle
from app.execution.guards import (
    QuoteGuard,
    can_submit_limit,
    can_submit_market,
    request_exp_time_ms,
)
from app.execution.order_state import DO_NOT_REPLACE, decide_place, map_okx_state
from app.market.service import utcnow
from app.models.tables import ControlState, InstrumentGuard, InstrumentMetadata, Order, StrategyCycle, WaveLevel
from app.strategy.direction import trade_side
from app.strategy.liquidation import keep_forced_close
from app.strategy.state_machine import CycleStatus


def _cycle_pos_side(cycle: StrategyCycle) -> str:
    return trade_side(getattr(cycle, "direction", None) or "long")


def _open_side(pos_side: str) -> str:
    return "sell" if pos_side == "short" else "buy"


def _close_side(pos_side: str) -> str:
    return "buy" if pos_side == "short" else "sell"


_CLOSE_RETRY_COOLDOWN_S = 3
_LOT_SIZE_SCODE = "51121"

_WORKING_ORDER_STATUSES = (
    "CREATED",
    "SUBMITTING",
    "SUBMITTED",
    "PARTIALLY_FILLED",
    "UNKNOWN",
    "LIVE",
    "CANCEL_PENDING",
)


class DemoExecutor:
    """幂等模拟盘执行器。API 成功只表示交易所接受请求，不代表成交。"""

    def __init__(self, client: ExchangeClient, config: StrategyConfig) -> None:
        self.client = client
        self.config = config
        self._tp_locks: dict[str, asyncio.Lock] = {}
        self._leverage_ok: set[str] = set()

    def _lock(self, cycle_id: str) -> asyncio.Lock:
        if cycle_id not in self._tp_locks:
            self._tp_locks[cycle_id] = asyncio.Lock()
        return self._tp_locks[cycle_id]

    async def _halt_unfillable(self, session: AsyncSession, cycle: StrategyCycle, reason: str) -> None:
        """硬拒单后停该交易对，并释放空周期占用的名额，避免每 2 秒重试。"""
        if is_transient_okx_failure(None, reason):
            # 防御：临时故障不应走到这里；若误入则只记事件、不 halt。
            await _event(
                session,
                "order_soft_fail",
                cycle.inst_id,
                cycle.id,
                reason,
                {"soft": True},
            )
            return
        guard = await session.get(InstrumentGuard, cycle.inst_id)
        if guard is None:
            session.add(InstrumentGuard(inst_id=cycle.inst_id, halted=True, reason=reason))
        else:
            guard.halted = True
            guard.reason = reason
        if D(str(cycle.position_contracts or "0")) > ZERO:
            return
        cycle.status = CycleStatus.CLOSED.value
        cycle.close_reason = "exchange_rejected"
        cycle.closed_at = utcnow()
        await _event(session, "cycle_abandoned", cycle.inst_id, cycle.id, "交易所拒单，关闭空周期并暂停该交易对", {})

    async def _abandon_empty_halted_cycle(
        self, session: AsyncSession, cycle: StrategyCycle, reason: str
    ) -> None:
        """永久停牌时关掉空周期，避免每轮价格回调都刷 order_blocked。"""
        if D(str(cycle.position_contracts or "0")) > ZERO:
            await _event(session, "order_blocked", cycle.inst_id, cycle.id, reason, {})
            return
        if cycle.status == CycleStatus.CLOSED.value:
            return
        cycle.status = CycleStatus.CLOSED.value
        cycle.close_reason = "exchange_rejected"
        cycle.closed_at = utcnow()
        await _event(
            session,
            "cycle_abandoned",
            cycle.inst_id,
            cycle.id,
            "交易对已暂停，关闭空周期避免重复重试",
            {"reason": reason},
        )

    async def cancel_entry_orders(self, session: AsyncSession, cycle: StrategyCycle) -> bool:
        """撤销该周期未成交的开仓/加仓挂单。

        返回 True 表示交易所上已无该周期敞口，可以安全关掉本地周期。
        若撤单时发现已经成交/部分成交，或撤完后仍 live，返回 False。
        """
        working = (
            await session.scalars(
                select(Order).where(
                    Order.cycle_id == cycle.id,
                    Order.action.in_(["OPEN", "DCA", "TP"]),
                    Order.status.in_(list(_WORKING_ORDER_STATUSES)),
                )
            )
        ).all()
        if not working:
            return True
        safe = True
        for order in working:
            if D(str(order.filled_sz or "0")) > ZERO:
                safe = False
            order.status = "CANCEL_PENDING"
            cancel_ok = False
            try:
                if order.exchange_order_id or order.client_order_id:
                    data = await self.client.cancel_order(
                        cycle.inst_id,
                        ord_id=order.exchange_order_id,
                        cl_ord_id=order.client_order_id,
                    )
                    row = data[0] if data else {}
                    # OKX：sCode=0 才算受理；缺省按成功兼容假客户端
                    if str(row.get("sCode", "0")) in {"0", ""}:
                        cancel_ok = True
                    else:
                        await _event(
                            session,
                            "entry_cancel_rejected",
                            cycle.inst_id,
                            cycle.id,
                            str(row.get("sMsg") or row.get("sCode") or "撤单被拒"),
                            {
                                "clOrdId": order.client_order_id,
                                "ordId": order.exchange_order_id,
                                "sCode": row.get("sCode"),
                            },
                        )
                else:
                    # 本地草稿从未送到交易所
                    order.status = "CANCELED"
                    continue
            except OkxApiError as exc:
                await _event(
                    session,
                    "entry_cancel_failed",
                    cycle.inst_id,
                    cycle.id,
                    str(exc),
                    {"clOrdId": order.client_order_id, "ordId": order.exchange_order_id},
                )
            remote = None
            try:
                remote = await self.client.get_order(
                    cycle.inst_id,
                    ord_id=order.exchange_order_id,
                    cl_ord_id=order.client_order_id,
                )
            except OkxApiError:
                remote = None
            if remote:
                _apply_remote(order, remote)
            elif cancel_ok:
                # 撤单受理后查不到单，按已撤销处理
                order.status = "CANCELED"
            else:
                # 撤单失败且查不到状态：不能假装没单
                safe = False
            if order.status in {"FILLED", "PARTIALLY_FILLED"} or D(str(order.filled_sz or "0")) > ZERO:
                await sync_open_order_to_cycle(session, order)
                safe = False
            # 仍挂在交易所上 = 不能空关本地周期
            if order.status in _WORKING_ORDER_STATUSES:
                safe = False
            await _event(
                session,
                "entry_order_canceled",
                cycle.inst_id,
                cycle.id,
                "本地放弃观察，同步撤销交易所挂单",
                {
                    "clOrdId": order.client_order_id,
                    "ordId": order.exchange_order_id,
                    "status": order.status,
                    "safe": safe,
                },
            )
        # 再扫一遍：任何仍在途的开仓单都禁止空关
        leftover = (
            await session.scalars(
                select(Order.id).where(
                    Order.cycle_id == cycle.id,
                    Order.action.in_(["OPEN", "DCA", "TP"]),
                    Order.status.in_(list(_WORKING_ORDER_STATUSES)),
                )
            )
        ).first()
        if leftover is not None:
            safe = False
        return safe

    async def has_working_entry_orders(self, session: AsyncSession, cycle: StrategyCycle) -> bool:
        row = (
            await session.scalars(
                select(Order.id).where(
                    Order.cycle_id == cycle.id,
                    Order.action.in_(["OPEN", "DCA", "TP"]),
                    Order.status.in_(list(_WORKING_ORDER_STATUSES)),
                )
            )
        ).first()
        return row is not None


    async def ensure_ready(self, session: AsyncSession) -> tuple[bool, str]:
        control = await session.get(ControlState, "global")
        if control is None or not control.strategy_ready:
            return False, "尚未完成对账，禁止下单"
        if bool(getattr(control, "flattening", False)):
            return False, "正在全平，禁止下单"
        if self.config.execution_phase == "demo_order" and not control.ws_connected:
            return False, "WebSocket 断线，暂停新增订单"
        if control.pause_all:
            return False, "策略已暂停"
        return True, "ok"

    async def ensure_leverage(self, inst_id: str, pos_side: str = "long") -> None:
        key = f"{inst_id}:{pos_side}"
        if key in self._leverage_ok:
            return
        body = leverage_body(
            inst_id,
            self.config.leverage,
            self.config.margin_mode,
            self.config.position_mode,
            pos_side,
        )
        await with_backoff(
            lambda: self.client.set_leverage(
                body["instId"],
                body["lever"],
                body["mgnMode"],
                body.get("posSide"),
            ),
            max_attempts=self.config.retry_max_attempts,
            initial_delay_ms=self.config.retry_initial_delay_ms,
            max_delay_ms=self.config.retry_max_delay_ms,
            jitter=self.config.retry_jitter,
        )
        info = await self.client.get_leverage_info(inst_id, self.config.margin_mode)
        matched = False
        for row in info:
            if str(row.get("lever")) == str(self.config.leverage):
                if not row.get("posSide") or row.get("posSide") in {pos_side, "net"}:
                    matched = True
                    break
        if not matched:
            raise RuntimeError(f"杠杆设置失败或未生效: {inst_id} posSide={pos_side}")
        self._leverage_ok.add(key)

    async def place_level(
        self,
        session: AsyncSession,
        cycle: StrategyCycle,
        level_number: int,
        contracts: Decimal,
        quote: QuoteGuard,
        action: str = "OPEN",
    ) -> Order | None:
        ready, reason = await self.ensure_ready(session)
        if not ready:
            await _event(session, "order_blocked", cycle.inst_id, cycle.id, reason, {})
            return None
        guard = await session.get(InstrumentGuard, cycle.inst_id)
        if guard and guard.halted:
            # 维护类临时错误曾被误写成永久停牌；发现后自动解除，允许重试。
            if is_transient_okx_failure(None, guard.reason or ""):
                guard.halted = False
                guard.reason = "已清除临时停牌（交易所维护/繁忙）"
            else:
                await self._abandon_empty_halted_cycle(session, cycle, guard.reason or "交易对已暂停")
                return None
        # 回踩价和 DCA 档位价都是预设价位，可以挂单吃 maker 费率。
        # 立即入场的第一档语义就是「马上成交」，仍然走市价。
        as_limit = (
            self.config.entry_order_type == "limit"
            and quote.trigger_price is not None
            and (level_number > 1 or self.config.entry_mode == "pullback_on_rank")
        )
        gate = can_submit_limit if as_limit else can_submit_market
        ok, why = gate(
            quote,
            max_quote_age_ms=self.config.max_quote_age_ms,
            max_slippage_pct=D(self.config.max_slippage_pct),
        )
        if not ok:
            await _event(session, "order_blocked", cycle.inst_id, cycle.id, why, {"level": level_number})
            return None
        level = await session.scalar(
            select(WaveLevel).where(
                WaveLevel.cycle_id == cycle.id,
                WaveLevel.level_number == level_number,
            )
        )
        if level is None or level.status == "FILLED":
            return None
        if level_number <= 1 and action == "DCA":
            await _event(
                session,
                "order_blocked",
                cycle.inst_id,
                cycle.id,
                "第一档只能由入榜开仓下单，禁止价格轮询再补一笔",
                {"level": level_number, "action": action},
            )
            return None
        live = await session.scalar(
            select(Order).where(
                Order.level_id == level.id,
                Order.status.in_(["SUBMITTING", "SUBMITTED", "PARTIALLY_FILLED", "FILLED", "UNKNOWN"]),
            )
        )
        if live is not None:
            await _event(
                session,
                "order_idempotent_skip",
                cycle.inst_id,
                cycle.id,
                "该档已有在途或成交订单，禁止再下一笔",
                {"level": level_number, "clOrdId": live.client_order_id, "status": live.status},
            )
            return live
        cl_ord_id = make_cl_ord_id(cycle.short_id, f"L{level_number:02d}", action, 1)
        existing = await session.scalar(select(Order).where(Order.client_order_id == cl_ord_id))
        remote = await self.client.get_order(cycle.inst_id, cl_ord_id=cl_ord_id)
        decision = decide_place(existing.status if existing else None, remote is not None)
        if decision == "skip_local":
            await _event(
                session,
                "order_idempotent_skip",
                cycle.inst_id,
                cycle.id,
                "本地已有同 clOrdId 订单，先查询状态，禁止盲目重复下单",
                {"clOrdId": cl_ord_id, "status": existing.status if existing else None},
            )
            if existing:
                await self._refresh_remote(session, existing)
            return existing
        if decision == "sync_remote":
            order = existing or _new_order(cycle, level, cl_ord_id, contracts, action)
            if existing is None:
                session.add(order)
            if remote:
                _apply_remote(order, remote)
            return order
        pos_side = _cycle_pos_side(cycle)
        try:
            await self.ensure_leverage(cycle.inst_id, pos_side)
        except OkxApiError as exc:
            await _event(session, "leverage_failed", cycle.inst_id, cycle.id, str(exc), {})
            # 51290 等临时维护可重试；59102 等永久失败才 halt。
            if exc.retryable or is_transient_okx_failure(exc.code, exc.msg):
                return None
            await self._halt_unfillable(session, cycle, str(exc))
            return None
        except Exception as exc:
            await _event(session, "leverage_failed", cycle.inst_id, cycle.id, str(exc), {})
            if is_transient_okx_failure(None, str(exc)):
                return None
            # 该币最高杠杆低于配置（如 ZAMA 59102），再试永远失败。
            # 必须 halt + 关掉空周期，否则 ERROR 占着开仓名额还不让同币再开。
            await self._halt_unfillable(session, cycle, str(exc))
            return None
        order = existing or _new_order(cycle, level, cl_ord_id, contracts, action)
        if existing is None:
            session.add(order)
        order.status = "SUBMITTING"
        body = {
            "instId": cycle.inst_id,
            "tdMode": self.config.margin_mode,
            "side": _open_side(pos_side),
            "posSide": pos_side,
            "ordType": self.config.order_type,
            "sz": _sz(contracts),
            "clOrdId": cl_ord_id,
            "expTime": request_exp_time_ms(self.config.request_expiry_ms),
        }
        if as_limit:
            # 挂在策略触发价上吃 maker 费率。触发价已按 tickSz 取整。
            body["ordType"] = "limit"
            body["px"] = str(quote.trigger_price)
        try:
            data = await with_backoff(
                lambda: self.client.place_order(body),
                max_attempts=1,
            )
        except TimeoutError:
            probed = await self.client.get_order(cycle.inst_id, cl_ord_id=cl_ord_id)
            if probed is None:
                order.status = "UNKNOWN"
                await _event(
                    session,
                    "order_timeout_unknown",
                    cycle.inst_id,
                    cycle.id,
                    "API 超时且查询不到订单，禁止盲目重试下单",
                    {"clOrdId": cl_ord_id},
                )
                return order
            _apply_remote(order, probed)
            return order
        except OkxApiError as exc:
            order.status = "REJECTED" if not exc.retryable else "FAILED"
            order.raw_response_json = exc.payload
            await _event(session, "order_rejected", cycle.inst_id, cycle.id, str(exc), {"clOrdId": cl_ord_id})
            if not exc.retryable:
                await self._halt_unfillable(session, cycle, str(exc))
            return order
        row = data[0] if data else {}
        if str(row.get("sCode", "0")) not in {"0", ""}:
            scode = str(row.get("sCode") or "")
            smsg = str(row.get("sMsg") or scode or "交易所拒单")
            order.raw_response_json = row
            if is_transient_okx_failure(scode, smsg):
                order.status = "FAILED"
                await _event(
                    session,
                    "order_rejected",
                    cycle.inst_id,
                    cycle.id,
                    smsg,
                    {"clOrdId": cl_ord_id, "sCode": scode, "soft": True},
                )
                return order
            order.status = "REJECTED"
            await self._halt_unfillable(session, cycle, smsg)
            return order
        order.exchange_order_id = row.get("ordId") or None
        order.status = "SUBMITTED"
        order.raw_response_json = row
        cycle.status = CycleStatus.ENTRY_PENDING.value if level_number == 1 else CycleStatus.DCA_PENDING.value
        await _event(
            session,
            "order_submitted",
            cycle.inst_id,
            cycle.id,
            "交易所已接受请求，尚未确认成交",
            {"clOrdId": cl_ord_id, "ordId": order.exchange_order_id},
        )
        return order

    async def _instrument_lot_sz(self, session: AsyncSession, inst_id: str) -> Decimal:
        inst = await session.get(InstrumentMetadata, inst_id)
        if inst is None or not inst.lot_sz:
            return ONE
        return D(inst.lot_sz)

    async def _throttle_close_retry(self, session: AsyncSession, cycle_id: str) -> Order | None:
        recent = await session.scalar(
            select(Order)
            .where(Order.cycle_id == cycle_id, Order.action == "CLOSE")
            .order_by(Order.updated_at.desc())
            .limit(1)
        )
        if recent is None or recent.status != "REJECTED":
            return None
        updated_at = recent.updated_at
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        age = (utcnow() - updated_at).total_seconds()
        if age < _CLOSE_RETRY_COOLDOWN_S:
            return recent
        return None

    async def _resolve_close_cl_ord_id(
        self, session: AsyncSession, cycle: StrategyCycle, tag: str
    ) -> tuple[str | None, Order | None]:
        reusable: tuple[str, Order] | None = None
        for attempt in range(1, 100):
            cl_ord_id = make_cl_ord_id(cycle.short_id, tag, "CLOSE", attempt)
            existing = await session.scalar(select(Order).where(Order.client_order_id == cl_ord_id))
            if existing is None:
                return cl_ord_id, None
            if existing.status in DO_NOT_REPLACE:
                return cl_ord_id, existing
            if reusable is None:
                reusable = (cl_ord_id, existing)
        if reusable is not None:
            return reusable
        return None, None

    async def _fallback_close_position(
        self,
        session: AsyncSession,
        cycle: StrategyCycle,
        order: Order,
        close_reason: str,
        *,
        why: str,
    ) -> Order:
        pos_side = _cycle_pos_side(cycle)
        try:
            data = await self.client.close_position(
                cycle.inst_id,
                self.config.margin_mode,
                pos_side,
            )
        except Exception as exc:
            await _event(
                session,
                "close_position_failed",
                cycle.inst_id,
                cycle.id,
                str(exc),
                {"action": "CLOSE", "close_reason": close_reason, "after": why},
            )
            return order
        order.raw_response_json = {"fallback": "close_position", "response": data}
        order.status = "SUBMITTED"
        cycle.status = CycleStatus.CLOSING.value
        cycle.close_reason = keep_forced_close(cycle.close_reason, close_reason)
        await _event(
            session,
            "close_position_submitted",
            cycle.inst_id,
            cycle.id,
            "市价平仓被拒后改用 close-position 接口",
            {"action": "CLOSE", "close_reason": close_reason, "after": why},
        )
        return order

    async def close_cycle(
        self,
        session: AsyncSession,
        cycle: StrategyCycle,
        contracts: Decimal,
        quote: QuoteGuard,
        close_reason: str = "take_profit",
    ) -> Order | None:
        ready, reason = await self.ensure_ready(session)
        if not ready:
            await _event(session, "order_blocked", cycle.inst_id, cycle.id, reason, {})
            return None
        if close_reason == "stop_loss":
            tag = "SL"
        elif close_reason == "trail_stop":
            tag = "TR"
        elif close_reason == "dropped_from_ranking":
            tag = "RK"
        elif close_reason == "time_stop":
            tag = "TS"
        elif close_reason == "max_hold":
            tag = "MH"
        elif close_reason == "bias_persist":
            tag = "BP"
        else:
            tag = "TP"
        throttled = await self._throttle_close_retry(session, cycle.id)
        if throttled is not None:
            return throttled
        cl_ord_id, existing = await self._resolve_close_cl_ord_id(session, cycle, tag)
        if cl_ord_id is None:
            await _event(
                session,
                "order_blocked",
                cycle.inst_id,
                cycle.id,
                "平仓 clOrdId 尝试次数耗尽",
                {"action": "CLOSE", "close_reason": close_reason},
            )
            return None
        if existing is not None and existing.status in DO_NOT_REPLACE:
            await self._refresh_remote(session, existing)
            return existing
        ok, why = can_submit_market(
            quote,
            max_quote_age_ms=self.config.max_quote_age_ms,
            max_slippage_pct=D(self.config.max_slippage_pct),
            # 市价止盈/止损：现价高于止盈价是有利偏离，不能按开仓滑点拦住。
            check_trigger_deviation=False,
        )
        if not ok:
            await _event(session, "order_blocked", cycle.inst_id, cycle.id, why, {"action": "CLOSE"})
            return None
        # 平仓前先撤掉未成交的开仓/加仓挂单，否则 DCA 继续成交会留下无主仓位。
        await self.cancel_entry_orders(session, cycle)
        if await self.has_working_entry_orders(session, cycle):
            await _event(
                session,
                "order_blocked",
                cycle.inst_id,
                cycle.id,
                "开仓/加仓挂单仍未撤销，推迟市价平仓，避免残留挂单成交",
                {"action": "CLOSE", "close_reason": close_reason},
            )
            return None
        live_qty = D(str(cycle.position_contracts or "0"))
        if live_qty > ZERO:
            contracts = live_qty
        if contracts <= ZERO:
            await _event(
                session,
                "order_blocked",
                cycle.inst_id,
                cycle.id,
                "本地仓位为 0，跳过平仓，等待成交同步",
                {"action": "CLOSE", "close_reason": close_reason},
            )
            return None
        lot_sz = await self._instrument_lot_sz(session, cycle.inst_id)
        contracts, sz_text = format_contract_sz(contracts, lot_sz)
        if contracts <= ZERO:
            await _event(
                session,
                "order_blocked",
                cycle.inst_id,
                cycle.id,
                f"取整后仓位低于 lotSz {lot_sz}，无法平仓",
                {"action": "CLOSE", "close_reason": close_reason},
            )
            return None
        pos_side = _cycle_pos_side(cycle)
        close_side = _close_side(pos_side)
        if existing is None:
            order = Order(
                cycle_id=cycle.id,
                inst_id=cycle.inst_id,
                client_order_id=cl_ord_id,
                side=close_side,
                position_side=pos_side,
                action="CLOSE",
                ord_type="market",
                target_sz=contracts,
                status="SUBMITTING",
            )
            session.add(order)
        else:
            order = existing
            order.side = close_side
            order.position_side = pos_side
            order.target_sz = contracts
            order.status = "SUBMITTING"
            order.raw_response_json = None
            order.exchange_order_id = None
        cycle.close_reason = keep_forced_close(cycle.close_reason, close_reason)
        body = {
            "instId": cycle.inst_id,
            "tdMode": self.config.margin_mode,
            "side": close_side,
            "posSide": pos_side,
            "ordType": "market",
            "sz": sz_text,
            "reduceOnly": True,
            "clOrdId": cl_ord_id,
            "expTime": request_exp_time_ms(self.config.request_expiry_ms),
        }
        try:
            data = await self.client.place_order(body)
        except TimeoutError:
            probed = await self.client.get_order(cycle.inst_id, cl_ord_id=cl_ord_id)
            if probed is None:
                order.status = "UNKNOWN"
                return order
            _apply_remote(order, probed)
            return order
        except OkxApiError as exc:
            order.status = "REJECTED" if not exc.retryable else "FAILED"
            order.raw_response_json = exc.payload
            await _event(
                session,
                "order_rejected",
                cycle.inst_id,
                cycle.id,
                str(exc),
                {"action": "CLOSE", "clOrdId": cl_ord_id, "close_reason": close_reason},
            )
            if _response_scode(exc.payload) == _LOT_SIZE_SCODE or not exc.retryable:
                return await self._fallback_close_position(
                    session, cycle, order, close_reason, why=str(exc)
                )
            return order
        row = data[0] if data else {}
        if str(row.get("sCode", "0")) not in {"0", ""}:
            order.status = "REJECTED"
            order.raw_response_json = row
            msg = str(row.get("sMsg") or row.get("sCode") or "交易所拒单")
            await _event(
                session,
                "order_rejected",
                cycle.inst_id,
                cycle.id,
                msg,
                {"action": "CLOSE", "clOrdId": cl_ord_id},
            )
            if str(row.get("sCode") or "") == _LOT_SIZE_SCODE:
                return await self._fallback_close_position(
                    session, cycle, order, close_reason, why=msg
                )
            return order
        order.exchange_order_id = row.get("ordId") or None
        order.status = "SUBMITTED"
        cycle.status = CycleStatus.CLOSING.value
        cycle.close_reason = keep_forced_close(cycle.close_reason, close_reason)
        return order

    async def replace_take_profit(
        self,
        session: AsyncSession,
        cycle: StrategyCycle,
        tp_price: Decimal,
        contracts: Decimal,
    ) -> None:
        async with self._lock(cycle.id):
            old = (
                await session.scalars(
                    select(Order).where(
                        Order.cycle_id == cycle.id,
                        Order.action == "TP",
                        Order.status.in_(["SUBMITTED", "LIVE", "CREATED", "SUBMITTING"]),
                    )
                )
            ).all()
            for order in old:
                order.status = "CANCEL_PENDING"
                if order.exchange_order_id or order.client_order_id:
                    await self.client.cancel_order(
                        cycle.inst_id,
                        ord_id=order.exchange_order_id,
                        cl_ord_id=order.client_order_id,
                    )
                remote = await self.client.get_order(
                    cycle.inst_id,
                    ord_id=order.exchange_order_id,
                    cl_ord_id=order.client_order_id,
                )
                if remote:
                    _apply_remote(order, remote)
                if order.status not in {"CANCELED", "FILLED"}:
                    await _event(
                        session,
                        "tp_cancel_unconfirmed",
                        cycle.inst_id,
                        cycle.id,
                        "旧止盈单尚未确认撤销，禁止挂出新止盈单",
                        {"clOrdId": order.client_order_id},
                    )
                    return
            cl_ord_id = make_cl_ord_id(cycle.short_id, "TP", "REPLACE", 1)
            existing = await session.scalar(select(Order).where(Order.client_order_id == cl_ord_id))
            if existing and existing.status in DO_NOT_REPLACE:
                return
            pos_side = _cycle_pos_side(cycle)
            close_side = _close_side(pos_side)
            body = {
                "instId": cycle.inst_id,
                "tdMode": self.config.margin_mode,
                "side": close_side,
                "posSide": pos_side,
                "ordType": "limit",
                "px": str(tp_price),
                "sz": _sz(contracts),
                "clOrdId": cl_ord_id,
                "expTime": request_exp_time_ms(self.config.request_expiry_ms),
            }
            order = existing or Order(
                cycle_id=cycle.id,
                inst_id=cycle.inst_id,
                client_order_id=cl_ord_id,
                side=close_side,
                position_side=pos_side,
                action="TP",
                ord_type="limit",
                target_sz=contracts,
                status="SUBMITTING",
            )
            if existing is None:
                session.add(order)
            data = await self.client.place_order(body)
            row = data[0] if data else {}
            order.exchange_order_id = row.get("ordId") or None
            order.status = "SUBMITTED"
            cycle.take_profit_price = tp_price
            cycle.status = CycleStatus.OPEN.value

    async def _refresh_remote(self, session: AsyncSession, order: Order) -> None:
        remote = await self.client.get_order(
            order.inst_id,
            ord_id=order.exchange_order_id,
            cl_ord_id=order.client_order_id,
        )
        if remote:
            _apply_remote(order, remote)


def _sz(contracts: Decimal) -> str:
    text = format(contracts, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _response_scode(payload: dict | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if isinstance(data, list) and data:
        code = data[0].get("sCode")
        if code not in (None, ""):
            return str(code)
    return None


def _new_order(cycle: StrategyCycle, level: WaveLevel | None, cl_ord_id: str, contracts: Decimal, action: str) -> Order:
    pos_side = _cycle_pos_side(cycle)
    return Order(
        cycle_id=cycle.id,
        level_id=None if level is None else level.id,
        inst_id=cycle.inst_id,
        client_order_id=cl_ord_id,
        side=_open_side(pos_side),
        position_side=pos_side,
        action=action,
        ord_type="market",
        target_sz=contracts,
        status="CREATED",
    )


def _apply_remote(order: Order, remote: dict) -> None:
    order.exchange_order_id = remote.get("ordId") or order.exchange_order_id
    order.status = map_okx_state(str(remote.get("state") or ""))
    if remote.get("accFillSz"):
        order.filled_sz = D(remote["accFillSz"])
    if remote.get("avgPx"):
        order.avg_px = D(remote["avgPx"])
    order.raw_response_json = remote
    order.updated_at = utcnow()


async def _event(session: AsyncSession, event: str, inst_id: str, cycle_id: str, reason: str, payload: dict) -> None:
    from app.models.tables import StrategyEvent

    session.add(
        StrategyEvent(
            event=event,
            inst_id=inst_id,
            cycle_id=cycle_id,
            reason=reason,
            payload_json=payload,
        )
    )
