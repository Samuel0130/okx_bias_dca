from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from app.core.decimal_utils import D
from app.market.okx_monthly_universe import load_monthly_universe, monthly_universe_path

CONFIRMED_KEYS = {
    "timeframe",
    "ranking_limit",
    "leverage",
    "ledger_initial_equity",
    "wave_gap_pct",
    "max_wave_levels",
}

HYPOTHESIS_KEYS = {
    "entry_mode",
    "wave_calculation",
    "sizing_mode",
    "margin_pct_per_level",
    "take_profit_pct",
    "drop_from_ranking_behavior",
    "allow_multiple_cycles_per_instrument",
    "direction",
}


class ConfirmedParams(BaseModel):
    timeframe: str = "15m"
    ranking_limit: int = 3
    leverage: str = "10"
    ledger_initial_equity: str = "1000"
    wave_gap_pct: str = "3.33"
    max_wave_levels: int = 10


class HypothesisParams(BaseModel):
    entry_mode: str = "immediate_on_rank"
    wave_calculation: str = "geometric"
    sizing_mode: str = "equity_margin_pct"
    margin_pct_per_level: str = "2.00"
    take_profit_pct: str = "0.50"
    drop_from_ranking_behavior: str = "manage_existing_only"
    allow_multiple_cycles_per_instrument: bool = False
    direction: str = "long_only"


class StrategyConfig(BaseModel):
    raw: dict[str, Any]
    confirmed: ConfirmedParams
    hypothesis: HypothesisParams

    app_name: str = "okx-wave-dca"
    timezone: str = "UTC"
    trading_environment: Literal["demo", "live"] = "demo"
    simulated_trading: bool = True
    live_trading_enabled: bool = False

    ledger_initial_equity_usdt: str = "1000"
    instrument_type: str = "SWAP"
    settle_currency: str = "USDT"

    ranking_timeframe: str = "15m"
    ranking_metric: str = "change_24h"
    ranking_limit: int = 3
    ranking_skip: int = 0
    ranking_hold_limit: int = 10
    ranking_refresh_on_candle_close: bool = True
    ranking_min_quote_volume_usdt: str = "1000000"
    ranking_max_abs_change_24h_pct: str = "200"
    execution_delay_seconds: int = 3

    strategy_name: str = "wave_dca"
    # False 只禁止新建周期；已有观察/持仓仍继续按原规则撤销或退出。
    enabled: bool = True
    direction: str = "long_only"

    entry_mode: str = "immediate_on_rank"
    pullback_pct: str = "1.00"
    pullback_timeout_minutes: int = 0
    # 只限制新建周期，不改变已持仓币的榜单管理。
    entry_min_change_24h_pct: str = "0"
    entry_max_change_24h_pct: str = "0"
    # 同一币的上一周期关闭后，至少等待这么久才允许再次创建观察周期。
    reentry_cooldown_minutes: int = 0
    # True：做空也按价跌回调触发（镜像做多回踩）；False：做空等反弹。
    short_on_pullback: bool = False

    leverage: str = "10"
    margin_mode: str = "isolated"
    position_mode: str = "long_short"

    wave_gap_pct: str = "3.33"
    max_levels: int = 1
    wave_calculation_mode: str = "geometric"
    crossed_levels_behavior: str = "nearest_only"
    price_rounding: str = "floor"

    sizing_mode: str = "equity_margin_pct"
    margin_pct_per_level: str = "2.00"
    fixed_margin_usdt: str = "1.00"
    fixed_notional_usdt: str = "10"
    total_margin_pct: str = "2.00"
    split_by: str = "ranking_limit"

    take_profit_mode: str = "net_profit_pct"
    take_profit_target_pct: str = "0.50"
    take_profit_target_net_pct: str = "0.50"
    taker_fee_pct: str = "0.05"
    maker_fee_pct: str = "0.02"
    take_profit_trail_enabled: bool = True
    take_profit_trail_pct: str = "3.33"
    take_profit_trail_min_levels: int = 1

    # 结构信号的退出参数。结构扫描本身给出原始止损；线上按这些参数
    # 缩放风险单位并计算目标，和 1h/2h 月度回放保持一致。
    structure_target_r: str = "1.00"
    structure_stop_multiplier: str = "1.00"

    stop_loss_enabled: bool = True
    stop_loss_after_last_level_pct: str = "3.33"
    stop_loss_max_avg_drawdown_pct: str = "7.00"
    time_stop_after_minutes: int = 0
    max_hold_minutes: int = 0

    ranking_exit_no_position: str = "remove_from_watchlist"
    ranking_exit_has_position: str = "close_below_hold"
    ranking_exit_allow_new_dca: bool = False
    ranking_exit_force_close: bool = True

    allow_multiple_active_cycles_per_instrument: bool = False

    execution_phase: str = "signal_only"
    order_type: str = "market"
    entry_order_type: str = "market"
    max_slippage_pct: str = "0.50"
    max_quote_age_ms: int = 3000
    request_expiry_ms: int = 5000

    retry_max_attempts: int = 5
    retry_initial_delay_ms: int = 250
    retry_max_delay_ms: int = 5000
    retry_jitter: bool = True

    max_active_instruments: int = 0
    max_levels_per_instrument: int = 1
    max_total_margin_pct: str = "100"
    max_instrument_margin_pct: str = "40"
    emergency_close_enabled: bool = False
    skip_after_liquidation: bool = True

    profile_id: str = "short"
    profile_label: str = "短线"
    universe: list[str] = Field(default_factory=list)
    signal_timeframe: str = ""
    structure_kinds: list[str] = Field(default_factory=list)

    def snapshot(self) -> dict[str, Any]:
        payload = self.model_dump(exclude={"raw"})
        payload["param_origin"] = {
            "confirmed": list(CONFIRMED_KEYS),
            "hypothesis": list(HYPOTHESIS_KEYS),
        }
        return payload

    def public_view(self) -> dict[str, Any]:
        return {
            "confirmed": self.confirmed.model_dump(),
            "hypothesis": self.hypothesis.model_dump(),
            "hypothesis_label": "待验证规则",
            "confirmed_label": "已确认参数",
            "implementation": self.snapshot(),
            "profileId": self.profile_id,
            "profileLabel": self.profile_label,
        }


def _nested(raw: dict[str, Any], *keys: str, default: Any = None) -> Any:
    cursor: Any = raw
    for key in keys:
        if not isinstance(cursor, dict) or key not in cursor:
            return default
        cursor = cursor[key]
    return cursor


STRATEGY_PROFILES = (
    "short",
    "wave",
    "pullback",
    "scalp_a",
    "scalp_b",
    "scalp_c",
    "short_fade",
    "wave_fade",
    "pullback_fade",
    "disc_gap",
    "h2l2",
    "mid50",
    "mid50_all",
    "ribbon",
    "fail_fail",
    "inv1",
    "third_fail",
    "ema_fill",
    "trend_break",
    "struct_scalp",
    "wedge",
    "bias",
    "bias_cross",
)

# path+profile+yaml_mtime+monthly_mtime -> config；避免每个 API 请求都重读 20 份 YAML overlay
_CONFIG_CACHE: dict[tuple[str, str, float, float], StrategyConfig] = {}
_ENABLED_CACHE: dict[str, tuple[float, tuple[str, ...]]] = {}

# 生产看板/worker 的显式白名单由配置中的 ``enabled`` 决定；这个顺序仅用于
# API 在未传 profile 时提供稳定的默认页，不会绕过 YAML 的 enabled 开关。
DEFAULT_PROFILE = "bias_cross"
BIAS_ENTRY_MODES = frozenset({"bias_sma"})
STRUCTURE_ENTRY_MODES = frozenset({"structure_h2l2", "structure_scalp", "structure_signal"})
STRUCTURE_UNIVERSE = (
    "BTC-USDT-SWAP",
    "ETH-USDT-SWAP",
    "SOL-USDT-SWAP",
    "XRP-USDT-SWAP",
    "OKB-USDT-SWAP",
    "BNB-USDT-SWAP",
)
TREND_SETUP_KINDS = frozenset({
    "h2",
    "l2",
    "discount_long",
    "discount_short",
    "mid50_long",
    "mid50_short",
    "fail_fail_long",
    "fail_fail_short",
})
ALWAYS_IN_KINDS = frozenset({
    "inv1_long",
    "inv1_short",
    "third_fail_long",
    "third_fail_short",
    "ema_fill_long",
    "ema_fill_short",
    "trend_break_long",
    "trend_break_short",
})
SCALP_SETUP_KINDS = frozenset({
    "range_long",
    "range_short",
    "wedge_long",
    "wedge_short",
})
STRUCTURE_PROFILE_KINDS: dict[str, tuple[str, ...]] = {
    "disc_gap": ("discount_long", "discount_short"),
    "h2l2": ("h2", "l2"),
    "mid50": ("mid50_long", "mid50_short"),
    "mid50_all": ("mid50_long", "mid50_short"),
    "ribbon": ("ribbon_long", "ribbon_short"),
    "fail_fail": ("fail_fail_long", "fail_fail_short"),
    "inv1": ("inv1_long", "inv1_short"),
    "third_fail": ("third_fail_long", "third_fail_short"),
    "ema_fill": ("ema_fill_long", "ema_fill_short"),
    "trend_break": ("trend_break_long", "trend_break_short"),
    "struct_scalp": ("range_long", "range_short"),
    "wedge": ("wedge_long", "wedge_short"),
}

PROFILE_DEFAULT_LABELS = {
    "short": "短线",
    "wave": "波差",
    "pullback": "回踩",
    "scalp_a": "空A·5m",
    "scalp_b": "空B·10m",
    "scalp_c": "空C·15m",
    "short_fade": "短线空",
    "wave_fade": "波差空",
    "pullback_fade": "回踩空",
    "disc_gap": "折扣缺口",
    "h2l2": "H2/L2",
    "mid50": "50%限价",
    "mid50_all": "50%限价双向",
    "ribbon": "ALMA趋势带",
    "fail_fail": "失败再失败",
    "inv1": "逆1失败",
    "third_fail": "第三根未遂",
    "ema_fill": "EMA回补",
    "trend_break": "顺势突破",
    "struct_scalp": "区间剥头皮",
    "wedge": "三推反转",
    "bias": "逐仓开仓",
    "bias_cross": "混合开仓",
}


def is_structure_entry(config: StrategyConfig | None = None, entry_mode: str | None = None) -> bool:
    mode = entry_mode if entry_mode is not None else (config.entry_mode if config else "")
    return mode in STRUCTURE_ENTRY_MODES or str(mode).startswith("structure")


def is_bias_entry(config: StrategyConfig | None = None, entry_mode: str | None = None) -> bool:
    mode = entry_mode if entry_mode is not None else (config.entry_mode if config else "")
    return mode in BIAS_ENTRY_MODES


def is_universe_entry(config: StrategyConfig | None = None, entry_mode: str | None = None) -> bool:
    return is_structure_entry(config, entry_mode) or is_bias_entry(config, entry_mode)


def structure_kinds_for(config: StrategyConfig) -> frozenset[str]:
    if config.structure_kinds:
        return frozenset(config.structure_kinds)
    mapped = STRUCTURE_PROFILE_KINDS.get(config.profile_id)
    if mapped:
        return frozenset(mapped)
    if config.entry_mode == "structure_h2l2":
        return TREND_SETUP_KINDS | ALWAYS_IN_KINDS
    if config.entry_mode == "structure_scalp":
        return SCALP_SETUP_KINDS
    return frozenset()


def structure_scan_flags(kinds: frozenset[str]) -> tuple[bool, bool, bool]:
    return (
        bool(kinds & TREND_SETUP_KINDS),
        bool(kinds & SCALP_SETUP_KINDS),
        bool(kinds & ALWAYS_IN_KINDS),
    )


def _bias_or_yaml_universe(profile_id: str, yaml_universe: list[str]) -> list[str]:
    if profile_id not in {"bias", "bias_cross"}:
        return yaml_universe
    monthly = load_monthly_universe()
    if monthly is None or len(monthly.universe) < 1:
        return yaml_universe
    return list(monthly.universe)


def _parse_universe(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        items = raw.split(",")
    else:
        items = list(raw)
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        inst = str(item).strip()
        if inst and inst not in seen:
            seen.add(inst)
            out.append(inst)
    return out


def load_strategy_config(path: str | Path, profile: str | None = None) -> StrategyConfig:
    config_path = Path(path)
    profile_id = profile or "short"
    try:
        mtime = config_path.stat().st_mtime
    except OSError:
        mtime = -1.0
    try:
        monthly_mtime = monthly_universe_path().stat().st_mtime
    except OSError:
        monthly_mtime = -1.0
    cache_key = (str(config_path.resolve()), profile_id, mtime, monthly_mtime)
    cached = _CONFIG_CACHE.get(cache_key)
    if cached is not None:
        return cached.model_copy(deep=True)

    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    exchange = raw.get("exchange") or {}
    trading_environment = str(exchange.get("trading_environment") or "demo")
    live_trading_enabled = bool(exchange.get("live_trading_enabled"))
    if trading_environment not in {"demo", "live"}:
        raise RuntimeError(f"非法 trading_environment={trading_environment}")
    if trading_environment == "live" and not live_trading_enabled:
        raise RuntimeError("实盘配置必须 live_trading_enabled=true")
    if trading_environment == "demo" and live_trading_enabled:
        raise RuntimeError("测试网配置不能 live_trading_enabled=true")

    confirmed = ConfirmedParams.model_validate(raw.get("confirmed") or {})
    hypothesis = HypothesisParams.model_validate(raw.get("hypothesis") or {})
    if profile_id not in STRATEGY_PROFILES:
        raise ValueError(f"未知策略档本: {profile_id}")
    overlay = ((raw.get("strategies") or {}).get(profile_id) or {})
    profile_label = str(
        overlay.get("label", PROFILE_DEFAULT_LABELS.get(profile_id, profile_id))
    )
    margin_pct = str(
        overlay.get(
            "margin_pct_per_level",
            _nested(raw, "position_sizing", "margin_pct_per_level", default=hypothesis.margin_pct_per_level),
        )
    )
    max_levels = int(
        overlay.get("max_levels", _nested(raw, "wave", "max_levels", default=confirmed.max_wave_levels))
    )
    max_levels_per_instrument = int(
        overlay.get(
            "max_levels_per_instrument",
            _nested(raw, "risk", "max_levels_per_instrument", default=max_levels),
        )
    )
    hypothesis = hypothesis.model_copy(update={"margin_pct_per_level": margin_pct})

    # 三套账本的止盈、止损、移动止损、波差、榜位数必须能各自独立设置，
    # 否则无法在同一份配置里跑差异化策略。overlay 缺省时回落到全局区块。
    take_profit_pct = str(
        overlay.get(
            "take_profit_pct",
            _nested(raw, "take_profit", "target_net_pct", default=hypothesis.take_profit_pct),
        )
    )
    trail_pct = str(
        overlay.get("trail_pct", _nested(raw, "take_profit", "trail", "pct", default="3.33"))
    )
    stop_loss_pct = str(
        overlay.get(
            "stop_loss_pct",
            _nested(raw, "stop_loss", "max_avg_drawdown_pct", default="7.00"),
        )
    )
    stop_after_last_level = str(
        overlay.get(
            "stop_loss_after_last_level_pct",
            _nested(raw, "stop_loss", "after_last_level_pct", default="3.33"),
        )
    )
    wave_gap = str(
        overlay.get("wave_gap_pct", _nested(raw, "wave", "gap_pct", default=confirmed.wave_gap_pct))
    )
    ranking_limit = int(
        overlay.get("ranking_limit", _nested(raw, "ranking", "limit", default=confirmed.ranking_limit))
    )
    ranking_skip = int(
        overlay.get("ranking_skip", _nested(raw, "ranking", "skip", default=0) or 0)
    )
    if ranking_skip < 0:
        ranking_skip = 0
    if ranking_skip >= ranking_limit:
        raise ValueError("ranking.skip 必须小于 ranking.limit，否则没有可开仓的名次")

    return StrategyConfig(
        raw=raw,
        confirmed=confirmed,
        hypothesis=hypothesis,
        app_name=_nested(raw, "app", "name", default="okx-wave-dca"),
        timezone=_nested(raw, "app", "timezone", default="UTC"),
        trading_environment=trading_environment,  # type: ignore[arg-type]
        simulated_trading=not live_trading_enabled,
        live_trading_enabled=live_trading_enabled,
        ledger_initial_equity_usdt=str(
            _nested(raw, "ledger", "initial_equity_usdt", default=confirmed.ledger_initial_equity)
        ),
        instrument_type=_nested(raw, "market", "instrument_type", default="SWAP"),
        settle_currency=_nested(raw, "market", "settle_currency", default="USDT"),
        ranking_timeframe=_nested(raw, "ranking", "timeframe", default=confirmed.timeframe),
        ranking_metric=_nested(raw, "ranking", "metric", default="change_24h"),
        ranking_limit=ranking_limit,
        ranking_skip=ranking_skip,
        ranking_hold_limit=int(_nested(raw, "ranking", "hold_limit", default=10)),
        ranking_refresh_on_candle_close=bool(
            _nested(raw, "ranking", "refresh_on_candle_close", default=True)
        ),
        ranking_min_quote_volume_usdt=str(
            _nested(raw, "ranking", "min_quote_volume_usdt", default="1000000")
        ),
        ranking_max_abs_change_24h_pct=str(
            _nested(raw, "ranking", "max_abs_change_24h_pct", default="200")
        ),
        execution_delay_seconds=int(
            _nested(
                raw,
                "scheduler",
                "execution_delay_seconds",
                default=_nested(raw, "ranking", "execution_delay_seconds", default=3),
            )
        ),
        strategy_name=profile_id,
        enabled=bool(overlay.get("enabled", True)),
        direction=str(
            overlay.get(
                "direction",
                _nested(raw, "strategy", "direction", default=hypothesis.direction),
            )
        ),
        entry_mode=str(
            overlay.get("entry_mode", _nested(raw, "entry", "mode", default=hypothesis.entry_mode))
        ),
        pullback_pct=str(
            overlay.get("pullback_pct", _nested(raw, "entry", "pullback_pct", default="1.00"))
        ),
        pullback_timeout_minutes=int(
            overlay.get(
                "pullback_timeout_minutes",
                _nested(raw, "entry", "pullback_timeout_minutes", default=0) or 0,
            )
        ),
        entry_min_change_24h_pct=str(
            overlay.get(
                "entry_min_change_24h_pct",
                _nested(raw, "entry", "min_change_24h_pct", default="0"),
            )
        ),
        entry_max_change_24h_pct=str(
            overlay.get(
                "entry_max_change_24h_pct",
                _nested(raw, "entry", "max_change_24h_pct", default="0"),
            )
        ),
        reentry_cooldown_minutes=max(
            0,
            int(
                overlay.get(
                    "reentry_cooldown_minutes",
                    _nested(raw, "entry", "reentry_cooldown_minutes", default=0) or 0,
                )
            ),
        ),
        short_on_pullback=bool(overlay.get("short_on_pullback", False)),
        universe=_bias_or_yaml_universe(
            profile_id,
            _parse_universe(overlay.get("universe"))
            or (
                list(STRUCTURE_UNIVERSE)
                if str(overlay.get("entry_mode") or "").startswith("structure")
                else []
            ),
        ),
        signal_timeframe=str(overlay.get("signal_timeframe") or ""),
        structure_kinds=[str(item) for item in (overlay.get("structure_kinds") or [])],
        structure_target_r=str(
            overlay.get(
                "target_r",
                _nested(raw, "structure", "target_r", default="1.00"),
            )
        ),
        structure_stop_multiplier=str(
            overlay.get(
                "stop_multiplier",
                _nested(raw, "structure", "stop_multiplier", default="1.00"),
            )
        ),
        leverage=str(
            overlay.get("leverage", _nested(raw, "account", "leverage", default=confirmed.leverage))
        ),
        margin_mode=str(
            overlay.get("margin_mode", _nested(raw, "account", "margin_mode", default="isolated"))
        ),
        position_mode=_nested(raw, "account", "position_mode", default="long_short"),
        wave_gap_pct=wave_gap,
        max_levels=max_levels,
        wave_calculation_mode=_nested(
            raw, "wave", "calculation_mode", default=hypothesis.wave_calculation
        ),
        crossed_levels_behavior=_nested(
            raw, "wave", "crossed_levels_behavior", default="nearest_only"
        ),
        price_rounding=_nested(raw, "wave", "price_rounding", default="floor"),
        sizing_mode=_nested(raw, "position_sizing", "mode", default=hypothesis.sizing_mode),
        margin_pct_per_level=margin_pct,
        fixed_margin_usdt=str(_nested(raw, "position_sizing", "fixed_margin_usdt", default="1.00")),
        fixed_notional_usdt=str(
            _nested(raw, "position_sizing", "fixed_notional_usdt", default="10")
        ),
        total_margin_pct=str(overlay.get("total_margin_pct", margin_pct)),
        split_by=_nested(raw, "position_sizing", "split_by", default="ranking_limit"),
        take_profit_mode=_nested(raw, "take_profit", "mode", default="net_profit_pct"),
        take_profit_target_pct=take_profit_pct,
        take_profit_target_net_pct=take_profit_pct,
        taker_fee_pct=str(_nested(raw, "take_profit", "taker_fee_pct", default="0.05")),
        maker_fee_pct=str(
            overlay.get(
                "maker_fee_pct",
                _nested(raw, "execution", "maker_fee_pct", default="0.02"),
            )
        ),
        take_profit_trail_enabled=bool(_nested(raw, "take_profit", "trail", "enabled", default=True)),
        take_profit_trail_pct=trail_pct,
        take_profit_trail_min_levels=int(
            overlay.get(
                "trail_min_filled_levels",
                _nested(raw, "take_profit", "trail", "min_filled_levels", default=1),
            )
        ),
        stop_loss_enabled=bool(_nested(raw, "stop_loss", "enabled", default=True)),
        stop_loss_after_last_level_pct=stop_after_last_level,
        stop_loss_max_avg_drawdown_pct=stop_loss_pct,
        time_stop_after_minutes=int(
            overlay.get(
                "time_stop_minutes",
                _nested(raw, "time_stop", "after_minutes", default=0),
            )
        ),
        max_hold_minutes=int(
            overlay.get(
                "max_hold_minutes",
                _nested(raw, "time_stop", "max_hold_minutes", default=0) or 0,
            )
        ),
        ranking_exit_no_position=_nested(
            raw, "ranking_exit", "no_position", default="remove_from_watchlist"
        ),
        ranking_exit_has_position=_nested(
            raw, "ranking_exit", "has_position", default="close_below_hold"
        ),
        ranking_exit_allow_new_dca=bool(
            _nested(raw, "ranking_exit", "allow_new_dca", default=False)
        ),
        ranking_exit_force_close=bool(
            _nested(raw, "ranking_exit", "force_close", default=True)
        ),
        allow_multiple_active_cycles_per_instrument=bool(
            _nested(
                raw,
                "cycle",
                "allow_multiple_active_cycles_per_instrument",
                default=hypothesis.allow_multiple_cycles_per_instrument,
            )
        ),
        execution_phase=_nested(raw, "execution", "phase", default="signal_only"),
        order_type=_nested(raw, "execution", "order_type", default="market"),
        entry_order_type=str(
            overlay.get(
                "entry_order_type",
                _nested(raw, "execution", "entry_order_type", default="market"),
            )
        ),
        max_slippage_pct=str(_nested(raw, "execution", "max_slippage_pct", default="0.50")),
        max_quote_age_ms=int(_nested(raw, "execution", "max_quote_age_ms", default=3000)),
        request_expiry_ms=int(_nested(raw, "execution", "request_expiry_ms", default=5000)),
        retry_max_attempts=int(_nested(raw, "retry", "max_attempts", default=5)),
        retry_initial_delay_ms=int(_nested(raw, "retry", "initial_delay_ms", default=250)),
        retry_max_delay_ms=int(_nested(raw, "retry", "max_delay_ms", default=5000)),
        retry_jitter=bool(_nested(raw, "retry", "jitter", default=True)),
        max_active_instruments=int(_nested(raw, "risk", "max_active_instruments", default=0)),
        max_levels_per_instrument=max_levels_per_instrument,
        max_total_margin_pct=str(
            overlay.get(
                "max_total_margin_pct",
                _nested(raw, "risk", "max_total_margin_pct", default="100"),
            )
        ),
        max_instrument_margin_pct=str(
            overlay.get(
                "max_instrument_margin_pct",
                _nested(raw, "risk", "max_instrument_margin_pct", default="40"),
            )
        ),
        emergency_close_enabled=bool(
            _nested(raw, "risk", "emergency_close_enabled", default=False)
        ),
        skip_after_liquidation=bool(
            _nested(raw, "risk", "skip_after_liquidation", default=True)
        ),
        profile_id=profile_id,
        profile_label=profile_label,
    )
    _CONFIG_CACHE[cache_key] = config
    return config.model_copy(deep=True)


def load_all_strategy_profiles(path: str | Path) -> dict[str, StrategyConfig]:
    return {name: load_strategy_config(path, name) for name in STRATEGY_PROFILES}


def enabled_profile_names(path: str | Path) -> tuple[str, ...]:
    """返回配置中允许运行/展示的策略名称，保持 YAML/worker/API 一致。"""
    config_path = Path(path)
    try:
        mtime = config_path.stat().st_mtime
    except OSError:
        mtime = -1.0
    key = str(config_path.resolve())
    hit = _ENABLED_CACHE.get(key)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    profiles = load_all_strategy_profiles(path)
    names = tuple(name for name in STRATEGY_PROFILES if profiles[name].enabled)
    _ENABLED_CACHE[key] = (mtime, names)
    return names


def assert_decimal_fields(config: StrategyConfig) -> None:
    for field in (
        config.ledger_initial_equity_usdt,
        config.wave_gap_pct,
        config.leverage,
        config.margin_pct_per_level,
        config.pullback_pct,
        config.taker_fee_pct,
        config.take_profit_trail_pct,
        config.stop_loss_after_last_level_pct,
        config.stop_loss_max_avg_drawdown_pct,
        config.structure_target_r,
        config.structure_stop_multiplier,
        config.ranking_min_quote_volume_usdt,
        config.ranking_max_abs_change_24h_pct,
    ):
        D(field)
