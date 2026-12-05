from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from uuid import uuid4

from app.config.loader import StrategyConfig
from app.strategy.mnq_structure import StructureSignal
from app.core.decimal_utils import D, ONE, ZERO, pct_to_ratio
from app.ranking.engine import RankingCandidate, is_excluded_inst
from app.strategy.contract_size import InstrumentSpec, contracts_from_notional
from app.core.decimal_utils import quantize_to_step
from app.strategy.direction import is_short
from app.strategy.level_calculator import (
    WaveLevelQuote,
    build_wave_levels,
    crossed_unfilled_levels,
)
from app.strategy.position_sizer import quote_position_size
from app.strategy.state_machine import CycleStatus
from app.strategy.take_profit import (
    PositionLot,
    calculate_take_profit,
    estimated_liq_price,
    stop_price_from_average,
    stop_price_from_last_fill,
    trailing_stop_price,
    weighted_average_price,
)


class IntentKind(StrEnum):
    CREATE_CYCLE = "create_cycle"
    FILL_LEVEL = "fill_level"
    UPDATE_TAKE_PROFIT = "update_take_profit"
    UPDATE_TRAIL = "update_trail"
    CLOSE_CYCLE = "close_cycle"
    DROP_WATCH = "drop_watch"
    PAUSE_AND_ALERT = "pause_and_alert"
    SKIP = "skip"


@dataclass(slots=True)
class Intent:
    kind: IntentKind
    inst_id: str
    reason: str
    payload: dict = field(default_factory=dict)


@dataclass(slots=True)
class CycleState:
    cycle_id: str
    short_id: str
    inst_id: str
    status: CycleStatus
    anchor_price: Decimal
    levels: list[WaveLevelQuote]
    filled_levels: set[int]
    lots: list[PositionLot]
    take_profit_price: Decimal | None
    entry_rank: int
    entry_change_24h: Decimal
    in_ranking: bool = True
    blocked_levels: set[int] = field(default_factory=set)
    config_snapshot: dict = field(default_factory=dict)
    trail_armed: bool = False
    trail_high: Decimal | None = None
    trail_stop_price: Decimal | None = None
    opened_at: datetime | None = None
    watch_started_at: datetime | None = None
    direction: str = ""

    def current_filled(self) -> int:
        return len(self.filled_levels)


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _pullback_trigger(
    anchor: Decimal,
    pullback_pct: Decimal,
    spec: InstrumentSpec,
    rounding: str,
    *,
    short: bool = False,
) -> Decimal:
    """做多等回踩 / 做空等反弹。触发价必须落在 tickSz 上。"""
    if short:
        raw = anchor * (ONE + pct_to_ratio(pullback_pct))
        mode = "ceil" if rounding == "floor" else rounding
    else:
        raw = anchor * (ONE - pct_to_ratio(pullback_pct))
        mode = rounding
    return quantize_to_step(raw, spec.tick_sz, mode)


def _positive_step(value: object, default: str) -> Decimal:
    try:
        step = D(value if value not in (None, "") else default)
    except (TypeError, ValueError):
        step = D(default)
    return step if step > ZERO else D(default)


def _spec_from_instrument(inst: dict) -> InstrumentSpec:
    max_mkt = inst.get("maxMktSz") or None
    return InstrumentSpec(
        inst_id=inst["instId"],
        ct_val=_positive_step(inst.get("ctVal"), "1"),
        ct_mult=_positive_step(inst.get("ctMult"), "1"),
        ct_type=inst.get("ctType") or "linear",
        lot_sz=_positive_step(inst.get("lotSz"), "1"),
        min_sz=_positive_step(inst.get("minSz"), "1"),
        tick_sz=_positive_step(inst.get("tickSz"), "0.0001"),
        max_mkt_sz=D(max_mkt) if max_mkt else None,
    )


def _decimal_text(value: Decimal) -> str:
    """Serialize prices without float artefacts or unnecessary trailing zeroes."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


class StrategyEngine:
    """实时与回放共用的策略引擎。不直接发 HTTP。"""

    def __init__(self, config: StrategyConfig) -> None:
        self.config = config

    def _short(self, cycle: CycleState | None = None) -> bool:
        if cycle is not None:
            raw = cycle.direction or (cycle.config_snapshot or {}).get("cycle_direction")
            if raw:
                return is_short(str(raw))
        return is_short(self.config.direction)

    def _short_on_pullback(self, cycle: CycleState | None = None) -> bool:
        """做空是否按价跌回调开仓（镜像做多回踩）。默认 False = 等反弹。"""
        if cycle is not None:
            snap = cycle.config_snapshot or {}
            if "short_on_pullback" in snap:
                return bool(snap["short_on_pullback"])
        return bool(self.config.short_on_pullback)

    def _wait_bounce(self, cycle: CycleState | None = None) -> bool:
        """做空默认等反弹；short_on_pullback 时改等回调。做多始终等回踩。"""
        return self._short(cycle) and not self._short_on_pullback(cycle)

    def on_ranking(
        self,
        ranked: list[RankingCandidate],
        cycles: list[CycleState],
        instruments: dict[str, dict],
        equity: Decimal,
        stop_new_entries: bool,
        ws_ok: bool,
        hold_ranked: list[RankingCandidate] | None = None,
        last_by_inst: dict[str, Decimal] | None = None,
        protect_hold_ids: set[str] | None = None,
        banned_inst_ids: set[str] | None = None,
    ) -> list[Intent]:
        intents: list[Intent] = []
        entry_ids = {item.inst_id for item in ranked if not is_excluded_inst(item.inst_id)}
        hold_list = hold_ranked if hold_ranked is not None else ranked
        hold_ids = {item.inst_id for item in hold_list if not is_excluded_inst(item.inst_id)}
        protect_ids = {inst for inst in (protect_hold_ids or set()) if not is_excluded_inst(inst)}
        banned = {
            inst
            for inst in (banned_inst_ids or set())
            if not is_excluded_inst(inst)
        }
        if not self.config.skip_after_liquidation:
            banned = set()
        prices = dict(last_by_inst or {})
        for item in list(ranked) + list(hold_list):
            prices.setdefault(item.inst_id, item.last)
        active_by_inst = {c.inst_id: c for c in cycles if c.status not in {CycleStatus.CLOSED}}

        for cycle in cycles:
            if cycle.status in {CycleStatus.CLOSED}:
                continue
            excluded = is_excluded_inst(cycle.inst_id)
            has_exposure = (
                bool(cycle.lots)
                or cycle.current_filled() > 0
                or cycle.status == CycleStatus.ENTRY_PENDING
            )
            if not excluded and cycle.inst_id in banned:
                cycle.in_ranking = False
                if not has_exposure and cycle.status in {
                    CycleStatus.WATCHING,
                    CycleStatus.IDLE,
                    CycleStatus.ENTRY_PENDING,
                }:
                    intents.append(
                        Intent(
                            IntentKind.DROP_WATCH,
                            cycle.inst_id,
                            "该策略已强平过此币，停止观察",
                            {"cycle_id": cycle.cycle_id},
                        )
                    )
                continue
            if not excluded and cycle.inst_id in hold_ids:
                cycle.in_ranking = cycle.inst_id in entry_ids
                continue
            has_exposure = (
                bool(cycle.lots)
                or cycle.current_filled() > 0
                or cycle.status == CycleStatus.ENTRY_PENDING
            )
            if not excluded and has_exposure and cycle.inst_id in protect_ids:
                cycle.in_ranking = False
                continue
            cycle.in_ranking = False
            last_px = prices.get(cycle.inst_id)
            if (
                cycle.status in {CycleStatus.WATCHING, CycleStatus.IDLE, CycleStatus.ENTRY_PENDING}
                and cycle.current_filled() == 0
                and not cycle.lots
            ):
                reason = "测试币，停止观察" if excluded else "掉出前十且没有持仓，停止观察"
                intents.append(
                    Intent(
                        IntentKind.DROP_WATCH,
                        cycle.inst_id,
                        reason,
                        {"cycle_id": cycle.cycle_id},
                    )
                )
            elif cycle.lots or cycle.current_filled() > 0:
                reason = "测试币禁止交易，市价平仓" if excluded else "跌出涨幅榜前十，市价收手"
                payload = {
                    "cycle_id": cycle.cycle_id,
                    "close_reason": "dropped_from_ranking",
                    "excluded": excluded,
                }
                if last_px is not None:
                    payload["market_price"] = str(last_px)
                    payload["mark_price"] = str(last_px)
                intents.append(
                    Intent(IntentKind.CLOSE_CYCLE, cycle.inst_id, reason, payload)
                )

        if not self.config.enabled:
            return intents + [
                Intent(IntentKind.SKIP, "*", "策略未通过独立验证，禁止新增开仓", {})
            ]
        if stop_new_entries:
            return intents + [
                Intent(IntentKind.SKIP, "*", "风控：停止新增开仓", {})
            ]
        if not ws_ok and self.config.execution_phase == "demo_order":
            return intents + [
                Intent(IntentKind.SKIP, "*", "WebSocket 断线，暂停新增订单", {})
            ]

        active_count = len([c for c in cycles if c.status not in {CycleStatus.CLOSED, CycleStatus.IDLE}])
        for item in ranked:
            if is_excluded_inst(item.inst_id):
                intents.append(Intent(IntentKind.SKIP, item.inst_id, "测试币不交易", {}))
                continue
            min_quote = D(self.config.ranking_min_quote_volume_usdt)
            if min_quote > ZERO and item.quote_volume_est < min_quote:
                intents.append(
                    Intent(
                        IntentKind.SKIP,
                        item.inst_id,
                        f"估算成交额低于 {min_quote} U，跳过开仓",
                        {"quote_volume_est": str(item.quote_volume_est)},
                    )
                )
                continue
            min_change = D(self.config.entry_min_change_24h_pct)
            if min_change > ZERO and item.change_24h < min_change:
                intents.append(
                    Intent(
                        IntentKind.SKIP,
                        item.inst_id,
                        f"24h 涨幅低于入场门槛 {min_change}%",
                        {"change_24h": str(item.change_24h)},
                    )
                )
                continue
            max_change = D(self.config.entry_max_change_24h_pct)
            if max_change > ZERO and item.change_24h > max_change:
                intents.append(
                    Intent(
                        IntentKind.SKIP,
                        item.inst_id,
                        f"24h 涨幅高于入场上限 {max_change}%",
                        {"change_24h": str(item.change_24h)},
                    )
                )
                continue
            if item.inst_id in banned:
                intents.append(
                    Intent(
                        IntentKind.SKIP,
                        item.inst_id,
                        "该策略已强平过此币，不再开仓",
                        {},
                    )
                )
                continue
            existing = active_by_inst.get(item.inst_id)
            if existing is not None:
                if not self.config.allow_multiple_active_cycles_per_instrument:
                    intents.append(
                        Intent(
                            IntentKind.SKIP,
                            item.inst_id,
                            "同币已有活动周期，禁止因再次入榜重复开第一档",
                            {"cycle_id": existing.cycle_id},
                        )
                    )
                continue
            if (
                self.config.max_active_instruments > 0
                and active_count >= self.config.max_active_instruments
            ):
                intents.append(
                    Intent(
                        IntentKind.SKIP,
                        item.inst_id,
                        "超过 max_active_instruments",
                        {},
                    )
                )
                continue
            instrument = instruments.get(item.inst_id)
            if instrument is None:
                intents.append(Intent(IntentKind.SKIP, item.inst_id, "缺少合约配置", {}))
                continue
            if self.config.entry_mode not in {"immediate_on_rank", "pullback_on_rank"}:
                intents.append(
                    Intent(
                        IntentKind.SKIP,
                        item.inst_id,
                        f"entry.mode={self.config.entry_mode} 为待验证规则，当前未自动开仓",
                        {"hypothesis": True},
                    )
                )
                continue
            defer_entry = self.config.entry_mode == "pullback_on_rank"
            cycle_id = str(uuid4())
            short_id = cycle_id.replace("-", "")[:6].upper()
            spec = _spec_from_instrument(instrument)
            levels = build_wave_levels(
                item.last,
                D(self.config.wave_gap_pct),
                self.config.max_levels,
                self.config.wave_calculation_mode,
                spec.tick_sz,
                self.config.price_rounding,
            )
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
            contracts = contracts_from_notional(
                size.notional, item.last, spec, D(self.config.leverage)
            )
            wait_bounce = self._wait_bounce()
            pullback_px = _pullback_trigger(
                item.last,
                D(self.config.pullback_pct),
                spec,
                self.config.price_rounding,
                short=wait_bounce,
            )
            if defer_entry and wait_bounce:
                reason = (
                    "进入第4-10名后先观察，反弹再开空"
                    if self.config.ranking_skip
                    else "进入前三后先观察，反弹再开空"
                )
            elif defer_entry and self._short():
                reason = (
                    "进入第4-10名后先观察，回调再开空"
                    if self.config.ranking_skip
                    else "进入前三后先观察，回调再开空"
                )
            elif defer_entry:
                reason = (
                    "进入第4-10名后先观察，回踩再开仓"
                    if self.config.ranking_skip
                    else "进入前三后先观察，回踩再开仓"
                )
            else:
                reason = (
                    "币种首次进入涨幅榜，按 immediate_on_rank 开空"
                    if self._short()
                    else "币种首次进入涨幅榜且无活动周期，按待验证规则 immediate_on_rank 开仓"
                )
            intents.append(
                Intent(
                    IntentKind.CREATE_CYCLE,
                    item.inst_id,
                    reason,
                    {
                        "cycle_id": cycle_id,
                        "short_id": short_id,
                        "direction": "short" if self._short() else "long",
                        "anchor_price": str(item.last),
                        "pullback_price": str(pullback_px),
                        "defer_entry": defer_entry,
                        "entry_rank": ranked.index(item) + 1,
                        "entry_change_24h": str(item.change_24h),
                        "levels": [
                            {"level": lv.level_number, "target_price": str(lv.target_price)}
                            for lv in levels
                        ],
                        "target_notional": str(size.notional),
                        "target_margin": str(size.margin),
                        "contracts": str(contracts.contracts),
                        "rejected": contracts.rejected,
                        "reject_reason": contracts.reason,
                        "sizing_mode": self.config.sizing_mode,
                        "hypothesis": True,
                        "config_snapshot": self.config.snapshot(),
                    },
                )
            )
            active_count += 1
        return intents

    def create_structure_cycle(
        self,
        inst_id: str,
        last: Decimal,
        instrument: dict,
        equity: Decimal,
        signal: StructureSignal,
    ) -> Intent:
        cycle_id = str(uuid4())
        short_id = cycle_id.replace("-", "")[:6].upper()
        spec = _spec_from_instrument(instrument)
        size = quote_position_size(
            mode=self.config.sizing_mode,
            equity=equity,
            leverage=D(self.config.leverage),
            margin_pct_per_level=D(self.config.margin_pct_per_level),
            fixed_margin_usdt=D(self.config.fixed_margin_usdt),
            fixed_notional_usdt=D(self.config.fixed_notional_usdt),
            total_margin_pct=D(self.config.total_margin_pct),
            ranking_limit=max(self.config.ranking_limit, 1),
        )
        contracts = contracts_from_notional(size.notional, last, spec, D(self.config.leverage))
        snap = self.config.snapshot()
        style = getattr(signal, "order_style", "market") or "market"
        last_f = float(last)
        entry_f = float(signal.entry)
        is_short_sig = signal.direction == "short"
        if style == "limit":
            through = last_f >= entry_f if is_short_sig else last_f <= entry_f
        elif style == "stop":
            through = last_f <= entry_f if is_short_sig else last_f >= entry_f
        else:
            through = True
        defer = style in {"limit", "stop"} and not through
        signal_entry = D(str(signal.entry))
        signal_stop = D(str(signal.stop))
        effective_entry = signal_entry if defer else D(str(last))
        stop_mult = D(self.config.structure_stop_multiplier)
        target_r = D(self.config.structure_target_r)
        if stop_mult <= ZERO:
            stop_mult = ONE
        if target_r <= ZERO:
            target_r = ONE
        effective_stop = effective_entry + (signal_stop - signal_entry) * stop_mult
        risk = abs(effective_entry - effective_stop)
        effective_target = (
            effective_entry - target_r * risk
            if is_short_sig
            else effective_entry + target_r * risk
        )
        fill_px = _decimal_text(signal_entry) if defer else _decimal_text(D(str(last)))
        snap["cycle_direction"] = signal.direction
        snap["signal_kind"] = signal.kind
        snap["signal_reason"] = signal.reason
        snap["signal_entry_price"] = _decimal_text(signal_entry)
        snap["signal_raw_stop_price"] = _decimal_text(signal_stop)
        snap["signal_stop_price"] = _decimal_text(effective_stop)
        snap["signal_take_profit_price"] = _decimal_text(effective_target)
        snap["signal_target_r"] = _decimal_text(target_r)
        snap["signal_stop_multiplier"] = _decimal_text(stop_mult)
        snap["signal_order_style"] = style
        return Intent(
            IntentKind.CREATE_CYCLE,
            inst_id,
            signal.reason,
            {
                "cycle_id": cycle_id,
                "short_id": short_id,
                "direction": signal.direction,
                "anchor_price": str(last),
                "pullback_price": fill_px,
                "defer_entry": defer,
                "entry_rank": 0,
                "entry_change_24h": "0",
                # 保留信号原始字符串格式（例如测试/审计中的 101.0），而
                # 配置快照中的风险价格使用规范化十进制，避免浮点尾数。
                "levels": [{"level": 1, "target_price": str(signal.entry) if defer else fill_px}],
                "target_notional": str(size.notional),
                "target_margin": str(size.margin),
                "contracts": str(contracts.contracts),
                "rejected": contracts.rejected,
                "reject_reason": contracts.reason,
                "sizing_mode": self.config.sizing_mode,
                "hypothesis": True,
                "config_snapshot": snap,
            },
        )

    def create_bias_cycle(
        self,
        inst_id: str,
        last: Decimal,
        instrument: dict,
        equity: Decimal,
        *,
        direction: str,
        kind: str,
        reason: str,
        bias_pct: Decimal,
        sma: Decimal,
        opened_bar_ts: int = 0,
    ) -> Intent:
        cycle_id = str(uuid4())
        short_id = cycle_id.replace("-", "")[:6].upper()
        spec = _spec_from_instrument(instrument)
        short = is_short(direction)
        levels = build_wave_levels(
            last,
            D(self.config.wave_gap_pct),
            self.config.max_levels,
            self.config.wave_calculation_mode,
            spec.tick_sz,
            self.config.price_rounding,
            short=short,
        )
        size = quote_position_size(
            mode=self.config.sizing_mode,
            equity=equity,
            leverage=D(self.config.leverage),
            margin_pct_per_level=D(self.config.margin_pct_per_level),
            fixed_margin_usdt=D(self.config.fixed_margin_usdt),
            fixed_notional_usdt=D(self.config.fixed_notional_usdt),
            total_margin_pct=D(self.config.total_margin_pct),
            ranking_limit=max(self.config.ranking_limit, 1),
        )
        contracts = contracts_from_notional(size.notional, last, spec, D(self.config.leverage))
        snap = self.config.snapshot()
        snap["cycle_direction"] = "short" if short else "long"
        snap["signal_kind"] = kind
        snap["signal_reason"] = reason
        snap["signal_order_style"] = "market"
        snap["bias_pct"] = _decimal_text(bias_pct)
        snap["bias_sma"] = _decimal_text(sma)
        snap["bias_opened_bar_ts"] = int(opened_bar_ts or 0)
        snap["bias_persist_streak"] = 0
        snap["bias_persist_last_bar_ts"] = 0
        fill_px = _decimal_text(last)
        return Intent(
            IntentKind.CREATE_CYCLE,
            inst_id,
            reason,
            {
                "cycle_id": cycle_id,
                "short_id": short_id,
                "direction": "short" if short else "long",
                "anchor_price": str(last),
                "pullback_price": fill_px,
                "defer_entry": False,
                "entry_rank": 0,
                "entry_change_24h": "0",
                "levels": [
                    {"level": lv.level_number, "target_price": str(lv.target_price)}
                    for lv in levels
                ],
                "target_notional": str(size.notional),
                "target_margin": str(size.margin),
                "contracts": str(contracts.contracts),
                "rejected": contracts.rejected,
                "reject_reason": contracts.reason,
                "sizing_mode": self.config.sizing_mode,
                "hypothesis": True,
                "config_snapshot": snap,
            },
        )

    def on_price(
        self,
        cycle: CycleState,
        market_price: Decimal,
        mark_price: Decimal,
        instrument: dict,
        equity: Decimal,
        now: datetime | None = None,
    ) -> list[Intent]:
        intents: list[Intent] = []
        if cycle.status in {CycleStatus.CLOSED, CycleStatus.PAUSED, CycleStatus.ERROR}:
            return intents
        if cycle.status == CycleStatus.WATCHING:
            snap = cycle.config_snapshot or {}
            if snap.get("signal_kind"):
                return self._structure_pending_entry(
                    cycle, market_price, mark_price, instrument, equity
                )
            return self._pullback_entry_intents(
                cycle, market_price, mark_price, instrument, equity, now
            )
        if cycle.status == CycleStatus.ENTRY_PENDING and not cycle.lots:
            expired = self._pullback_timeout_intent(cycle, now)
            return [expired] if expired is not None else []

        filled = set(cycle.filled_levels) | set(getattr(cycle, "blocked_levels", set()) or set())
        if cycle.status == CycleStatus.OPEN and cycle.lots:
            expired = self._max_hold_intent(cycle, market_price, mark_price, now)
            if expired is not None:
                return [expired]
        if cycle.status == CycleStatus.OPEN and cycle.lots and not cycle.trail_armed:
            stop_px = self._effective_stop_price(cycle)
            if stop_px is not None and self._stop_loss_hit(cycle, market_price, mark_price):
                intents.append(
                    Intent(
                        IntentKind.CLOSE_CYCLE,
                        cycle.inst_id,
                        self._stop_loss_reason(cycle, stop_px),
                        {
                            "cycle_id": cycle.cycle_id,
                            "market_price": str(market_price),
                            "mark_price": str(mark_price),
                            "stop_loss_price": str(stop_px),
                            "close_reason": "stop_loss",
                        },
                    )
                )
                return intents
            timed = self._time_stop_intent(cycle, market_price, mark_price, now)
            if timed is not None:
                intents.append(timed)
                return intents

        if cycle.status == CycleStatus.OPEN and cycle.lots and cycle.take_profit_price is not None:
            # trail 只有在档数够时才接管止盈。档数不够时必须回落到普通止盈，
            # 否则仓位永远没有获利出场路径，只能靠掉榜或止损离场。
            filled_n = max(cycle.filled_levels) if cycle.filled_levels else 0
            trail_ready = (
                self.config.take_profit_trail_enabled
                and filled_n >= self.config.take_profit_trail_min_levels
            )
            if trail_ready or cycle.trail_armed:
                trail = self._trail_intents(cycle, market_price, mark_price)
                intents.extend(trail)
                if any(i.kind == IntentKind.CLOSE_CYCLE for i in trail):
                    return intents
                if cycle.trail_armed or any(i.kind == IntentKind.UPDATE_TRAIL for i in trail):
                    return intents
            elif self._take_profit_hit(cycle, market_price):
                intents.append(
                    Intent(
                        IntentKind.CLOSE_CYCLE,
                        cycle.inst_id,
                        "价格达到止盈条件",
                        {
                            "cycle_id": cycle.cycle_id,
                            "market_price": str(market_price),
                            "take_profit_price": str(cycle.take_profit_price),
                            "mark_price": str(mark_price),
                            "close_reason": "take_profit",
                        },
                    )
                )
                return intents

        if cycle.status != CycleStatus.OPEN:
            return intents
        # 反弹开空的剥头皮不加仓；回调开空的波差账本按价跌加档。
        # BIAS 空头是均价上方加档，不能走 wait_bounce 短路。
        if self._wait_bounce(cycle) and self.config.entry_mode != "bias_sma":
            return intents
        allow_dca = True
        if not cycle.in_ranking and not self.config.ranking_exit_allow_new_dca:
            allow_dca = False
        if not allow_dca:
            return intents
        crossed = crossed_unfilled_levels(
            cycle.levels,
            filled,
            market_price,
            self.config.crossed_levels_behavior,
            short=self._short(cycle),
        )
        if self.config.crossed_levels_behavior == "pause_and_alert" and len(crossed) > 1:
            return [
                Intent(
                    IntentKind.PAUSE_AND_ALERT,
                    cycle.inst_id,
                    "价格一次跨过多档，按配置暂停并报警",
                    {"cycle_id": cycle.cycle_id, "crossed": [c.level_number for c in crossed]},
                )
            ]
        for level in crossed:
            if level.level_number <= 1:
                continue
            if level.level_number > self.config.max_levels:
                continue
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
            contracts = contracts_from_notional(
                size.notional, market_price, spec, D(self.config.leverage)
            )
            intents.append(
                Intent(
                    IntentKind.FILL_LEVEL,
                    cycle.inst_id,
                    f"价格触发第 {level.level_number} 档",
                    {
                        "cycle_id": cycle.cycle_id,
                        "level": level.level_number,
                        "target_price": str(level.target_price),
                        "market_price": str(market_price),
                        "target_notional": str(size.notional),
                        "contracts": str(contracts.contracts),
                        "rejected": contracts.rejected,
                        "reject_reason": contracts.reason,
                        "actual_notional": str(contracts.actual_notional),
                        "actual_margin": str(contracts.actual_margin),
                    },
                )
            )
        return intents

    def _time_stop_intent(
        self,
        cycle: CycleState,
        market_price: Decimal,
        mark_price: Decimal,
        now: datetime | None,
    ) -> Intent | None:
        minutes = int(self.config.time_stop_after_minutes or 0)
        if minutes <= 0 or cycle.opened_at is None or not cycle.lots or cycle.trail_armed:
            return None
        clock = now or datetime.now(timezone.utc)
        if _aware_utc(clock) - _aware_utc(cycle.opened_at) < timedelta(minutes=minutes):
            return None
        avg = weighted_average_price(cycle.lots)
        if avg <= ZERO:
            return None
        # 做多：仍在均价下方；做空：仍在均价上方（都在亏）
        underwater = (
            max(market_price, mark_price) > avg
            if self._short(cycle)
            else min(market_price, mark_price) < avg
        )
        if not underwater:
            return None
        return Intent(
            IntentKind.CLOSE_CYCLE,
            cycle.inst_id,
            (
                f"开仓已满 {minutes} 分钟仍在均价上方，时间止损"
                if self._short(cycle)
                else f"开仓已满 {minutes} 分钟仍在均价下方，时间止损"
            ),
            {
                "cycle_id": cycle.cycle_id,
                "market_price": str(market_price),
                "mark_price": str(mark_price),
                "average_price": str(avg),
                "close_reason": "time_stop",
            },
        )

    def _max_hold_intent(
        self,
        cycle: CycleState,
        market_price: Decimal,
        mark_price: Decimal,
        now: datetime | None,
    ) -> Intent | None:
        """无条件最长持仓时间。研究显示持仓越久均值回归的边际越薄。"""
        minutes = int(self.config.max_hold_minutes or 0)
        if minutes <= 0 or cycle.opened_at is None:
            return None
        clock = now or datetime.now(timezone.utc)
        if _aware_utc(clock) - _aware_utc(cycle.opened_at) < timedelta(minutes=minutes):
            return None
        return Intent(
            IntentKind.CLOSE_CYCLE,
            cycle.inst_id,
            f"持仓已满 {minutes} 分钟，到期市价平仓",
            {
                "cycle_id": cycle.cycle_id,
                "market_price": str(market_price),
                "mark_price": str(mark_price),
                "close_reason": "max_hold",
            },
        )

    def _pullback_timeout_intent(
        self, cycle: CycleState, now: datetime | None = None
    ) -> Intent | None:
        timeout = int(self.config.pullback_timeout_minutes or 0)
        if timeout <= 0 or cycle.watch_started_at is None:
            return None
        clock = now or datetime.now(timezone.utc)
        if _aware_utc(clock) - _aware_utc(cycle.watch_started_at) < timedelta(minutes=timeout):
            return None
        if self._wait_bounce(cycle):
            waited = "反弹"
        elif self._short(cycle):
            waited = "回调"
        else:
            waited = "回踩"
        return Intent(
            IntentKind.DROP_WATCH,
            cycle.inst_id,
            f"入榜 {timeout} 分钟内没等到{waited}，基准价已过期，放弃本次信号并撤销挂单",
            {"cycle_id": cycle.cycle_id, "reason_code": "pullback_timeout"},
        )

    def _structure_pending_entry(
        self,
        cycle: CycleState,
        market_price: Decimal,
        mark_price: Decimal,
        instrument: dict,
        equity: Decimal,
    ) -> list[Intent]:
        snap = cycle.config_snapshot or {}
        style = str(snap.get("signal_order_style") or "limit")
        raw_entry = snap.get("signal_entry_price")
        if not raw_entry and cycle.levels:
            raw_entry = cycle.levels[0].target_price
        try:
            entry = D(str(raw_entry or "0"))
        except Exception:
            return []
        if entry <= ZERO:
            return []
        short = self._short(cycle)
        px_hi = max(market_price, mark_price)
        px_lo = min(market_price, mark_price)
        if style == "stop":
            hit = px_lo <= entry if short else px_hi >= entry
            open_reason = "结构突破单触发"
        else:
            hit = px_hi >= entry if short else px_lo <= entry
            open_reason = "结构限价触发"
        if not hit:
            return []
        spec = _spec_from_instrument(instrument)
        size = quote_position_size(
            mode=self.config.sizing_mode,
            equity=equity,
            leverage=D(self.config.leverage),
            margin_pct_per_level=D(self.config.margin_pct_per_level),
            fixed_margin_usdt=D(self.config.fixed_margin_usdt),
            fixed_notional_usdt=D(self.config.fixed_notional_usdt),
            total_margin_pct=D(self.config.total_margin_pct),
            ranking_limit=max(self.config.ranking_limit, 1),
        )
        contracts = contracts_from_notional(size.notional, market_price, spec, D(self.config.leverage))
        return [
            Intent(
                IntentKind.FILL_LEVEL,
                cycle.inst_id,
                open_reason,
                {
                    "cycle_id": cycle.cycle_id,
                    "level": 1,
                    "action": "OPEN",
                    "target_price": str(entry),
                    "market_price": str(market_price),
                    "target_notional": str(size.notional),
                    "contracts": str(contracts.contracts),
                    "rejected": contracts.rejected,
                    "reject_reason": contracts.reason,
                    "actual_notional": str(contracts.actual_notional),
                    "actual_margin": str(contracts.actual_margin),
                },
            )
        ]

    def _pullback_entry_intents(
        self,
        cycle: CycleState,
        market_price: Decimal,
        mark_price: Decimal,
        instrument: dict,
        equity: Decimal,
        now: datetime | None = None,
    ) -> list[Intent]:
        if self.config.entry_mode != "pullback_on_rank":
            return []
        if not cycle.in_ranking:
            return []
        expired = self._pullback_timeout_intent(cycle, now)
        if expired is not None:
            return [expired]
        spec = _spec_from_instrument(instrument)
        wait_bounce = self._wait_bounce(cycle)
        trigger = _pullback_trigger(
            cycle.anchor_price,
            D(self.config.pullback_pct),
            spec,
            self.config.price_rounding,
            short=wait_bounce,
        )
        if wait_bounce:
            if max(market_price, mark_price) < trigger:
                return []
            open_reason = "入榜后反弹到位，开空第一档"
        elif self._short(cycle):
            if min(market_price, mark_price) > trigger:
                return []
            open_reason = "入榜后回调到位，开空第一档"
        else:
            if min(market_price, mark_price) > trigger:
                return []
            open_reason = "入榜后回踩到位，开第一档"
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
        contracts = contracts_from_notional(size.notional, market_price, spec, D(self.config.leverage))
        return [
            Intent(
                IntentKind.FILL_LEVEL,
                cycle.inst_id,
                open_reason,
                {
                    "cycle_id": cycle.cycle_id,
                    "level": 1,
                    "action": "OPEN",
                    "target_price": str(trigger),
                    "market_price": str(market_price),
                    "target_notional": str(size.notional),
                    "contracts": str(contracts.contracts),
                    "rejected": contracts.rejected,
                    "reject_reason": contracts.reason,
                    "actual_notional": str(contracts.actual_notional),
                    "actual_margin": str(contracts.actual_margin),
                },
            )
        ]

    def _estimated_liq_price(self, cycle: CycleState) -> Decimal | None:
        if not cycle.lots:
            return None
        snap = cycle.config_snapshot or {}
        lever = D(str(snap.get("leverage") or self.config.leverage or "0"))
        avg = weighted_average_price(cycle.lots)
        return estimated_liq_price(avg, lever, short=self._short(cycle))

    def _stop_loss_reason(self, cycle: CycleState, stop_px: Decimal) -> str:
        liq = self._estimated_liq_price(cycle)
        if liq is not None and stop_px == liq:
            return "触及看板理论强平价"
        if self._short(cycle):
            return "触及止损（空头均价上方回撤）"
        return "触及止损（满档后再跌，或均价回撤碰到强平前）"

    def _effective_stop_price(self, cycle: CycleState) -> Decimal | None:
        snap = cycle.config_snapshot or {}
        short = self._short(cycle)
        stops: list[Decimal] = []
        raw_signal = snap.get("signal_stop_price")
        if raw_signal:
            try:
                px = D(str(raw_signal))
            except Exception:
                px = ZERO
            if px > ZERO:
                stops.append(px)
        if self.config.stop_loss_enabled and cycle.filled_levels:
            last_px = _last_filled_level_price(cycle)
            last_level_pct = D(self.config.stop_loss_after_last_level_pct or "0")
            if (
                last_px is not None
                and last_level_pct > ZERO
                and max(cycle.filled_levels) >= self.config.max_levels
            ):
                stops.append(stop_price_from_last_fill(last_px, last_level_pct, short=short))
            avg_pct = D(self.config.stop_loss_max_avg_drawdown_pct or "0")
            if avg_pct > ZERO and cycle.lots:
                avg = weighted_average_price(cycle.lots)
                stops.append(stop_price_from_average(avg, avg_pct, short=short))
        liq = self._estimated_liq_price(cycle)
        if liq is not None:
            stops.append(liq)
        if not stops:
            return None
        return min(stops) if short else max(stops)

    def _stop_loss_hit(
        self,
        cycle: CycleState,
        market_price: Decimal,
        mark_price: Decimal,
    ) -> bool:
        stop_px = self._effective_stop_price(cycle)
        if stop_px is None:
            return False
        locked = bool((cycle.config_snapshot or {}).get("signal_locked_1r"))
        if self._short(cycle):
            high = max(market_price, mark_price)
            return high > stop_px if locked else high >= stop_px
        low = min(market_price, mark_price)
        return low < stop_px if locked else low <= stop_px

    def _take_profit_hit(self, cycle: CycleState, market_price: Decimal) -> bool:
        tp = cycle.take_profit_price
        if tp is None:
            return False
        if self._short(cycle):
            return market_price <= tp
        return market_price >= tp

    def _trail_intents(
        self,
        cycle: CycleState,
        market_price: Decimal,
        mark_price: Decimal,
    ) -> list[Intent]:
        tp = cycle.take_profit_price
        if tp is None:
            return []
        high_now = market_price if market_price >= mark_price else mark_price
        low_now = market_price if market_price <= mark_price else mark_price
        filled_n = max(cycle.filled_levels) if cycle.filled_levels else 0
        can_arm = filled_n >= self.config.take_profit_trail_min_levels
        short = self._short(cycle)
        if short:
            armed = cycle.trail_armed or (can_arm and low_now <= tp)
            if not armed:
                return []
            just_armed = not cycle.trail_armed
            low = cycle.trail_high if cycle.trail_armed and cycle.trail_high is not None else low_now
            if low_now < low:
                low = low_now
            stop = trailing_stop_price(
                low, D(self.config.take_profit_trail_pct), tp, short=True
            )
            intents: list[Intent] = []
            changed = (
                just_armed
                or cycle.trail_high is None
                or cycle.trail_stop_price is None
                or low != cycle.trail_high
                or stop != cycle.trail_stop_price
            )
            if changed:
                intents.append(
                    Intent(
                        IntentKind.UPDATE_TRAIL,
                        cycle.inst_id,
                        "止盈触发，锁定并下移移动止损（空）",
                        {
                            "cycle_id": cycle.cycle_id,
                            "trail_armed": True,
                            "trail_high": str(low),
                            "trail_stop_price": str(stop),
                            "take_profit_price": _decimal_text(tp),
                        },
                    )
                )
            if (not just_armed) and high_now >= stop:
                intents.append(
                    Intent(
                        IntentKind.CLOSE_CYCLE,
                        cycle.inst_id,
                        "价格反弹到移动止损",
                        {
                            "cycle_id": cycle.cycle_id,
                            "market_price": str(market_price),
                            "mark_price": str(mark_price),
                            "take_profit_price": str(tp),
                            "trail_stop_price": str(stop),
                            "close_reason": "trail_stop",
                        },
                    )
                )
            return intents

        armed = cycle.trail_armed or (can_arm and high_now >= tp)
        if not armed:
            return []
        just_armed = not cycle.trail_armed
        high = cycle.trail_high if cycle.trail_armed and cycle.trail_high is not None else high_now
        if high_now > high:
            high = high_now
        stop = trailing_stop_price(high, D(self.config.take_profit_trail_pct), tp)
        intents = []
        changed = (
            just_armed
            or cycle.trail_high is None
            or cycle.trail_stop_price is None
            or high != cycle.trail_high
            or stop != cycle.trail_stop_price
        )
        if changed:
            intents.append(
                Intent(
                    IntentKind.UPDATE_TRAIL,
                    cycle.inst_id,
                    "止盈触发，锁定并上移移动止损",
                    {
                        "cycle_id": cycle.cycle_id,
                        "trail_armed": True,
                        "trail_high": str(high),
                        "trail_stop_price": str(stop),
                        "take_profit_price": str(tp),
                    },
                )
            )
        # 刚触发的这一跳只锁仓，避免 last==止盈价时立刻被市价平掉。
        if (not just_armed) and low_now <= stop:
            intents.append(
                Intent(
                    IntentKind.CLOSE_CYCLE,
                    cycle.inst_id,
                    "价格回落到移动止损",
                    {
                        "cycle_id": cycle.cycle_id,
                        "market_price": str(market_price),
                        "mark_price": str(mark_price),
                        "take_profit_price": str(tp),
                        "trail_stop_price": str(stop),
                        "close_reason": "trail_stop",
                    },
                )
            )
        return intents

    def after_fill(self, cycle: CycleState, instrument: dict) -> Intent | None:
        if not cycle.lots:
            return None
        short = self._short(cycle)
        snap = cycle.config_snapshot or {}
        raw_stop = snap.get("signal_stop_price")
        raw_tp = snap.get("signal_take_profit_price")
        if raw_stop or raw_tp:
            avg = weighted_average_price(cycle.lots)
            if avg > ZERO:
                try:
                    stop = D(str(raw_stop)) if raw_stop else ZERO
                except Exception:
                    stop = ZERO
                if stop > ZERO:
                    risk = abs(avg - stop)
                    if risk > ZERO:
                        try:
                            target_r = D(
                                snap.get(
                                    "signal_target_r",
                                    self.config.structure_target_r,
                                )
                            )
                        except Exception:
                            target_r = ONE
                        if target_r <= ZERO:
                            target_r = ONE
                        tp = avg - target_r * risk if short else avg + target_r * risk
                        return self._tp_intent_if_changed(
                            cycle,
                            tp,
                            avg,
                            reason=f"按信号 {target_r}R 重算止盈",
                            mode="signal_1r",
                        )
                if raw_tp:
                    return self._tp_intent_if_changed(
                        cycle,
                        D(str(raw_tp)),
                        avg,
                        reason="按信号目标价止盈",
                        mode="signal_target",
                    )
        level_prices = [lv.target_price for lv in cycle.levels]
        filled_level = max(cycle.filled_levels) if cycle.filled_levels else 1
        quote = calculate_take_profit(
            mode=self.config.take_profit_mode,
            lots=cycle.lots,
            target_pct=D(self.config.take_profit_target_pct),
            target_net_pct=D(self.config.take_profit_target_net_pct),
            taker_fee_pct=D(self.config.taker_fee_pct),
            level_prices=level_prices,
            current_filled_level=filled_level,
            short=short,
        )
        return self._tp_intent_if_changed(
            cycle,
            quote.price,
            quote.average_price,
            reason="加仓后重算止盈",
            mode=quote.mode,
        )

    def _tp_intent_if_changed(
        self,
        cycle: CycleState,
        take_profit_price: Decimal,
        average_price: Decimal,
        *,
        reason: str,
        mode: str,
    ) -> Intent | None:
        tp_text = _decimal_text(take_profit_price)
        if cycle.take_profit_price is not None and _decimal_text(cycle.take_profit_price) == tp_text:
            return None
        return Intent(
            IntentKind.UPDATE_TAKE_PROFIT,
            cycle.inst_id,
            reason,
            {
                "cycle_id": cycle.cycle_id,
                "take_profit_price": tp_text,
                "average_price": str(average_price),
                "mode": mode,
                "hypothesis": True,
            },
        )


def _last_filled_level_price(cycle: CycleState) -> Decimal | None:
    if not cycle.filled_levels:
        return None
    last_n = max(cycle.filled_levels)
    for level in cycle.levels:
        if level.level_number == last_n:
            return level.target_price
    return None


def apply_fill_to_cycle(
    cycle: CycleState,
    level_number: int,
    price: Decimal,
    contracts: Decimal,
    fee: Decimal,
    notional: Decimal,
) -> None:
    cycle.filled_levels.add(level_number)
    cycle.lots.append(
        PositionLot(price=price, contracts=contracts, fee=fee, notional=notional)
    )
    cycle.status = CycleStatus.OPEN
