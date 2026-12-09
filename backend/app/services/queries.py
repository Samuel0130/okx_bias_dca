from datetime import timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.loader import STRATEGY_PROFILES, StrategyConfig, is_bias_entry, is_structure_entry, is_universe_entry
from app.core.scheduler_time import current_closed_candle_open
from app.core.decimal_utils import D, ZERO
from app.market.service import isoformat_z
from app.metrics.calculator import daily_sharpe, daily_sortino, payoff_ratio, profit_factor, trade_expectancy, win_rate
from app.metrics.performance import assemble_performance
from app.models.tables import (
    ControlState,
    EquitySnapshot,
    Fill,
    InstrumentMetadata,
    Order,
    RankingItem,
    RankingSnapshot,
    StrategyCycle,
    StrategyEvent,
    StrategyLedger,
    WaveLevel,
)
from app.ranking.engine import is_excluded_inst, is_liquid_enough, take_open_slots
from app.strategy.contract_size import InstrumentSpec, notional_of
from app.strategy.direction import is_short
from app.strategy.take_profit import effective_stop_price, estimated_liq_price
from app.strategy.liquidation import load_banned_inst_ids
from app.strategy.pnl import unrealized_usdt
from app.strategy.state_machine import CycleStatus

# 没真正开过仓就关掉的周期，不算进胜率分母。
_ABANDONED_CLOSE_REASONS = {
    "pullback_timeout",
    "dropped_from_ranking_no_position",
    "switch_to_demo_order",
    "exchange_rejected",
}


def _is_orphan_flatten(cycle) -> bool:
    snap = getattr(cycle, "config_snapshot_json", None) or {}
    return isinstance(snap, dict) and snap.get("source") == "unmatched_close_fill"


def is_successful_closed_trade(cycle: StrategyCycle) -> bool:
    # 对账平掉的无主仓（旧策略残留 ETH 等）不算本策略成交。
    if _is_orphan_flatten(cycle):
        return False
    if (cycle.close_reason or "") in _ABANDONED_CLOSE_REASONS:
        return False
    if cycle.average_price is not None:
        return True
    if D(str(cycle.total_fee or "0")) != ZERO:
        return True
    if D(str(cycle.realized_pnl or "0")) != ZERO:
        return True
    return False


def _cycle_net_pnl(cycle: StrategyCycle) -> Decimal:
    return D(str(cycle.realized_pnl or "0")) - D(str(cycle.total_fee or "0"))


def _spec_from_meta(inst: InstrumentMetadata | None) -> InstrumentSpec | None:
    if inst is None:
        return None
    return InstrumentSpec(
        inst_id=inst.inst_id,
        ct_val=D(inst.ct_val),
        ct_mult=D(inst.ct_mult),
        ct_type=inst.ct_type or "linear",
        lot_sz=D(inst.lot_sz),
        min_sz=D(inst.min_sz),
        tick_sz=D(inst.tick_sz),
    )


async def _last_price_map(session: AsyncSession) -> dict[str, Decimal]:
    """跨 15m/5m 快照取每个币最新价。只看最新一条会把热币价冲掉。"""
    last_map: dict[str, Decimal] = {}
    snaps = (
        await session.scalars(
            select(RankingSnapshot).order_by(RankingSnapshot.scanned_at.desc()).limit(8)
        )
    ).all()
    for snap in snaps:
        for item in (
            await session.scalars(
                select(RankingItem).where(RankingItem.snapshot_id == snap.id)
            )
        ).all():
            last_map.setdefault(item.inst_id, D(str(item.last_price)))
    return last_map


def _cycle_unrealized(
    row: StrategyCycle,
    spec: InstrumentSpec | None,
    last_map: dict[str, Decimal],
) -> tuple[Decimal | None, Decimal | None]:
    qty = D(str(row.position_contracts or "0"))
    if row.average_price is None or qty <= ZERO:
        return None, last_map.get(row.inst_id)
    mark = None
    stored = getattr(row, "mark_price", None)
    if stored is not None and D(str(stored)) > ZERO:
        mark = D(str(stored))
    elif row.inst_id in last_map:
        mark = last_map[row.inst_id]
    if mark is None:
        return None, None
    return (
        unrealized_usdt(
            average=D(str(row.average_price)),
            mark=mark,
            contracts=qty,
            spec=spec,
            short=is_short(row.direction),
        ),
        mark,
    )


async def _universe_items(
    session: AsyncSession,
    config: StrategyConfig,
    ledger: StrategyLedger | None,
    snapshot: RankingSnapshot | None,
) -> list[dict]:
    universe = list(config.universe)
    row_by_inst: dict[str, RankingItem] = {}
    if snapshot is not None:
        rows = (
            await session.scalars(
                select(RankingItem).where(RankingItem.snapshot_id == snapshot.id)
            )
        ).all()
        row_by_inst = {row.inst_id: row for row in rows}
    cycles = []
    if ledger is not None:
        cycles = (
            await session.scalars(
                select(StrategyCycle).where(
                    StrategyCycle.status.notin_([CycleStatus.CLOSED.value]),
                    StrategyCycle.ledger_id == ledger.id,
                )
            )
        ).all()
    cycle_map = {c.inst_id: c for c in cycles}
    liquidated: set[str] = set()
    if ledger is not None:
        liquidated = await load_banned_inst_ids(
            session, ledger, enabled=config.skip_after_liquidation
        )
    scanned = isoformat_z(snapshot.scanned_at) if snapshot else None
    bias_by_inst: dict[str, dict] = {}
    if is_bias_entry(config):
        bias_events = (
            await session.scalars(
                select(StrategyEvent)
                .where(StrategyEvent.event == "bias_snapshot")
                .order_by(StrategyEvent.created_at.desc())
                .limit(12)
            )
        ).all()
        exact = next(
            (
                row
                for row in bias_events
                if str((row.payload_json or {}).get("profileId") or "") == config.profile_id
            ),
            None,
        )
        untagged = next(
            (row for row in bias_events if not (row.payload_json or {}).get("profileId")),
            None,
        )
        bias_event = exact or untagged
        if bias_event is not None:
            for item in (bias_event.payload_json or {}).get("items") or []:
                inst = str(item.get("instId") or "")
                if inst:
                    bias_by_inst[inst] = item
    items = []
    for idx, inst_id in enumerate(universe, start=1):
        row = row_by_inst.get(inst_id)
        cycle = cycle_map.get(inst_id)
        banned = inst_id in liquidated
        bias = bias_by_inst.get(inst_id) or {}
        last = str(row.last_price) if row is not None else str(bias.get("last") or "")
        items.append(
            {
                "rank": idx,
                "instId": inst_id,
                "change24h": str(row.change_24h) if row is not None else "",
                "last": last,
                "quoteVolumeEst": str(row.quote_volume_est) if row is not None else "",
                "selectedAt": scanned,
                "selected": not banned,
                "liquidated": banned,
                "hasPosition": bool(cycle and D(str(cycle.position_contracts)) > ZERO),
                "currentLevel": cycle.current_level if cycle else 0,
                "status": cycle.status if cycle else "WATCHING",
                "biasPct": str(bias.get("biasPct") or ""),
                "sma": str(bias.get("sma") or ""),
                "signal": str(bias.get("signal") or ""),
                "signalReason": str(bias.get("reason") or ""),
            }
        )
    return items


async def _ledger_curve_stats(session: AsyncSession, ledger: StrategyLedger) -> dict[str, str | None]:
    rows = (
        await session.scalars(
            select(EquitySnapshot)
            .where(EquitySnapshot.ledger_id == ledger.id)
            .order_by(EquitySnapshot.captured_at)
            .limit(20000)
        )
    ).all()
    last_by_day: dict[str, float] = {}
    for row in rows:
        ts = row.captured_at
        if ts is None:
            continue
        if ts.tzinfo is not None:
            ts = ts.astimezone(timezone.utc)
        last_by_day[ts.strftime("%Y-%m-%d")] = float(row.equity)
    day_eq = [last_by_day[k] for k in sorted(last_by_day)]
    sharpe = daily_sharpe(day_eq)
    sortino = daily_sortino(day_eq)
    peak = None
    worst = 0.0
    for row in rows:
        eq = float(row.equity)
        if peak is None or eq > peak:
            peak = eq
        if peak and peak > 0:
            worst = max(worst, (peak - eq) / peak)
    return {
        "sharpeDaily": None if sharpe is None else f"{sharpe:.4f}",
        "sortinoDaily": None if sortino is None else f"{sortino:.4f}",
        "maxDdPct": f"{worst * 100:.4f}",
    }


async def dashboard_payload(session: AsyncSession, config: StrategyConfig) -> dict:
    ledger = await session.scalar(
        select(StrategyLedger).where(StrategyLedger.name == config.strategy_name)
    )
    control = await session.get(ControlState, "global")
    snapshot = await session.scalar(
        select(RankingSnapshot).order_by(RankingSnapshot.scanned_at.desc()).limit(1)
    )
    structure = is_structure_entry(config)
    universe_book = is_universe_entry(config)
    items = []
    if universe_book:
        items = await _universe_items(session, config, ledger, snapshot)
    elif snapshot is not None:
        rows = (
            await session.scalars(
                select(RankingItem)
                .where(RankingItem.snapshot_id == snapshot.id)
                .order_by(RankingItem.rank)
            )
        ).all()
        cycles = (
            await session.scalars(
                select(StrategyCycle).where(
                    StrategyCycle.status.notin_([CycleStatus.CLOSED.value]),
                    *([StrategyCycle.ledger_id == ledger.id] if ledger is not None else []),
                )
            )
        ).all() if ledger is not None else []
        cycle_map = {c.inst_id: c for c in cycles}
        liquidated = set()
        if ledger is not None:
            liquidated = await load_banned_inst_ids(
                session, ledger, enabled=config.skip_after_liquidation
            )
        min_quote = D(config.ranking_min_quote_volume_usdt)
        liquid_rows = [
            row
            for row in rows
            if not is_excluded_inst(row.inst_id)
            and is_liquid_enough(D(str(row.quote_volume_est)), min_quote)
        ]
        hold_n = max(int(config.ranking_hold_limit), int(config.ranking_limit))
        entry_n = int(config.ranking_limit)
        skip_n = int(config.ranking_skip or 0)
        hold_rows = take_open_slots(liquid_rows, hold_n, liquidated)
        shown = {row.inst_id for row in hold_rows}
        for idx, row in enumerate(hold_rows, start=1):
            cycle = cycle_map.get(row.inst_id)
            items.append(
                {
                    "rank": idx,
                    "instId": row.inst_id,
                    "change24h": str(row.change_24h),
                    "last": str(row.last_price),
                    "quoteVolumeEst": str(row.quote_volume_est),
                    "selectedAt": isoformat_z(snapshot.scanned_at),
                    "selected": skip_n < idx <= entry_n,
                    "liquidated": False,
                    "hasPosition": bool(cycle and D(str(cycle.position_contracts)) > ZERO),
                    "currentLevel": cycle.current_level if cycle else 0,
                    "status": cycle.status if cycle else "WATCHING",
                }
            )
        extra = hold_n
        for row in liquid_rows:
            if row.inst_id not in liquidated or row.inst_id in shown:
                continue
            extra += 1
            cycle = cycle_map.get(row.inst_id)
            items.append(
                {
                    "rank": extra,
                    "instId": row.inst_id,
                    "change24h": str(row.change_24h),
                    "last": str(row.last_price),
                    "quoteVolumeEst": str(row.quote_volume_est),
                    "selectedAt": isoformat_z(snapshot.scanned_at),
                    "selected": False,
                    "liquidated": True,
                    "hasPosition": bool(cycle and D(str(cycle.position_contracts)) > ZERO),
                    "currentLevel": cycle.current_level if cycle else 0,
                    "status": cycle.status if cycle else "WATCHING",
                }
            )
            if extra >= hold_n + 5:
                break

    closed = []
    if ledger is not None:
        closed = (
            await session.scalars(
                select(StrategyCycle).where(
                    StrategyCycle.status == CycleStatus.CLOSED.value,
                    StrategyCycle.ledger_id == ledger.id,
                )
            )
        ).all()
    # 胜率只看真正开过仓的成功成交，排除回踩超时/掉榜空关等观察单。
    traded = [c for c in closed if is_successful_closed_trade(c)]
    profitable = [c for c in traded if _cycle_net_pnl(c) > ZERO]
    gross_profit = sum((max(_cycle_net_pnl(c), ZERO) for c in traded), ZERO)
    gross_loss = sum((abs(min(_cycle_net_pnl(c), ZERO)) for c in traded), ZERO)
    pf = profit_factor(gross_profit, gross_loss)
    wr = win_rate(len(profitable), len(traded))
    wins_n = len(profitable)
    losses_n = len(traded) - wins_n
    avg_win = (gross_profit / D(str(wins_n))) if wins_n else ZERO
    avg_loss = (gross_loss / D(str(losses_n))) if losses_n else ZERO
    payoff = payoff_ratio(avg_win, avg_loss)
    expectancy = trade_expectancy(wr, avg_win, avg_loss)
    curve_stats = await _ledger_curve_stats(session, ledger) if ledger is not None else {}

    initial = D(str(ledger.initial_equity)) if ledger else D(config.ledger_initial_equity_usdt)
    current = D(str(ledger.current_equity)) if ledger else initial
    pnl = current - initial
    open_positions = 0
    open_unreal = D(str(ledger.unrealized_pnl)) if ledger is not None else ZERO
    if ledger is not None:
        open_rows = (
            await session.scalars(
                select(StrategyCycle).where(
                    StrategyCycle.status == CycleStatus.OPEN.value,
                    StrategyCycle.ledger_id == ledger.id,
                )
            )
        ).all()
        open_positions = len(open_rows)
        last_map = await _last_price_map(session)
        summed = ZERO
        priced = False
        for row in open_rows:
            spec = _spec_from_meta(await session.get(InstrumentMetadata, row.inst_id))
            piece, _mark = _cycle_unrealized(row, spec, last_map)
            if piece is not None:
                summed += piece
                priced = True
        if priced:
            open_unreal = summed

    return {
        "banner": {
            "title": (
                ("混合开仓·收益跟踪" if config.margin_mode == "cross" else "逐仓开仓·收益跟踪")
                if is_bias_entry(config)
                else "结构策略·收益跟踪"
                if structure
                else "涨幅榜策略·收益跟踪"
            ),
            "timeframe": (config.signal_timeframe or config.confirmed.timeframe) if universe_book else config.confirmed.timeframe,
            "listMode": "universe" if universe_book else "ranking",
            "rankingLimit": len(config.universe) if universe_book else config.confirmed.ranking_limit,
            "rankingHoldLimit": len(config.universe) if universe_book else config.ranking_hold_limit,
            "leverage": config.leverage,
            "marginMode": config.margin_mode,
            "ledgerInitial": config.ledger_initial_equity_usdt,
            "waveGapPct": config.wave_gap_pct,
            "stopLossPct": config.stop_loss_after_last_level_pct,
            "avgDrawdownPct": config.stop_loss_max_avg_drawdown_pct,
            "trailPct": config.take_profit_trail_pct,
            "trailEnabled": config.take_profit_trail_enabled,
            "trailMinLevels": config.take_profit_trail_min_levels,
            "tradingEnvLabel": "Gate 实盘" if config.live_trading_enabled else "Gate 测试网",
            "tradingEnv": config.trading_environment,
            "wsConnected": bool(control.ws_connected) if control else False,
            "lastScanAt": isoformat_z(control.last_scan_at) if control else None,
            "executionPhase": config.execution_phase,
            "startedAt": isoformat_z(ledger.started_at) if ledger else None,
            "strategyReady": bool(control.strategy_ready) if control else False,
            "lastReconcileAt": isoformat_z(control.last_reconcile_at) if control else None,
            "lastError": control.last_error if control else None,
            "profileId": config.profile_id,
            "profileLabel": config.profile_label,
        },
        "config": config.public_view(),
        "profiles": await profile_cards(session, config),
        "ledger": None
        if ledger is None
        else {
            "currentEquity": str(ledger.current_equity),
            "pnlAmount": str(pnl),
            "pnlPct": str((pnl / initial) * D("100") if initial else ZERO),
            "realizedPnl": str(ledger.realized_pnl),
            "unrealizedPnl": str(open_unreal),
            "totalFee": str(ledger.total_fee),
            "funding": str(ledger.total_funding),
            "liquidationFee": str(ledger.total_liquidation_fee or 0),
            "winRate": None if wr is None else str(wr),
            "winCount": len(profitable),
            "closedCount": len(traded),
            "abandonedCount": len(closed) - len(traded),
            "profitFactor": None if pf is None and gross_loss == ZERO and gross_profit > ZERO else (None if pf is None else str(pf)),
            "profitFactorInfinite": pf is None and gross_profit > ZERO and gross_loss == ZERO,
            "payoff": None if payoff is None else str(payoff),
            "payoffInfinite": payoff is None and avg_win > ZERO and avg_loss == ZERO,
            "expectancy": None if expectancy is None else str(expectancy),
            "avgWin": str(avg_win),
            "avgLoss": str(avg_loss),
            "sharpeDaily": curve_stats.get("sharpeDaily"),
            "sortinoDaily": curve_stats.get("sortinoDaily"),
            "maxDrawdown": str(ledger.max_drawdown),
            "maxDdPct": curve_stats.get("maxDdPct") or str(abs(D(str(ledger.max_drawdown))) * D("100")),
            "openPositions": open_positions,
            "usedMargin": str(ledger.used_margin),
            "positionNotional": str(ledger.position_notional),
            "effectiveLeverage": str(
                D(str(ledger.position_notional)) / D(str(ledger.current_equity))
                if D(str(ledger.current_equity)) > ZERO
                else ZERO
            ),
        },
        "ranking": items,
        "control": {
            "stopNewEntries": bool(control.stop_new_entries) if control else False,
            "pauseAll": bool(control.pause_all) if control else False,
            "flattening": bool(getattr(control, "flattening", False)) if control else False,
        },
    }


async def profile_cards(session: AsyncSession, config: StrategyConfig) -> list[dict]:
    from app.config.loader import PROFILE_DEFAULT_LABELS, is_structure_entry
    from app.strategy.direction import is_short

    ledgers = {row.name: row for row in (await session.scalars(select(StrategyLedger))).all()}
    cards = []
    overlays = ((config.raw or {}).get("strategies") or {}) if isinstance(config.raw, dict) else {}
    defaults = {
        "short": ("短线", "回踩 2.5% 开多 · 止盈 1.5% · 持有 15m"),
        "wave": ("波差", "回踩 2.5% 开多 · 最多 2 档 · 持有 15m"),
        "pullback": ("回踩", "回踩 3% 开多 · 止盈 2% · 持有 15m"),
        "scalp_a": ("空A·5m", "反弹 1.5% 开空 · 止盈 0.8% · 持有 5m"),
        "scalp_b": ("空B·10m", "反弹 2% 开空 · 止盈 1% · 持有 10m"),
        "scalp_c": ("空C·15m", "反弹 2.5% 开空 · 止盈 1.5% · 持有 15m"),
        "short_fade": ("短线空", "回调 2.5% 开空 · 止盈 1.5% · 持有 15m"),
        "wave_fade": ("波差空", "回调 2.5% 开空 · 最多 2 档 · 持有 15m"),
        "pullback_fade": ("回踩空", "回调 3% 开空 · 止盈 2% · 持有 15m"),
        "h2l2": ("H2/L2", "BTC/ETH 等 5m · 强趋势两段回调 H2/L2 · 1R"),
        "disc_gap": ("折扣缺口", "BTC/ETH 等 5m · 弱趋势折扣区缺口限价 · 1R"),
        "mid50": ("50%限价", "BTC/ETH 等 5m · 强趋势推进段 50% · 1R"),
        "mid50_all": ("50%限价双向", "六币 2h · 强趋势推进段 50% · 双向 · 3R"),
        "ribbon": ("ALMA趋势带", "BTC/ETH · 2h ALMA 翻转 · 锁1R / 止盈2R"),
        "bias": ("逐仓开仓", "逐仓 · 5币 2h BIAS±2% · 7x · 5档1.5% · 止盈1.2%"),
        "bias_cross": ("混合开仓", "混合 · 5币 2h BIAS±2% · 7x · 5档1.5% · 止盈1.2%"),
        "fail_fail": ("失败再失败", "BTC/ETH 等 5m · 突破失败再失败 · 1R"),
        "inv1": ("逆1失败", "BTC/ETH 等 5m · Always-in 逆1失败 · 1R"),
        "third_fail": ("第三根未遂", "BTC/ETH 等 5m · 第二根逆势K反手 · 1R"),
        "ema_fill": ("EMA回补", "BTC/ETH 等 5m · 首次回补 EMA20 · 1R"),
        "trend_break": ("顺势突破", "BTC/ETH 等 5m · 趋势K极值外突破 · 1R"),
        "struct_scalp": ("区间剥头皮", "BTC/ETH 等 5m · 震荡区间高抛低吸 · 1R"),
        "wedge": ("三推反转", "BTC/ETH 等 5m · 宽通道三推限价 · 1R"),
    }
    for profile_id in STRATEGY_PROFILES:
        ov = overlays.get(profile_id) or {}
        if not bool(ov.get("enabled", True)):
            continue
        default_label, default_sub = defaults.get(
            profile_id, (PROFILE_DEFAULT_LABELS.get(profile_id, profile_id), profile_id)
        )
        label = str(ov.get("label") or default_label)
        pb = str(ov.get("pullback_pct") or "")
        tp = str(ov.get("take_profit_pct") or "")
        hold = ov.get("max_hold_minutes")
        direction = str(ov.get("direction") or "long")
        entry_mode = str(ov.get("entry_mode") or "")
        if is_bias_entry(entry_mode=entry_mode):
            nested = ov.get("bias") or {}
            th = str(nested.get("threshold") or "2.00")
            lev = str(ov.get("leverage") or "7")
            levels = str(ov.get("max_levels") or "5")
            gap = str(ov.get("wave_gap_pct") or "1.50")
            mode_label = "混合" if str(ov.get("margin_mode") or "isolated") == "cross" else "逐仓"
            subtitle = f"{mode_label} · {len(ov.get('universe') or [])}币 2h · BIAS±{th}% · {lev}x · {levels}档{gap}% · 止盈 {tp}%"
        elif is_structure_entry(entry_mode=entry_mode):
            timeframe = str(ov.get("signal_timeframe") or "5m")
            universe_count = len(ov.get("universe") or [])
            target_r = str(ov.get("target_r") or "1")
            direction_label = "只做多" if direction in {"long", "long_only"} else "双向"
            subtitle = f"{universe_count}币 {timeframe} · {direction_label} · {target_r}R"
        elif pb and tp and hold is not None:
            if is_short(direction):
                verb = "回调" if ov.get("short_on_pullback") else "反弹"
                extra = " · 最多 2 档" if int(ov.get("max_levels") or 1) > 1 else ""
                subtitle = f"{verb} {pb}% 开空 · 止盈 {tp}%{extra} · 持有 {hold}m"
            else:
                extra = " · 最多 2 档" if int(ov.get("max_levels") or 1) > 1 else ""
                subtitle = f"回踩 {pb}% 开多 · 止盈 {tp}%{extra} · 持有 {hold}m"
        else:
            subtitle = default_sub
        led = ledgers.get(profile_id)
        initial = D(config.ledger_initial_equity_usdt)
        current = D(str(led.current_equity)) if led else initial
        pnl = current - initial
        win_count = 0
        traded_count = 0
        open_positions = 0
        if led is not None:
            closed_rows = (
                await session.scalars(
                    select(StrategyCycle).where(
                        StrategyCycle.status == CycleStatus.CLOSED.value,
                        StrategyCycle.ledger_id == led.id,
                    )
                )
            ).all()
            traded_rows = [c for c in closed_rows if is_successful_closed_trade(c)]
            traded_count = len(traded_rows)
            win_count = sum(1 for c in traded_rows if _cycle_net_pnl(c) > ZERO)
            open_positions = len(
                (
                    await session.scalars(
                        select(StrategyCycle).where(
                            StrategyCycle.status.in_(
                                [
                                    CycleStatus.OPEN.value,
                                    CycleStatus.WATCHING.value,
                                    CycleStatus.ENTRY_PENDING.value,
                                ]
                            ),
                            StrategyCycle.ledger_id == led.id,
                        )
                    )
                ).all()
            )
        wr = win_rate(win_count, traded_count)
        cards.append(
            {
                "id": profile_id,
                "label": label,
                "title": f"OKX · {label}",
                "subtitle": subtitle,
                "currentEquity": str(current),
                "pnlAmount": str(pnl),
                "pnlPct": str((pnl / initial) * D("100") if initial else ZERO),
                "winRate": None if wr is None else str(wr),
                "winCount": win_count,
                "closedCount": traded_count,
                "openPositions": open_positions,
            }
        )
    return cards


async def _ledger_id(session: AsyncSession, profile: str) -> str | None:
    row = await session.scalar(select(StrategyLedger).where(StrategyLedger.name == profile))
    return None if row is None else row.id


async def list_fills(session: AsyncSession, limit: int = 200, profile: str = "short") -> list[dict]:
    ledger_id = await _ledger_id(session, profile)
    if ledger_id is None:
        return []
    rows = (
        await session.execute(
            select(Fill, StrategyCycle.config_snapshot_json)
            .join(Order, Fill.order_id == Order.id)
            .join(StrategyCycle, Order.cycle_id == StrategyCycle.id)
            .where(StrategyCycle.ledger_id == ledger_id)
            .order_by(Fill.fill_time.desc())
            .limit(limit)
        )
    ).all()
    out = []
    for row, snap in rows:
        if isinstance(snap, dict) and snap.get("source") == "unmatched_close_fill":
            continue
        out.append(
            {
                "fillId": row.fill_id,
                "time": isoformat_z(row.fill_time),
                "instId": row.inst_id,
                "side": row.side,
                "price": str(row.price),
                "size": str(row.size),
                "fee": str(row.fee),
                "realizedPnl": str(row.realized_pnl),
                "clientOrderId": row.client_order_id,
                "exchangeOrderId": row.exchange_order_id,
            }
        )
    return out


async def list_events(session: AsyncSession, limit: int = 200) -> list[dict]:
    rows = (
        await session.scalars(
            select(StrategyEvent).order_by(StrategyEvent.created_at.desc()).limit(limit)
        )
    ).all()
    return [
        {
            "time": isoformat_z(row.created_at),
            "event": row.event,
            "instId": row.inst_id,
            "cycleId": row.cycle_id,
            "reason": row.reason,
            "payload": row.payload_json,
        }
        for row in rows
    ]


async def list_equity(session: AsyncSession, limit: int = 500, profile: str = "short") -> list[dict]:
    ledger_id = await _ledger_id(session, profile)
    if ledger_id is None:
        return []
    # 只取最近一段再按 15m 桶采样，避免全表扫
    fetch_n = max(limit * 8, 2000)
    rows = list(
        (
            await session.scalars(
                select(EquitySnapshot)
                .where(EquitySnapshot.ledger_id == ledger_id)
                .order_by(EquitySnapshot.captured_at.desc())
                .limit(fetch_n)
            )
        ).all()
    )
    rows.reverse()
    sampled: dict[str, EquitySnapshot] = {}
    order: list[str] = []
    for row in rows:
        key = current_closed_candle_open(row.captured_at).isoformat()
        if key not in sampled:
            order.append(key)
        sampled[key] = row
    picked = [sampled[key] for key in order]
    if len(picked) > limit:
        picked = picked[-limit:]
    return [
        {
            "time": isoformat_z(row.captured_at),
            "equity": str(row.equity),
            "realizedEquity": str(row.realized_equity),
            "unrealizedPnl": str(row.unrealized_pnl),
            "drawdown": str(row.drawdown),
            "usedMargin": str(row.used_margin),
        }
        for row in picked
    ]


async def list_cycles(
    session: AsyncSession, profile: str = "short", limit: int = 80
) -> list[dict]:
    ledger_id = await _ledger_id(session, profile)
    if ledger_id is None:
        return []
    rows = list(
        (
            await session.scalars(
                select(StrategyCycle)
                .where(StrategyCycle.ledger_id == ledger_id)
                .order_by(StrategyCycle.started_at.desc())
                .limit(limit)
            )
        ).all()
    )
    rows = [row for row in rows if not _is_orphan_flatten(row)]
    if not rows:
        return []
    last_map = await _last_price_map(session)
    cycle_ids = [row.id for row in rows]
    inst_ids = {row.inst_id for row in rows}
    level_rows = (
        await session.scalars(
            select(WaveLevel)
            .where(WaveLevel.cycle_id.in_(cycle_ids))
            .order_by(WaveLevel.level_number)
        )
    ).all()
    levels_by_cycle: dict[str, list] = {}
    for lv in level_rows:
        levels_by_cycle.setdefault(lv.cycle_id, []).append(lv)
    meta_rows = (
        await session.scalars(
            select(InstrumentMetadata).where(InstrumentMetadata.inst_id.in_(inst_ids))
        )
    ).all()
    meta_by_id = {row.inst_id: row for row in meta_rows}
    result = []
    for row in rows:
        levels = levels_by_cycle.get(row.id) or []
        inst = meta_by_id.get(row.inst_id)
        spec = _spec_from_meta(inst)
        margin = None
        notional = None
        qty = D(str(row.position_contracts or "0"))
        if spec is not None and row.average_price is not None and qty > ZERO:
            notional = notional_of(qty, D(str(row.average_price)), spec)
            lever = D(str((row.config_snapshot_json or {}).get("leverage") or "10"))
            margin = notional / lever if lever > ZERO else notional
        unrealized, last_px = _cycle_unrealized(row, spec, last_map)
        if row.status == CycleStatus.CLOSED.value:
            unrealized = None
        snap = row.config_snapshot_json or {}
        avg = None if row.average_price is None else D(str(row.average_price))
        short = is_short(row.direction or "long")
        lever = D(str(snap.get("leverage") or "10"))
        stop_px = effective_stop_price(
            snapshot=snap,
            average_price=avg,
            max_levels=int(row.max_levels or 0),
            filled_levels=[
                (lv.level_number, D(str(lv.fill_avg_price or lv.target_price)))
                for lv in levels
                if lv.status == "FILLED"
            ],
            short=short,
            leverage=lever,
        )
        liq_px = estimated_liq_price(avg, lever, short=short) if avg is not None else None
        result.append(
            {
                "id": row.id,
                "shortId": row.short_id,
                "instId": row.inst_id,
                "status": row.status,
                "direction": row.direction or "long",
                "entryRank": row.entry_rank,
                "anchorPrice": str(row.anchor_price),
                "averagePrice": None if row.average_price is None else str(row.average_price),
                "lastPrice": None if last_px is None else str(last_px),
                "unrealizedPnl": None if unrealized is None else str(unrealized),
                "takeProfitPrice": None if row.take_profit_price is None else str(row.take_profit_price),
                "stopLossPrice": None if stop_px is None else str(stop_px),
                "liqPrice": None if liq_px is None else str(liq_px),
                "trailArmed": bool(row.trail_armed),
                "trailHigh": None if row.trail_high is None else str(row.trail_high),
                "trailStopPrice": None if row.trail_stop_price is None else str(row.trail_stop_price),
                "currentLevel": row.current_level,
                "maxLevels": row.max_levels,
                "positionContracts": str(row.position_contracts),
                "margin": None if margin is None else str(margin),
                "notional": None if notional is None else str(notional),
                "realizedPnl": str(row.realized_pnl),
                "totalFee": str(row.total_fee),
                "closeReason": row.close_reason,
                "signalKind": (row.config_snapshot_json or {}).get("signal_kind"),
                "signalReason": (row.config_snapshot_json or {}).get("signal_reason"),
                "startedAt": isoformat_z(row.started_at),
                "closedAt": isoformat_z(row.closed_at),
                "levels": [
                    {
                        "level": lv.level_number,
                        "targetPrice": str(lv.target_price),
                        "status": lv.status,
                        "fillAvgPrice": None if lv.fill_avg_price is None else str(lv.fill_avg_price),
                    }
                    for lv in levels
                ],
            }
        )
    return result


async def performance_payload(session: AsyncSession, config: StrategyConfig) -> dict:
    ledger = await session.scalar(
        select(StrategyLedger).where(StrategyLedger.name == config.strategy_name)
    )
    initial = float(D(str(config.ledger_initial_equity_usdt)))
    current = initial
    if ledger is None:
        return assemble_performance([], [], initial_equity=initial, current_equity=current)
    initial = float(D(str(ledger.initial_equity)))
    current = float(D(str(ledger.current_equity)))
    closed = (
        await session.scalars(
            select(StrategyCycle).where(
                StrategyCycle.status == CycleStatus.CLOSED.value,
                StrategyCycle.ledger_id == ledger.id,
            )
        )
    ).all()
    trades = []
    for row in closed:
        if not is_successful_closed_trade(row):
            continue
        if row.started_at is None or row.closed_at is None:
            continue
        trades.append(
            {
                "instId": row.inst_id,
                "direction": row.direction,
                "startedAt": row.started_at,
                "closedAt": row.closed_at,
                "pnl": float(_cycle_net_pnl(row)),
                "reason": row.close_reason,
            }
        )
    snaps = (
        await session.scalars(
            select(EquitySnapshot)
            .where(EquitySnapshot.ledger_id == ledger.id)
            .order_by(EquitySnapshot.captured_at)
            .limit(20000)
        )
    ).all()
    equity_points = [{"time": row.captured_at, "equity": float(row.equity)} for row in snaps]
    return assemble_performance(
        trades,
        equity_points,
        initial_equity=initial,
        current_equity=current,
    )
