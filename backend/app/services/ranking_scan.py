from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.config.loader import (
    StrategyConfig,
    is_bias_entry,
    is_structure_entry,
    is_universe_entry,
    structure_kinds_for,
    structure_scan_flags,
)
from app.core.decimal_utils import D, ZERO
from app.core.scheduler_time import current_closed_candle_open, okx_bar, same_candle_open
from app.exchange.base import ExchangeClient
from app.execution.demo_executor import DemoExecutor
from app.execution.bill_sync import recompute_ledger_equity, sync_account_bills
from app.execution.fill_sync import ingest_fill, rebuild_cycle_from_open_orders, sync_close_orders_from_exchange
from app.execution.guards import QuoteGuard
from app.market.service import collect_candidates, utcnow
from app.metrics.calculator import drawdown
from app.models.tables import (
    ControlState,
    EquitySnapshot,
    Fill,
    InstrumentGuard,
    InstrumentMetadata,
    Order,
    RankingItem,
    RankingSnapshot,
    StrategyCycle,
    StrategyEvent,
    StrategyLedger,
    WaveLevel,
)
from app.ranking.engine import (
    RankingCandidate,
    is_excluded_inst,
    is_liquid_enough,
    is_sane_change_24h,
    is_tradeable_instrument,
    is_tradable_open_type,
    rank_candidates,
    take_entry_slots,
    take_open_slots,
)
from app.strategy.mnq_structure import (
    StructureSignal,
    confirmed_ohlc,
    min_bars,
    pick_structure_signal,
    resolve_structure_action,
    scan_last_bar,
    suggested_structure_stop,
)
from app.strategy.contract_size import InstrumentSpec, contracts_from_notional, notional_of
from app.strategy.pnl import unrealized_usdt
from app.strategy.direction import is_short, trade_side
from app.strategy.engine import (
    CycleState,
    Intent,
    IntentKind,
    StrategyEngine,
    _decimal_text,
    _spec_from_instrument,
)
from app.strategy.level_calculator import WaveLevelQuote
from app.strategy.liquidation import FORCED_CLOSE, keep_forced_close, load_banned_inst_ids, remember_forced_close
from app.strategy.position_sizer import quote_position_size
from app.strategy.state_machine import CycleStatus
from app.strategy.take_profit import PositionLot, weighted_average_price
from app.strategy.bias_sma import (
    BIAS_PERSIST_CLOSE,
    BiasParams,
    BiasReading,
    bias_params_from_overlay,
    last_confirmed_bar_ts,
    same_side_extreme,
    scan_bias_last_bar,
    step_persist_exit,
)
from app.strategy.trend_ribbon import (
    RIBBON_KINDS,
    is_ribbon_kind,
    ribbon_lock_stop,
    ribbon_params_from_overlay,
    scan_ribbon_last_bar,
)


class RankingScanService:
    def __init__(
        self,
        client: ExchangeClient,
        config: StrategyConfig,
        executor: DemoExecutor | None = None,
    ) -> None:
        self.client = client
        self.config = config
        self.engine = StrategyEngine(config)
        self.executor = executor
        self._pending_reverse: dict[str, StructureSignal] = {}

    def _min_quote_volume(self) -> Decimal:
        return D(self.config.ranking_min_quote_volume_usdt)

    def _max_abs_change(self) -> Decimal:
        return D(self.config.ranking_max_abs_change_24h_pct)

    async def _liquidated_inst_ids(self, session: AsyncSession, ledger: StrategyLedger) -> set[str]:
        return await load_banned_inst_ids(
            session, ledger, enabled=self.config.skip_after_liquidation
        )

    async def _snapshot_for_candle(
        self, session: AsyncSession, candle_open
    ) -> RankingSnapshot | None:
        rows = (
            await session.scalars(
                select(RankingSnapshot)
                .where(RankingSnapshot.timeframe == self.config.ranking_timeframe)
                .order_by(RankingSnapshot.scanned_at.desc())
                .limit(8)
            )
        ).all()
        for row in rows:
            if same_candle_open(row.candle_open_at, candle_open):
                return row
        return None

    async def scan(self, session: AsyncSession) -> RankingSnapshot:
        now = utcnow()
        candle_open = current_closed_candle_open(now)
        existing = await self._snapshot_for_candle(session, candle_open)
        if existing is not None:
            await self._event(
                session,
                "ranking_scan_skipped",
                reason="同一根15m K线已保存榜单，避免重复扫描",
                payload={"snapshot_id": existing.id},
            )
            await session.commit()
            return existing

        candidates, instruments, max_ts = await collect_candidates(
            self.client,
            self.config.instrument_type,
            self.config.settle_currency,
        )
        await self._upsert_instruments(session, instruments)
        min_vol = self._min_quote_volume()
        max_chg = self._max_abs_change()
        # 多存一些 ticker 给看板；结构币池固定币也可能不在涨幅前 50。
        ordered = rank_candidates(candidates, 300, max_abs_change_24h_pct=max_chg)
        by_id = {item.inst_id: item for item in candidates}
        seen = {item.inst_id for item in ordered}
        for inst_id in self.config.universe or []:
            extra = by_id.get(inst_id)
            if extra is not None and inst_id not in seen:
                ordered.append(extra)
                seen.add(inst_id)
        liquid = [
            item
            for item in ordered
            if is_liquid_enough(item.quote_volume_est, min_vol)
            and is_sane_change_24h(item.change_24h, max_chg)
        ]
        entry = take_entry_slots(liquid, self.config.ranking_limit, self.config.ranking_skip)
        snapshot = RankingSnapshot(
            scanned_at=now,
            candle_open_at=candle_open,
            timeframe=self.config.ranking_timeframe,
            source_ts_ms=max_ts,
            item_count=len(entry),
        )
        session.add(snapshot)
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()
            existing = await self._snapshot_for_candle(session, candle_open)
            if existing is None:
                raise
            return existing
        entry_ids = {item.inst_id for item in entry}
        for idx, item in enumerate(ordered, start=1):
            session.add(
                RankingItem(
                    snapshot_id=snapshot.id,
                    inst_id=item.inst_id,
                    rank=idx,
                    change_24h=item.change_24h,
                    last_price=item.last,
                    open_24h=item.open_24h,
                    vol_24h=item.vol_24h,
                    vol_ccy_24h=item.vol_ccy_24h,
                    quote_volume_est=item.quote_volume_est,
                    selected=item.inst_id in entry_ids,
                    source_ts_ms=item.ts_ms,
                )
            )
        control = await self._control(session)
        control.last_scan_at = now
        await session.commit()
        await session.refresh(snapshot)
        return snapshot

    async def close_unsubmitted_cycles(self, session: AsyncSession) -> int:
        """切到模拟盘下单前，关闭纯理论空周期。

        有在途订单（含 UNKNOWN / 无 exchange_order_id）时先尝试撤单；
        撤不干净或本地仍有仓位的，绝不能空关，否则交易所成交后变成无主仓。
        """
        ledger = await self._ledger(session)
        rows = (
            await session.scalars(
                select(StrategyCycle).where(
                    StrategyCycle.status.notin_(["CLOSED"]),
                    StrategyCycle.ledger_id == ledger.id,
                )
            )
        ).all()
        closed = 0
        now = utcnow()
        working_status = {
            "CREATED",
            "SUBMITTING",
            "SUBMITTED",
            "PARTIALLY_FILLED",
            "UNKNOWN",
            "LIVE",
            "CANCEL_PENDING",
        }
        for cycle in rows:
            if D(str(cycle.position_contracts or "0")) > ZERO:
                continue
            working = (
                await session.scalars(
                    select(Order).where(
                        Order.cycle_id == cycle.id,
                        Order.action.in_(["OPEN", "DCA", "CLOSE", "TP"]),
                        Order.status.in_(list(working_status)),
                    )
                )
            ).all()
            if working:
                if self.executor is None:
                    continue
                safe = await self.executor.cancel_entry_orders(session, cycle)
                if not safe:
                    continue
                still = (
                    await session.scalars(
                        select(Order).where(
                            Order.cycle_id == cycle.id,
                            Order.action.in_(["OPEN", "DCA", "CLOSE", "TP"]),
                            Order.status.in_(list(working_status)),
                        )
                    )
                ).all()
                if still:
                    continue
            real = await session.scalar(
                select(Order).where(
                    Order.cycle_id == cycle.id,
                    Order.exchange_order_id.is_not(None),
                    Order.status.in_(["FILLED", "PARTIALLY_FILLED", "SUBMITTED", "UNKNOWN"]),
                )
            )
            if real is not None:
                continue
            cycle.status = CycleStatus.CLOSED.value
            cycle.close_reason = "switch_to_demo_order"
            cycle.closed_at = now
            cycle.position_contracts = ZERO
            closed += 1
            await self._event(
                session,
                "cycle_closed_unsubmitted",
                inst_id=cycle.inst_id,
                cycle_id=cycle.id,
                reason="理论周期无交易所敞口，关闭后允许模拟盘重新开仓",
                payload={"phase": self.config.execution_phase},
            )
        return closed

    async def process_latest_ranking(self, session: AsyncSession) -> int:
        if is_structure_entry(self.config):
            return 0
        snapshot = await session.scalar(
            select(RankingSnapshot).order_by(RankingSnapshot.scanned_at.desc()).limit(1)
        )
        if snapshot is None:
            snapshot = await self.scan(session)
        items = (
            await session.scalars(
                select(RankingItem)
                .where(RankingItem.snapshot_id == snapshot.id)
                .order_by(RankingItem.rank)
            )
        ).all()
        if not items:
            return 0
        candidates, instruments, _ = await collect_candidates(
            self.client,
            self.config.instrument_type,
            self.config.settle_currency,
        )
        await self._upsert_instruments(session, instruments)
        tradeable_ids = {inst_id for inst_id, inst in instruments.items() if is_tradeable_instrument(inst)}
        min_vol = self._min_quote_volume()
        max_chg = self._max_abs_change()
        usable = [
            row
            for row in items
            if not is_excluded_inst(row.inst_id) and row.inst_id in tradeable_ids
        ]
        liquid_rows = [
            row
            for row in usable
            if is_liquid_enough(D(str(row.quote_volume_est)), min_vol)
            and is_sane_change_24h(D(str(row.change_24h)), max_chg)
        ]
        hold_n = max(self.config.ranking_hold_limit, self.config.ranking_limit)
        control = await self._control(session)
        ledger = await self._ledger(session)
        banned = await self._liquidated_inst_ids(session, ledger)
        hold_rows = take_open_slots(liquid_rows, hold_n, banned)
        entry_rows = take_entry_slots(
            liquid_rows, self.config.ranking_limit, self.config.ranking_skip, banned
        )
        raw_hold_ids = {row.inst_id for row in usable[:hold_n]}
        live = {item.inst_id: item for item in candidates}

        def _as_ranked(rows) -> list[RankingCandidate]:
            out: list[RankingCandidate] = []
            for row in rows:
                live_item = live.get(row.inst_id)
                if live_item is not None:
                    out.append(live_item)
                    continue
                out.append(
                    RankingCandidate(
                        inst_id=row.inst_id,
                        last=D(str(row.last_price)),
                        open_24h=D(str(row.open_24h)),
                        change_24h=D(str(row.change_24h)),
                        vol_24h=D(str(row.vol_24h)),
                        vol_ccy_24h=D(str(row.vol_ccy_24h)),
                        quote_volume_est=D(str(row.quote_volume_est)),
                        ts_ms=int(row.source_ts_ms or 0),
                        state="live",
                        settle_ccy=self.config.settle_currency,
                        inst_type=self.config.instrument_type,
                    )
                )
            return out

        ranked = _as_ranked(entry_rows)
        hold = _as_ranked(hold_rows)
        if not ranked:
            ordered = rank_candidates(
                candidates,
                max(hold_n * 2, 20),
                min_quote_volume=min_vol,
                max_abs_change_24h_pct=max_chg,
            )
            ranked = take_entry_slots(
                ordered, self.config.ranking_limit, self.config.ranking_skip, banned
            )
            hold = take_open_slots(ordered, hold_n, banned)
            raw_hold_ids = {
                item.inst_id
                for item in rank_candidates(
                    candidates, hold_n, max_abs_change_24h_pct=max_chg
                )
            }
        else:
            live_raw = rank_candidates(
                candidates, hold_n, max_abs_change_24h_pct=max_chg
            )
            if live_raw:
                raw_hold_ids = {item.inst_id for item in live_raw}
        cycles = await self._load_active_cycles(session)
        now = utcnow()
        cooldown_ids = await self._reentry_cooldown_inst_ids(session, ledger, now)
        if cooldown_ids:
            # 不向后补名次：当前选定名次仍在冷却，就留空，避免为了凑仓位改变信号定义。
            ranked = [item for item in ranked if item.inst_id not in cooldown_ids]
        intents = self.engine.on_ranking(
            ranked[: self.config.ranking_limit],
            cycles,
            instruments,
            D(str(ledger.current_equity)),
            stop_new_entries=control.stop_new_entries or control.pause_all,
            ws_ok=True if self.config.execution_phase != "demo_order" else control.ws_connected,
            hold_ranked=hold,
            last_by_inst={item.inst_id: item.last for item in candidates},
            protect_hold_ids=raw_hold_ids,
            banned_inst_ids=banned,
        )
        placed = 0
        for intent in intents:
            created = await self._apply_intent(session, intent, ledger, instruments, now)
            if created:
                placed += 1
        control.last_scan_at = now
        await session.commit()
        return placed

    async def _reentry_cooldown_inst_ids(
        self,
        session: AsyncSession,
        ledger: StrategyLedger,
        now: datetime,
    ) -> set[str]:
        minutes = max(0, int(self.config.reentry_cooldown_minutes or 0))
        if minutes <= 0:
            return set()
        cutoff = now - timedelta(minutes=minutes)
        rows = (
            await session.scalars(
                select(StrategyCycle.inst_id).where(
                    StrategyCycle.ledger_id == ledger.id,
                    StrategyCycle.closed_at.is_not(None),
                    StrategyCycle.closed_at >= cutoff,
                )
            )
        ).all()
        return set(rows)

    async def process_structure_signals(self, session: AsyncSession) -> int:
        if not is_structure_entry(self.config):
            return 0
        control = await self._control(session)
        ledger = await self._ledger(session)
        if not self.config.enabled:
            control.last_scan_at = utcnow()
            await session.commit()
            return 0
        if control.pause_all or control.stop_new_entries or bool(getattr(control, "flattening", False)):
            control.last_scan_at = utcnow()
            await session.commit()
            return 0
        if self.config.execution_phase == "demo_order" and not control.ws_connected:
            return 0
        universe = list(self.config.universe)
        if not universe:
            return 0
        candidates, instruments, _ = await collect_candidates(
            self.client,
            self.config.instrument_type,
            self.config.settle_currency,
        )
        wanted = {inst_id: instruments[inst_id] for inst_id in universe if inst_id in instruments}
        await self._upsert_instruments(session, wanted)
        live_last = {item.inst_id: item.last for item in candidates}
        banned = await self._liquidated_inst_ids(session, ledger)
        active = await self._load_active_cycles(session)
        active_map = {row.inst_id: row for row in active}
        bar = okx_bar(self.config.signal_timeframe or "5m")
        kinds = structure_kinds_for(self.config)
        enable_h2, enable_scalp, enable_always = structure_scan_flags(kinds)
        now = utcnow()
        placed = 0
        paper_like = self.config.execution_phase in {"signal_only", "paper"}

        async def _open_structure(
            inst_id: str, last: Decimal, instrument: dict, signal: StructureSignal
        ) -> bool:
            intent = self.engine.create_structure_cycle(
                inst_id,
                last,
                instrument,
                D(str(ledger.current_equity)),
                signal,
            )
            created = await self._apply_intent(session, intent, ledger, wanted, now)
            if created:
                self._pending_reverse.pop(inst_id, None)
            return bool(created)

        for inst_id in universe:
            if inst_id in banned:
                self._pending_reverse.pop(inst_id, None)
                continue
            instrument = wanted.get(inst_id)
            if instrument is None:
                continue
            try:
                rows = await self.client.get_candles(inst_id, bar, limit=300)
            except Exception as exc:
                print(f"{self.config.profile_label} {inst_id}: 拉 {bar} K 失败 {exc}", flush=True)
                continue
            o, h, l, c = confirmed_ohlc(rows)
            ribbon_only = bool(kinds) and kinds <= RIBBON_KINDS
            if len(c) < (40 if ribbon_only else min_bars()):
                continue
            tick = float(instrument.get("tickSz") or "0.0001")
            existing = active_map.get(inst_id)
            existing_kind = str((existing.config_snapshot or {}).get("signal_kind") or "") if existing else ""
            if existing is not None and existing.lots and not is_ribbon_kind(existing_kind):
                try:
                    current_stop = float((existing.config_snapshot or {}).get("signal_stop_price") or 0)
                except Exception:
                    current_stop = 0.0
                new_stop = suggested_structure_stop(
                    direction=existing.direction or "long",
                    current_stop=current_stop,
                    kind=existing_kind,
                    o=o,
                    h=h,
                    l=l,
                    c=c,
                    tick=tick,
                )
                if new_stop is not None:
                    row = await session.get(StrategyCycle, existing.cycle_id)
                    if row is not None:
                        snap = dict(row.config_snapshot_json or {})
                        snap["signal_stop_price"] = str(new_stop)
                        row.config_snapshot_json = snap
                        flag_modified(row, "config_snapshot_json")
                        await self._event(
                            session,
                            "structure_stop_tighten",
                            "收线后按手册收紧止损",
                            {"stop": str(new_stop), "kind": snap.get("signal_kind")},
                            inst_id=inst_id,
                            cycle_id=row.id,
                        )

            overlay = ((self.config.raw or {}).get("strategies") or {}).get(self.config.profile_id) or {}
            if ribbon_only:
                signals = scan_ribbon_last_bar(
                    o,
                    h,
                    l,
                    c,
                    tick=tick,
                    params=ribbon_params_from_overlay(overlay),
                )
            else:
                signals = [
                    item
                    for item in scan_last_bar(
                        o,
                        h,
                        l,
                        c,
                        tick=tick,
                        enable_h2l2=enable_h2,
                        enable_scalp=enable_scalp,
                        enable_always=enable_always,
                    )
                    if not kinds or item.kind in kinds
                ]
            direction = (self.config.direction or "both").strip().lower()
            if direction in {"long", "long_only"}:
                signals = [item for item in signals if item.direction == "long"]
            elif direction in {"short", "short_only"}:
                signals = [item for item in signals if item.direction == "short"]
            signal = pick_structure_signal(signals)
            if signal is None:
                signal = self._pending_reverse.get(inst_id)
            if signal is None:
                continue
            last = live_last.get(inst_id)
            if last is None or last <= ZERO:
                last = D(str(c[-1]))
            action = resolve_structure_action(
                has_cycle=existing is not None,
                cycle_direction=(existing.direction if existing else "") or "long",
                has_position=bool(existing.lots) if existing else False,
                signal_direction=signal.direction,
            )
            if action == "skip":
                self._pending_reverse.pop(inst_id, None)
                continue
            if action == "reverse_close" and existing is not None:
                await self._apply_intent(
                    session,
                    Intent(
                        IntentKind.CLOSE_CYCLE,
                        inst_id,
                        f"反向信号 {signal.kind}，先平仓再反手",
                        {
                            "cycle_id": existing.cycle_id,
                            "market_price": str(last),
                            "close_reason": "signal_reverse",
                        },
                    ),
                    ledger,
                    wanted,
                    now,
                    fill_price=last,
                )
                await session.flush()
                closed = await session.get(StrategyCycle, existing.cycle_id)
                still_open = closed is not None and closed.status != CycleStatus.CLOSED.value
                if still_open or not paper_like:
                    self._pending_reverse[inst_id] = signal
                    continue
                active_map.pop(inst_id, None)
            if action == "replace_watch" and existing is not None:
                await self._apply_intent(
                    session,
                    Intent(
                        IntentKind.DROP_WATCH,
                        inst_id,
                        f"反向信号 {signal.kind}，撤销未成交挂单",
                        {"cycle_id": existing.cycle_id, "reason_code": "signal_reverse"},
                    ),
                    ledger,
                    wanted,
                    now,
                    fill_price=last,
                )
                await session.flush()
                active_map.pop(inst_id, None)
            created = await _open_structure(inst_id, last, instrument, signal)
            if created:
                placed += 1
        control.last_scan_at = now
        await session.commit()
        return placed

    async def process_bias_signals(self, session: AsyncSession) -> int:
        if not is_bias_entry(self.config):
            return 0
        control = await self._control(session)
        ledger = await self._ledger(session)
        if not self.config.enabled:
            control.last_scan_at = utcnow()
            await session.commit()
            return 0
        if control.pause_all or control.stop_new_entries or bool(getattr(control, "flattening", False)):
            control.last_scan_at = utcnow()
            await session.commit()
            return 0
        if self.config.execution_phase == "demo_order" and not control.ws_connected:
            return 0
        universe = list(self.config.universe)
        if not universe:
            return 0
        candidates, instruments, _ = await collect_candidates(
            self.client,
            self.config.instrument_type,
            self.config.settle_currency,
        )
        wanted = {inst_id: instruments[inst_id] for inst_id in universe if inst_id in instruments}
        await self._upsert_instruments(session, wanted)
        live_last = {item.inst_id: item.last for item in candidates}
        banned = await self._liquidated_inst_ids(session, ledger)
        active = await self._load_active_cycles(session)
        active_map = {row.inst_id: row for row in active}
        bar = okx_bar(self.config.signal_timeframe or "2h")
        overlay = ((self.config.raw or {}).get("strategies") or {}).get(self.config.profile_id) or {}
        params = bias_params_from_overlay(overlay)
        direction_cfg = (self.config.direction or "both").strip().lower()
        both_sides = direction_cfg not in {"long", "long_only"}
        now = utcnow()
        placed = 0
        snapshot_items: list[dict] = []

        for inst_id in universe:
            instrument = wanted.get(inst_id)
            if instrument is None:
                print(f"{self.config.profile_label} {inst_id}: 模拟盘合约未找到，跳过", flush=True)
                snapshot_items.append(
                    {"instId": inst_id, "biasPct": "", "sma": "", "signal": "missing", "reason": "模拟盘合约未找到"}
                )
                continue
            try:
                rows = await self.client.get_candles(inst_id, bar, limit=max(params.sma_len + 5, 40))
            except Exception as exc:
                print(f"{self.config.profile_label} {inst_id}: 拉 {bar} K 失败 {exc}", flush=True)
                snapshot_items.append(
                    {"instId": inst_id, "biasPct": "", "sma": "", "signal": "error", "reason": str(exc)}
                )
                continue
            _o, _h, _l, closes = confirmed_ohlc(rows)
            reading = scan_bias_last_bar(closes, params=params, both_sides=both_sides)
            last = live_last.get(inst_id)
            if last is None or last <= ZERO:
                last = D(str(closes[-1])) if closes else ZERO
            if reading is None:
                snapshot_items.append(
                    {
                        "instId": inst_id,
                        "last": str(last) if last else "",
                        "biasPct": "",
                        "sma": "",
                        "signal": "warmup",
                        "reason": f"等待 SMA{params.sma_len}",
                    }
                )
                continue
            snapshot_items.append(
                {
                    "instId": inst_id,
                    "last": str(last) if last else "",
                    "close": str(reading.close),
                    "biasPct": f"{reading.bias_pct:.4f}",
                    "sma": f"{reading.sma:.8g}",
                    "signal": reading.direction or "flat",
                    "kind": reading.kind,
                    "reason": reading.reason,
                }
            )
            if inst_id in banned:
                continue
            bar_ts = last_confirmed_bar_ts(rows)
            existing = active_map.get(inst_id)
            if existing is not None:
                closed = await self._bias_persist_maybe_close(
                    session,
                    ledger,
                    wanted,
                    now,
                    existing,
                    reading,
                    params,
                    last,
                    bar_ts,
                )
                if not closed:
                    continue
                active_map.pop(inst_id, None)
            if reading.direction is None:
                continue
            if direction_cfg in {"long", "long_only"} and reading.direction != "long":
                continue
            if direction_cfg in {"short", "short_only"} and reading.direction != "short":
                continue
            if last is None or last <= ZERO:
                continue
            try:
                intent = self.engine.create_bias_cycle(
                    inst_id,
                    last,
                    instrument,
                    D(str(ledger.current_equity)),
                    direction=reading.direction,
                    kind=reading.kind,
                    reason=reading.reason,
                    bias_pct=D(f"{reading.bias_pct:.6f}"),
                    sma=D(f"{reading.sma:.10f}"),
                    opened_bar_ts=bar_ts,
                )
                created = await self._apply_intent(session, intent, ledger, wanted, now)
            except Exception as exc:
                print(f"{self.config.profile_label} {inst_id}: 开仓失败 {exc}", flush=True)
                continue
            if created:
                placed += 1

        await self._event(
            session,
            "bias_snapshot",
            reason=f"{self.config.profile_label} 2h BIAS 扫描",
            payload={
                "items": snapshot_items,
                "placed": placed,
                "profileId": self.config.profile_id,
                "marginMode": self.config.margin_mode,
            },
        )
        control.last_scan_at = now
        await session.commit()
        return placed

    async def _bias_persist_maybe_close(
        self,
        session: AsyncSession,
        ledger: StrategyLedger,
        instruments: dict[str, dict],
        now: datetime,
        existing: CycleState,
        reading: BiasReading,
        params: BiasParams,
        last: Decimal,
        bar_ts: int,
    ) -> bool:
        if params.persist_bars <= 0 or reading is None:
            return False
        if existing.status != CycleStatus.OPEN or not existing.lots:
            return False
        if last is None or last <= ZERO:
            return False
        snap = dict(existing.config_snapshot or {})
        streak, last_seen, should_exit = step_persist_exit(
            bar_ts=bar_ts,
            opened_bar_ts=int(snap.get("bias_opened_bar_ts") or 0),
            last_bar_ts=int(snap.get("bias_persist_last_bar_ts") or 0),
            streak=int(snap.get("bias_persist_streak") or 0),
            extreme=same_side_extreme(
                existing.direction, float(reading.bias_pct), params.threshold
            ),
            persist_bars=params.persist_bars,
        )
        row = await session.get(StrategyCycle, existing.cycle_id)
        if row is not None and (
            streak != int(snap.get("bias_persist_streak") or 0)
            or last_seen != int(snap.get("bias_persist_last_bar_ts") or 0)
        ):
            stored = dict(row.config_snapshot_json or {})
            stored["bias_persist_streak"] = streak
            stored["bias_persist_last_bar_ts"] = last_seen
            stored["bias_pct"] = f"{reading.bias_pct:.6f}"
            row.config_snapshot_json = stored
            flag_modified(row, "config_snapshot_json")
            existing.config_snapshot = stored
        if not should_exit:
            return False
        await self._apply_intent(
            session,
            Intent(
                IntentKind.CLOSE_CYCLE,
                existing.inst_id,
                f"同向极端 BIAS 持续 {params.persist_bars} 根 2h",
                {
                    "cycle_id": existing.cycle_id,
                    "market_price": str(last),
                    "close_reason": BIAS_PERSIST_CLOSE,
                },
            ),
            ledger,
            instruments,
            now,
            fill_price=last,
        )
        await session.flush()
        closed = await session.get(StrategyCycle, existing.cycle_id)
        return closed is None or closed.status == CycleStatus.CLOSED.value

    async def apply_prices(
        self,
        session: AsyncSession,
        prices: dict[str, Decimal],
        marks: dict[str, Decimal] | None = None,
        *,
        sync_exchange: bool = True,
    ) -> None:
        marks = marks or prices
        if sync_exchange:
            await self._sync_exchange_fills(session)
            try:
                await sync_account_bills(session, self.client)
            except Exception:
                pass
        ledger = await self._ledger(session)
        instruments = {
            row.inst_id: {
                "instId": row.inst_id,
                "ctVal": row.ct_val,
                "ctMult": row.ct_mult,
                "ctType": row.ct_type or "linear",
                "lotSz": row.lot_sz,
                "minSz": row.min_sz,
                "tickSz": row.tick_sz,
                "maxMktSz": row.max_mkt_sz,
            }
            for row in (await session.scalars(select(InstrumentMetadata))).all()
        }
        rows = (
            await session.scalars(
                select(StrategyCycle).where(
                    StrategyCycle.status.notin_(["CLOSED"]),
                    StrategyCycle.ledger_id == ledger.id,
                )
            )
        ).all()
        now = utcnow()
        min_vol = self._min_quote_volume()
        banned = await self._liquidated_inst_ids(session, ledger)
        liquid_ranks = await self._latest_ranks(session, min_quote=min_vol, skip_ids=banned)
        raw_ranks = await self._latest_ranks(session)
        hold_n = max(self.config.ranking_hold_limit, self.config.ranking_limit)
        for row in rows:
            price = prices.get(row.inst_id)
            if price is None:
                continue
            if D(str(row.position_contracts or "0")) <= ZERO:
                await rebuild_cycle_from_open_orders(session, row)
            cycle = await self._cycle_state(session, row, ranks=liquid_ranks)
            instrument = instruments.get(row.inst_id)
            if instrument is None:
                continue
            rank = liquid_ranks.get(row.inst_id)
            raw_rank = raw_ranks.get(row.inst_id)
            has_pos = (
                D(str(row.position_contracts or "0")) > ZERO
                or bool(cycle.lots)
                or row.status == CycleStatus.ENTRY_PENDING.value
            )
            in_liquid_hold = rank is not None and rank <= hold_n
            in_raw_hold = raw_rank is not None and raw_rank <= hold_n
            left_hold = (not is_universe_entry(self.config)) and (
                is_excluded_inst(row.inst_id)
                or (bool(raw_ranks) and not in_liquid_hold and not (has_pos and in_raw_hold))
            )
            if (
                not left_hold
                and row.inst_id in banned
                and not has_pos
                and row.status in {
                    CycleStatus.WATCHING.value,
                    CycleStatus.IDLE.value,
                    CycleStatus.ENTRY_PENDING.value,
                }
            ):
                await self._apply_intent(
                    session,
                    Intent(
                        IntentKind.DROP_WATCH,
                        row.inst_id,
                        "该策略已强平过此币，停止观察",
                        {"cycle_id": row.id},
                    ),
                    ledger,
                    instruments,
                    now,
                    fill_price=price,
                )
                continue
            if left_hold:
                has_pos = D(str(row.position_contracts or "0")) > ZERO or bool(cycle.lots)
                if has_pos:
                    await self._apply_intent(
                        session,
                        Intent(
                            IntentKind.CLOSE_CYCLE,
                            row.inst_id,
                            "测试币或跌出前十，市价收手",
                            {
                                "cycle_id": row.id,
                                "market_price": str(price),
                                "mark_price": str(marks.get(row.inst_id, price)),
                                "close_reason": "dropped_from_ranking",
                            },
                        ),
                        ledger,
                        instruments,
                        now,
                        fill_price=price,
                    )
                elif row.status in {
                    CycleStatus.WATCHING.value,
                    CycleStatus.IDLE.value,
                    CycleStatus.ENTRY_PENDING.value,
                }:
                    await self._apply_intent(
                        session,
                        Intent(
                            IntentKind.DROP_WATCH,
                            row.inst_id,
                            "测试币或跌出前十且无持仓",
                            {"cycle_id": row.id},
                        ),
                        ledger,
                        instruments,
                        now,
                        fill_price=price,
                    )
                continue
            if (
                self.config.execution_phase == "demo_order"
                and self.executor is not None
                and row.status == CycleStatus.ENTRY_PENDING.value
                and D(str(row.position_contracts)) <= ZERO
                and row.inst_id not in banned
            ):
                await self._retry_unfilled_entry(session, row, price, instrument, D(str(ledger.current_equity)))
            if cycle.lots:
                snap = dict(row.config_snapshot_json or {})
                if is_ribbon_kind(str(snap.get("signal_kind") or "")) and not snap.get("signal_locked_1r"):
                    try:
                        entry_px = float(weighted_average_price(cycle.lots))
                        stop_px = float(snap.get("signal_stop_price") or 0)
                    except Exception:
                        entry_px, stop_px = 0.0, 0.0
                    lock_px = ribbon_lock_stop(
                        direction=cycle.direction or row.direction or "long",
                        entry=entry_px,
                        stop=stop_px,
                        market=float(price),
                        mark=float(marks.get(row.inst_id, price)),
                    )
                    if lock_px is not None:
                        snap["signal_stop_price"] = _decimal_text(D(str(lock_px)))
                        snap["signal_locked_1r"] = True
                        row.config_snapshot_json = snap
                        flag_modified(row, "config_snapshot_json")
                        cycle.config_snapshot = snap
                        await self._event(
                            session,
                            "ribbon_lock_1r",
                            "触及 +1R，止损上锁",
                            {"stop": snap["signal_stop_price"]},
                            inst_id=row.inst_id,
                            cycle_id=row.id,
                        )
            intents = self.engine.on_price(
                cycle,
                price,
                marks.get(row.inst_id, price),
                instrument,
                D(str(ledger.current_equity)),
                now=now,
            )
            if not any(intent.kind == IntentKind.CLOSE_CYCLE for intent in intents):
                tp_intent = self.engine.after_fill(cycle, instrument)
                if tp_intent is not None:
                    intents.append(tp_intent)
            for intent in intents:
                await self._apply_intent(session, intent, ledger, instruments, now, fill_price=price)
        await self._refresh_ledger(session, ledger, marks)
        await session.commit()

    async def _sync_exchange_fills(self, session: AsyncSession) -> None:
        if self.config.execution_phase != "demo_order":
            return
        try:
            remote = await self.client.get_fills("SWAP")
        except Exception:
            remote = []
        # 同步全部成交（含无本地订单的手动强平），由 ingest_fill 去重并记账。
        for item in remote:
            await ingest_fill(session, item)
        # OKX 模拟盘常漏平仓 fill；用 get_order 快照补上真实 pnl/fee。
        try:
            await sync_close_orders_from_exchange(session, self.client)
        except Exception:
            return

    async def _retry_unfilled_entry(
        self,
        session: AsyncSession,
        row: StrategyCycle,
        price: Decimal,
        instrument: dict,
        equity: Decimal,
    ) -> None:
        live = await session.scalar(
            select(Order).where(
                Order.cycle_id == row.id,
                Order.action == "OPEN",
            )
        )
        if live is not None:
            return
        spec = _spec_from_instrument(instrument)
        size = quote_position_size(
            mode=self.config.sizing_mode,
            equity=equity,
            leverage=D(self.config.leverage),
            margin_pct_per_level=D(self.config.margin_pct_per_level),
            fixed_margin_usdt=D(self.config.fixed_margin_usdt),
            fixed_notional_usdt=D(self.config.fixed_notional_usdt),
            total_margin_pct=D(self.config.total_margin_pct),
            ranking_limit=self.config.ranking_limit,
        )
        contracts = contracts_from_notional(size.notional, price, spec, D(self.config.leverage))
        if contracts.rejected:
            return
        quote = QuoteGuard(
            last=price,
            bid=None,
            ask=None,
            ts_ms=int(utcnow().timestamp() * 1000),
            trigger_price=price,
        )
        await self.executor.place_level(session, row, 1, contracts.contracts, quote, action="OPEN")

    async def _apply_intent(
        self,
        session: AsyncSession,
        intent,
        ledger: StrategyLedger,
        instruments: dict,
        now: datetime,
        fill_price: Decimal | None = None,
    ) -> bool:
        if intent.kind == IntentKind.CREATE_CYCLE:
            if intent.payload.get("rejected"):
                return False
            banned = await self._liquidated_inst_ids(session, ledger)
            if intent.inst_id in banned:
                await self._event(
                    session,
                    "skip",
                    inst_id=intent.inst_id,
                    reason="该策略已强平过此币，不再开仓",
                    payload={},
                )
                return False
        # 高频止盈/移动止损：数值未变则不写事件、不碰库
        if intent.kind in {IntentKind.UPDATE_TAKE_PROFIT, IntentKind.UPDATE_TRAIL}:
            cycle = await session.get(StrategyCycle, intent.payload["cycle_id"])
            if cycle is None:
                return False
            if intent.kind == IntentKind.UPDATE_TAKE_PROFIT:
                new_tp = D(intent.payload["take_profit_price"])
                if cycle.take_profit_price is not None and D(str(cycle.take_profit_price)) == new_tp:
                    return False
            else:
                new_armed = bool(intent.payload.get("trail_armed"))
                new_high = (
                    D(intent.payload["trail_high"]) if intent.payload.get("trail_high") else None
                )
                new_stop = (
                    D(intent.payload["trail_stop_price"])
                    if intent.payload.get("trail_stop_price")
                    else None
                )
                same = (
                    bool(cycle.trail_armed) == new_armed
                    and (
                        (cycle.trail_high is None and new_high is None)
                        or (
                            cycle.trail_high is not None
                            and new_high is not None
                            and D(str(cycle.trail_high)) == new_high
                        )
                    )
                    and (
                        (cycle.trail_stop_price is None and new_stop is None)
                        or (
                            cycle.trail_stop_price is not None
                            and new_stop is not None
                            and D(str(cycle.trail_stop_price)) == new_stop
                        )
                    )
                )
                if same:
                    return False
            # 有变化才落库；这类事件不再写入 strategy_events（历史膨胀主因）
            if intent.kind == IntentKind.UPDATE_TAKE_PROFIT:
                cycle.take_profit_price = D(intent.payload["take_profit_price"])
                if intent.payload.get("average_price"):
                    cycle.average_price = D(intent.payload["average_price"])
            else:
                cycle.trail_armed = bool(intent.payload.get("trail_armed"))
                if intent.payload.get("trail_high"):
                    cycle.trail_high = D(intent.payload["trail_high"])
                if intent.payload.get("trail_stop_price"):
                    cycle.trail_stop_price = D(intent.payload["trail_stop_price"])
            return False
        await self._event(
            session,
            intent.kind.value,
            inst_id=intent.inst_id,
            cycle_id=intent.payload.get("cycle_id"),
            reason=intent.reason,
            payload=intent.payload,
        )
        created = False
        if intent.kind == IntentKind.CREATE_CYCLE:
            payload = intent.payload
            guard = await session.get(InstrumentGuard, intent.inst_id)
            if guard is not None and guard.halted:
                return False
            cycle = StrategyCycle(
                id=payload["cycle_id"],
                short_id=payload["short_id"],
                ledger_id=ledger.id,
                inst_id=intent.inst_id,
                direction=trade_side(payload.get("direction") or self.config.direction),
                status=(
                    CycleStatus.WATCHING.value
                    if payload.get("defer_entry")
                    else CycleStatus.ENTRY_PENDING.value
                ),
                ranking_snapshot_id=None,
                entry_rank=payload["entry_rank"],
                entry_change_24h=D(payload["entry_change_24h"]),
                anchor_price=D(payload["anchor_price"]),
                wave_gap_pct=D(self.config.wave_gap_pct),
                max_levels=self.config.max_levels,
                calculation_mode=self.config.wave_calculation_mode,
                sizing_mode=self.config.sizing_mode,
                take_profit_mode=self.config.take_profit_mode,
                config_snapshot_json=payload["config_snapshot"],
            )
            session.add(cycle)
            created = True
            for level in payload["levels"]:
                session.add(
                    WaveLevel(
                        cycle_id=cycle.id,
                        inst_id=intent.inst_id,
                        level_number=level["level"],
                        target_price=D(level["target_price"]),
                        status="PENDING",
                    )
                )
            if payload.get("defer_entry"):
                await session.flush()
            elif self.config.execution_phase in {"signal_only", "paper"}:
                await session.flush()
                await self._paper_fill_level(
                    session,
                    cycle,
                    1,
                    D(payload["anchor_price"]),
                    D(payload["contracts"]),
                    D(payload["target_notional"]),
                    ledger,
                    instruments,
                    theoretical=self.config.execution_phase == "signal_only",
                )
            elif self.config.execution_phase == "demo_order" and self.executor is not None:
                await session.flush()
                quote = QuoteGuard(
                    last=D(payload["anchor_price"]),
                    bid=None,
                    ask=None,
                    ts_ms=int(utcnow().timestamp() * 1000),
                    trigger_price=D(payload["anchor_price"]),
                )
                await self.executor.place_level(
                    session,
                    cycle,
                    1,
                    D(payload["contracts"]),
                    quote,
                    action="OPEN",
                )
        elif intent.kind == IntentKind.FILL_LEVEL:
            cycle = await session.get(StrategyCycle, intent.payload["cycle_id"])
            if cycle is None or intent.payload.get("rejected"):
                return
            if self.config.execution_phase == "demo_order":
                if self.executor is None:
                    return
                quote = QuoteGuard(
                    last=fill_price or D(intent.payload["market_price"]),
                    bid=None,
                    ask=None,
                    ts_ms=int(now.timestamp() * 1000),
                    trigger_price=D(intent.payload["target_price"]),
                )
                await self.executor.place_level(
                    session,
                    cycle,
                    int(intent.payload["level"]),
                    D(intent.payload["contracts"]),
                    quote,
                    action=str(intent.payload.get("action") or "DCA"),
                )
                return
            await self._paper_fill_level(
                session,
                cycle,
                int(intent.payload["level"]),
                fill_price or D(intent.payload["market_price"]),
                D(intent.payload["contracts"]),
                D(intent.payload["actual_notional"] or intent.payload["target_notional"]),
                ledger,
                instruments,
                theoretical=self.config.execution_phase == "signal_only",
            )
        elif intent.kind == IntentKind.CLOSE_CYCLE:
            cycle = await session.get(StrategyCycle, intent.payload["cycle_id"])
            if cycle is None:
                return
            if self.config.execution_phase == "demo_order" and self.executor is not None:
                last = fill_price
                if last is None and intent.payload.get("market_price"):
                    last = D(str(intent.payload["market_price"]))
                if last is None:
                    return
                quote = QuoteGuard(
                    last=last,
                    bid=None,
                    ask=None,
                    ts_ms=int(now.timestamp() * 1000),
                    trigger_price=D(
                        intent.payload.get("stop_loss_price")
                        or intent.payload.get("trail_stop_price")
                        or intent.payload.get("take_profit_price")
                        or str(last)
                    ),
                )
                await self.executor.close_cycle(
                    session,
                    cycle,
                    D(str(cycle.position_contracts)),
                    quote,
                    close_reason=str(intent.payload.get("close_reason") or "take_profit"),
                )
                return
            close_px = fill_price
            if close_px is None and intent.payload.get("market_price"):
                close_px = D(str(intent.payload["market_price"]))
            if close_px is None:
                return
            await self._close_cycle(
                session,
                cycle,
                close_px,
                ledger,
                reason=str(intent.payload.get("close_reason") or "take_profit"),
            )
        elif intent.kind == IntentKind.DROP_WATCH:
            cycle = await session.get(StrategyCycle, intent.payload["cycle_id"])
            if cycle is not None and cycle.status in {
                CycleStatus.WATCHING.value,
                CycleStatus.IDLE.value,
                CycleStatus.ENTRY_PENDING.value,
            } and D(str(cycle.position_contracts)) == ZERO:
                if self.executor is not None:
                    safe = await self.executor.cancel_entry_orders(session, cycle)
                    if not safe or await self.executor.has_working_entry_orders(session, cycle):
                        await rebuild_cycle_from_open_orders(session, cycle)
                        if D(str(cycle.position_contracts or "0")) > ZERO:
                            cycle.status = CycleStatus.OPEN.value
                            cycle.closed_at = None
                            return created
                        await self._event(
                            session,
                            "entry_cancel_already_filled",
                            inst_id=cycle.inst_id,
                            cycle_id=cycle.id,
                            reason="撤销挂单未完成或发现已成交，保留周期，禁止本地空关",
                            payload={"reason_code": intent.payload.get("reason_code")},
                        )
                        return created
                cycle.status = CycleStatus.CLOSED.value
                cycle.close_reason = (
                    intent.payload.get("reason_code") or "dropped_from_ranking_no_position"
                )
                cycle.closed_at = now
        return created

    async def _paper_fill_level(
        self,
        session: AsyncSession,
        cycle: StrategyCycle,
        level_number: int,
        price: Decimal,
        contracts: Decimal,
        notional: Decimal,
        ledger: StrategyLedger,
        instruments: dict,
        theoretical: bool,
    ) -> None:
        level = await session.scalar(
            select(WaveLevel).where(
                WaveLevel.cycle_id == cycle.id,
                WaveLevel.level_number == level_number,
            )
        )
        if level is None or level.status == "FILLED":
            return
        fee_ratio = D(self.config.taker_fee_pct) / D("100")
        fee = notional * fee_ratio
        level.status = "FILLED"
        level.trigger_price = price
        level.order_price = price
        level.fill_avg_price = price
        level.target_contracts = contracts
        level.filled_contracts = contracts
        level.triggered_at = utcnow()
        level.filled_at = utcnow()
        fill_id = f"{'TH' if theoretical else 'PAPER'}-{cycle.short_id}-L{level_number:02d}-{uuid4().hex[:8]}"
        pos_side = trade_side(cycle.direction)
        open_side = "sell" if pos_side == "short" else "buy"
        session.add(
            Fill(
                fill_id=fill_id,
                inst_id=cycle.inst_id,
                side=open_side,
                position_side=pos_side,
                price=price,
                size=contracts,
                fee=fee,
                fee_currency="USDT",
                realized_pnl=ZERO,
                fill_time=utcnow(),
                client_order_id=None,
                raw_response_json={
                    "theoretical": theoretical,
                    "phase": self.config.execution_phase,
                    "notional": str(notional),
                },
            )
        )
        cycle.position_contracts = D(str(cycle.position_contracts)) + contracts
        cycle.current_level = level_number
        cycle.status = CycleStatus.OPEN.value
        cycle.total_fee = D(str(cycle.total_fee)) + fee
        lots = await self._lots(session, cycle)
        from app.strategy.take_profit import weighted_average_price, calculate_take_profit

        if lots:
            avg = weighted_average_price(lots)
            cycle.average_price = avg
            tp = calculate_take_profit(
                mode=self.config.take_profit_mode,
                lots=lots,
                target_pct=D(self.config.take_profit_target_pct),
                target_net_pct=D(self.config.take_profit_target_net_pct),
                taker_fee_pct=D(self.config.taker_fee_pct),
                level_prices=[D(str(lv.target_price)) for lv in (await session.scalars(
                    select(WaveLevel).where(WaveLevel.cycle_id == cycle.id).order_by(WaveLevel.level_number)
                )).all()],
                current_filled_level=level_number,
                short=is_short(cycle.direction),
            )
            cycle.take_profit_price = tp.price
        ledger.total_fee = D(str(ledger.total_fee)) + fee

    async def _close_cycle(
        self,
        session: AsyncSession,
        cycle: StrategyCycle,
        price: Decimal,
        ledger: StrategyLedger,
        reason: str = "take_profit",
    ) -> None:
        lots = await self._lots(session, cycle)
        if not lots:
            cycle.status = CycleStatus.CLOSED.value
            cycle.close_reason = "take_profit_no_position"
            cycle.closed_at = utcnow()
            return
        from app.strategy.take_profit import total_open_notional, weighted_average_price

        avg = weighted_average_price(lots)
        open_n = total_open_notional(lots)
        close_n = open_n / avg * price
        close_fee = close_n * (D(self.config.taker_fee_pct) / D("100"))
        # 多：close - open；空：open - close
        gross = open_n - close_n if is_short(cycle.direction) else close_n - open_n
        pos_side = trade_side(cycle.direction)
        close_side = "buy" if pos_side == "short" else "sell"
        session.add(
            Fill(
                fill_id=f"TP-{cycle.short_id}-{uuid4().hex[:8]}",
                inst_id=cycle.inst_id,
                side=close_side,
                position_side=pos_side,
                price=price,
                size=D(str(cycle.position_contracts)),
                fee=close_fee,
                fee_currency="USDT",
                realized_pnl=gross,
                fill_time=utcnow(),
                raw_response_json={"phase": self.config.execution_phase, "notional": str(close_n)},
            )
        )
        cycle.realized_pnl = D(str(cycle.realized_pnl)) + gross
        cycle.total_fee = D(str(cycle.total_fee)) + close_fee
        cycle.position_contracts = ZERO
        cycle.status = CycleStatus.CLOSED.value
        cycle.close_reason = keep_forced_close(cycle.close_reason, reason)
        if cycle.close_reason == FORCED_CLOSE:
            remember_forced_close(ledger, cycle.inst_id)
        cycle.closed_at = utcnow()
        ledger.realized_pnl = D(str(ledger.realized_pnl)) + gross
        ledger.total_fee = D(str(ledger.total_fee)) + close_fee
        ledger.unrealized_pnl = ZERO
        recompute_ledger_equity(ledger)
        ledger.available_equity = ledger.current_equity
        if D(str(ledger.current_equity)) > D(str(ledger.peak_equity)):
            ledger.peak_equity = ledger.current_equity
        dd = drawdown(D(str(ledger.current_equity)), D(str(ledger.peak_equity)))
        if dd < D(str(ledger.max_drawdown)):
            ledger.max_drawdown = dd

    async def _lots(self, session: AsyncSession, cycle: StrategyCycle) -> list[PositionLot]:
        from app.strategy.contract_size import InstrumentSpec, notional_of

        fills = (
            await session.scalars(
                select(Fill)
                .join(Order, Fill.order_id == Order.id)
                .where(
                    Order.cycle_id == cycle.id,
                    Fill.side == ("sell" if is_short(cycle.direction) else "buy"),
                )
            )
        ).all()
        inst = await session.get(InstrumentMetadata, cycle.inst_id)
        spec = None
        if inst is not None:
            spec = InstrumentSpec(
                inst_id=inst.inst_id,
                ct_val=D(inst.ct_val),
                ct_mult=D(inst.ct_mult),
                ct_type=inst.ct_type or "linear",
                lot_sz=D(inst.lot_sz),
                min_sz=D(inst.min_sz),
                tick_sz=D(inst.tick_sz),
            )
        levels = (
            await session.scalars(
                select(WaveLevel).where(
                    WaveLevel.cycle_id == cycle.id, WaveLevel.status == "FILLED"
                )
            )
        ).all()
        lots: list[PositionLot] = []
        for lv in levels:
            px = D(str(lv.fill_avg_price or lv.target_price))
            sz = D(str(lv.filled_contracts))
            n = notional_of(sz, px, spec) if spec is not None else px * sz
            lots.append(PositionLot(price=px, contracts=sz, fee=ZERO, notional=n))
        fee_sum = ZERO
        for fill in fills:
            open_side = "sell" if is_short(cycle.direction) else "buy"
            if fill.fill_time >= cycle.started_at and fill.side == open_side:
                if cycle.closed_at and fill.fill_time > cycle.closed_at:
                    continue
                fee_sum += D(str(fill.fee))
        if lots:
            lots[0] = PositionLot(
                price=lots[0].price,
                contracts=lots[0].contracts,
                fee=fee_sum,
                notional=lots[0].notional,
            )
        return lots

    async def _refresh_ledger(
        self,
        session: AsyncSession,
        ledger: StrategyLedger,
        marks: dict[str, Decimal],
    ) -> None:
        open_cycles = (
            await session.scalars(
                select(StrategyCycle).where(
                    StrategyCycle.status == CycleStatus.OPEN.value,
                    StrategyCycle.ledger_id == ledger.id,
                )
            )
        ).all()
        unreal = ZERO
        notional = ZERO
        margin = ZERO
        for cycle in open_cycles:
            if not cycle.average_price or D(str(cycle.position_contracts)) <= ZERO:
                continue
            mark = marks.get(cycle.inst_id) or D(str(cycle.average_price))
            avg = D(str(cycle.average_price))
            qty = D(str(cycle.position_contracts))
            cycle.mark_price = mark
            inst = await session.get(InstrumentMetadata, cycle.inst_id)
            spec = None
            if inst is not None:
                spec = InstrumentSpec(
                    inst_id=inst.inst_id,
                    ct_val=D(inst.ct_val),
                    ct_mult=D(inst.ct_mult),
                    ct_type=inst.ct_type or "linear",
                    lot_sz=D(inst.lot_sz),
                    min_sz=D(inst.min_sz),
                    tick_sz=D(inst.tick_sz),
                )
                pos_notional = notional_of(qty, avg, spec)
                mark_notional = notional_of(qty, mark, spec)
            else:
                pos_notional = avg * qty
                mark_notional = mark * qty
            notional += mark_notional
            piece = unrealized_usdt(
                average=avg, mark=mark, contracts=qty, spec=spec, short=is_short(cycle.direction)
            )
            if piece is not None:
                unreal += piece
            margin += pos_notional / D(self.config.leverage)
        ledger.unrealized_pnl = unreal
        ledger.position_notional = notional
        ledger.used_margin = margin
        recompute_ledger_equity(ledger)
        ledger.available_equity = D(str(ledger.current_equity)) - margin
        last = await session.scalar(
            select(EquitySnapshot)
            .where(EquitySnapshot.ledger_id == ledger.id)
            .order_by(EquitySnapshot.captured_at.desc())
            .limit(1)
        )
        now = utcnow()
        bucket = current_closed_candle_open(now)
        last_bucket = current_closed_candle_open(last.captured_at) if last is not None else None
        if last is None or last_bucket != bucket:
            session.add(
                EquitySnapshot(
                    ledger_id=ledger.id,
                    equity=ledger.current_equity,
                    realized_equity=(
                        D(str(ledger.initial_equity))
                        + D(str(ledger.realized_pnl))
                        - D(str(ledger.total_fee))
                        - D(str(ledger.total_liquidation_fee or 0))
                        + D(str(ledger.total_funding))
                    ),
                    unrealized_pnl=ledger.unrealized_pnl,
                    drawdown=drawdown(D(str(ledger.current_equity)), D(str(ledger.peak_equity))),
                    used_margin=margin,
                )
            )

    async def _latest_ranks(
        self,
        session: AsyncSession,
        min_quote: Decimal | None = None,
        skip_ids: set[str] | None = None,
    ) -> dict[str, int]:
        snapshot = await session.scalar(
            select(RankingSnapshot).order_by(RankingSnapshot.scanned_at.desc()).limit(1)
        )
        if snapshot is None:
            return {}
        rows = (
            await session.scalars(
                select(RankingItem).where(RankingItem.snapshot_id == snapshot.id)
            )
        ).all()
        ordered = sorted(
            (row for row in rows if not is_excluded_inst(row.inst_id)),
            key=lambda row: int(row.rank),
        )
        if min_quote is not None and min_quote > ZERO:
            max_chg = self._max_abs_change()
            ordered = [
                row
                for row in ordered
                if is_liquid_enough(D(str(row.quote_volume_est)), min_quote)
                and is_sane_change_24h(D(str(row.change_24h)), max_chg)
            ]
        blocked = skip_ids or set()
        if blocked:
            ordered = [row for row in ordered if row.inst_id not in blocked]
        blocked_open = await self._blocked_open_type_inst_ids(session)
        if blocked_open:
            ordered = [row for row in ordered if row.inst_id not in blocked_open]
        return {row.inst_id: idx for idx, row in enumerate(ordered, start=1)}

    async def _blocked_open_type_inst_ids(self, session: AsyncSession) -> set[str]:
        rows = (await session.scalars(select(InstrumentMetadata))).all()
        out: set[str] = set()
        for row in rows:
            raw = row.raw_json if isinstance(row.raw_json, dict) else {}
            if not is_tradable_open_type(raw.get("openType")):
                out.add(row.inst_id)
        return out

    async def _cycle_state(
        self,
        session: AsyncSession,
        row: StrategyCycle,
        ranks: dict[str, int] | None = None,
    ) -> CycleState:
        levels = (
            await session.scalars(
                select(WaveLevel)
                .where(WaveLevel.cycle_id == row.id)
                .order_by(WaveLevel.level_number)
            )
        ).all()
        filled = {lv.level_number for lv in levels if lv.status == "FILLED"}
        pending_orders = (
            await session.scalars(
                select(Order).where(
                    Order.cycle_id == row.id,
                    Order.status.in_(["SUBMITTING", "SUBMITTED", "PARTIALLY_FILLED", "FILLED", "UNKNOWN"]),
                )
            )
        ).all()
        level_by_id = {lv.id: lv.level_number for lv in levels}
        blocked = {
            level_by_id[order.level_id]
            for order in pending_orders
            if order.level_id and order.level_id in level_by_id
        }
        lots = await self._lots(session, row)
        fill_times = [lv.filled_at for lv in levels if lv.status == "FILLED" and lv.filled_at is not None]
        opened_at = min(fill_times) if fill_times else None
        if opened_at is None and row.status == CycleStatus.OPEN.value:
            opened_at = row.started_at
        return CycleState(
            cycle_id=row.id,
            short_id=row.short_id,
            inst_id=row.inst_id,
            status=CycleStatus(row.status),
            anchor_price=D(str(row.anchor_price)),
            levels=[
                WaveLevelQuote(level_number=lv.level_number, target_price=D(str(lv.target_price)))
                for lv in levels
            ],
            filled_levels=filled,
            lots=lots,
            take_profit_price=D(str(row.take_profit_price)) if row.take_profit_price is not None else None,
            entry_rank=row.entry_rank or 0,
            entry_change_24h=D(str(row.entry_change_24h or "0")),
            in_ranking=(
                True
                if is_universe_entry(self.config)
                else (ranks.get(row.inst_id, 999) <= self.config.ranking_limit if ranks else True)
            ),
            blocked_levels=blocked,
            config_snapshot=row.config_snapshot_json,
            trail_armed=bool(row.trail_armed),
            trail_high=D(str(row.trail_high)) if row.trail_high is not None else None,
            trail_stop_price=D(str(row.trail_stop_price)) if row.trail_stop_price is not None else None,
            opened_at=opened_at,
            watch_started_at=row.started_at,
            direction=trade_side(row.direction),
        )

    async def _load_active_cycles(self, session: AsyncSession) -> list[CycleState]:
        ledger = await self._ledger(session)
        rows = (
            await session.scalars(
                select(StrategyCycle).where(
                    StrategyCycle.status.notin_(["CLOSED"]),
                    StrategyCycle.ledger_id == ledger.id,
                )
            )
        ).all()
        return [await self._cycle_state(session, row) for row in rows]

    async def _upsert_instruments(self, session: AsyncSession, instruments: dict[str, dict]) -> None:
        for inst_id, item in instruments.items():
            row = await session.get(InstrumentMetadata, inst_id)
            payload = dict(
                inst_type=item.get("instType") or "SWAP",
                base_ccy=item.get("baseCcy") or "",
                quote_ccy=item.get("quoteCcy") or "",
                settle_ccy=item.get("settleCcy") or "",
                ct_val=item.get("ctVal") or "0",
                ct_mult=item.get("ctMult") or "1",
                ct_type=item.get("ctType") or "linear",
                lot_sz=item.get("lotSz") or "1",
                min_sz=item.get("minSz") or "1",
                tick_sz=item.get("tickSz") or "0.0001",
                max_lmt_sz=item.get("maxLmtSz"),
                max_mkt_sz=item.get("maxMktSz"),
                state=item.get("state") or "",
                list_time=item.get("listTime"),
                exp_time=item.get("expTime"),
                raw_json=item,
            )
            if row is None:
                session.add(InstrumentMetadata(inst_id=inst_id, **payload))
            else:
                for key, value in payload.items():
                    setattr(row, key, value)

    async def _ledger(self, session: AsyncSession) -> StrategyLedger:
        row = await session.scalar(
            select(StrategyLedger).where(StrategyLedger.name == self.config.strategy_name)
        )
        if row is None:
            initial = D(self.config.ledger_initial_equity_usdt)
            row = StrategyLedger(
                name=self.config.strategy_name,
                initial_equity=initial,
                current_equity=initial,
                available_equity=initial,
                peak_equity=initial,
            )
            session.add(row)
            await session.flush()
        return row

    async def _control(self, session: AsyncSession) -> ControlState:
        row = await session.get(ControlState, "global")
        if row is None:
            row = ControlState(id="global", trading_env="demo")
            session.add(row)
            await session.flush()
        return row

    async def _event(
        self,
        session: AsyncSession,
        event: str,
        reason: str,
        payload: dict,
        inst_id: str | None = None,
        cycle_id: str | None = None,
    ) -> None:
        session.add(
            StrategyEvent(
                event=event,
                inst_id=None if inst_id == "*" else inst_id,
                cycle_id=cycle_id,
                payload_json=payload,
                reason=reason,
            )
        )
