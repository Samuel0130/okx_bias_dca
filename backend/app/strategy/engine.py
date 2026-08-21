from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from uuid import uuid4

from app.config.loader import StrategyConfig
from app.core.decimal_utils import D, ZERO
from app.ranking.engine import RankingCandidate
from app.strategy.contract_size import InstrumentSpec, contracts_from_notional
from app.strategy.level_calculator import (
    WaveLevelQuote,
    build_wave_levels,
    crossed_unfilled_levels,
)
from app.strategy.position_sizer import quote_position_size
from app.strategy.state_machine import CycleStatus
from app.strategy.take_profit import PositionLot, calculate_take_profit


class IntentKind(StrEnum):
    CREATE_CYCLE = "create_cycle"
    FILL_LEVEL = "fill_level"
    UPDATE_TAKE_PROFIT = "update_take_profit"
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

    def current_filled(self) -> int:
        return len(self.filled_levels)


def _spec_from_instrument(inst: dict) -> InstrumentSpec:
    max_mkt = inst.get("maxMktSz") or None
    return InstrumentSpec(
        inst_id=inst["instId"],
        ct_val=D(inst.get("ctVal") or "0"),
        ct_mult=D(inst.get("ctMult") or "1"),
        ct_type=inst.get("ctType") or "",
        lot_sz=D(inst.get("lotSz") or "1"),
        min_sz=D(inst.get("minSz") or "1"),
        tick_sz=D(inst.get("tickSz") or "0.0001"),
        max_mkt_sz=D(max_mkt) if max_mkt else None,
    )


class StrategyEngine:
    """实时与回放共用的策略引擎。不直接发 HTTP。"""

    def __init__(self, config: StrategyConfig) -> None:
        self.config = config

    def on_ranking(
        self,
        ranked: list[RankingCandidate],
        cycles: list[CycleState],
        instruments: dict[str, dict],
        equity: Decimal,
        stop_new_entries: bool,
        ws_ok: bool,
    ) -> list[Intent]:
        intents: list[Intent] = []
        ranked_ids = {item.inst_id for item in ranked}
        active_by_inst = {c.inst_id: c for c in cycles if c.status not in {CycleStatus.CLOSED}}

        for cycle in cycles:
            if cycle.status in {CycleStatus.CLOSED}:
                continue
            if cycle.inst_id in ranked_ids:
                cycle.in_ranking = True
                continue
            cycle.in_ranking = False
            if (
                cycle.status in {CycleStatus.WATCHING, CycleStatus.IDLE, CycleStatus.ENTRY_PENDING}
                and cycle.current_filled() == 0
            ):
                intents.append(
                    Intent(
                        IntentKind.DROP_WATCH,
                        cycle.inst_id,
                        "掉出榜单且没有持仓，停止观察",
                        {"cycle_id": cycle.cycle_id},
                    )
                )
            elif self.config.ranking_exit_force_close and cycle.current_filled() > 0:
                intents.append(
                    Intent(
                        IntentKind.PAUSE_AND_ALERT,
                        cycle.inst_id,
                        "待验证规则 force_close=true，但默认不应因掉榜强平；已拦截为报警",
                        {"cycle_id": cycle.cycle_id},
                    )
                )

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
            if active_count >= self.config.max_active_instruments:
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
            if self.config.entry_mode != "immediate_on_rank":
                intents.append(
                    Intent(
                        IntentKind.SKIP,
                        item.inst_id,
                        f"entry.mode={self.config.entry_mode} 为待验证规则，当前未自动开仓",
                        {"hypothesis": True},
                    )
                )
                continue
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
            intents.append(
                Intent(
                    IntentKind.CREATE_CYCLE,
                    item.inst_id,
                    "币种首次进入涨幅榜且无活动周期，按待验证规则 immediate_on_rank 开仓",
                    {
                        "cycle_id": cycle_id,
                        "short_id": short_id,
                        "anchor_price": str(item.last),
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

    def on_price(
        self,
        cycle: CycleState,
        market_price: Decimal,
        mark_price: Decimal,
        instrument: dict,
        equity: Decimal,
    ) -> list[Intent]:
        intents: list[Intent] = []
        if cycle.status in {CycleStatus.CLOSED, CycleStatus.PAUSED, CycleStatus.ERROR}:
            return intents
        if cycle.status == CycleStatus.WATCHING:
            return intents

        filled = set(cycle.filled_levels) | set(getattr(cycle, "blocked_levels", set()) or set())
        if (
            cycle.status == CycleStatus.OPEN
            and cycle.lots
            and cycle.take_profit_price is not None
            and market_price >= cycle.take_profit_price
        ):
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
                    },
                )
            )
            return intents

        if cycle.status != CycleStatus.OPEN:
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

    def after_fill(self, cycle: CycleState, instrument: dict) -> Intent | None:
        if not cycle.lots:
            return None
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
        )
        return Intent(
            IntentKind.UPDATE_TAKE_PROFIT,
            cycle.inst_id,
            "加仓后重算止盈",
            {
                "cycle_id": cycle.cycle_id,
                "take_profit_price": str(quote.price),
                "average_price": str(quote.average_price),
                "mode": quote.mode,
                "hypothesis": True,
            },
        )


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
