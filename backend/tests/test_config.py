import pytest
import yaml

from app.config.loader import load_strategy_config
from tests.conftest import ROOT, demo_config


def _profile(name: str):
    return load_strategy_config(ROOT / "config" / "strategy.demo.yaml", profile=name)


def test_config_splits_confirmed_and_hypothesis():
    config = demo_config()
    view = config.public_view()
    assert view["hypothesis_label"] == "待验证规则"
    assert view["confirmed"]["ranking_limit"] == 3
    assert view["hypothesis"]["entry_mode"] == "pullback_on_rank"


def test_ranking_uses_top_three_without_skip():
    config = demo_config()
    assert config.ranking_limit == 3
    assert config.ranking_skip == 0


def test_all_profiles_enter_on_pullback():
    """立即追涨在回测里是负期望，三套账本都应走回踩入场。"""
    for name in ("short", "wave", "pullback"):
        config = _profile(name)
        assert config.entry_mode == "pullback_on_rank"
        assert config.pullback_timeout_minutes > 0


def test_wave_profile_dcas_with_halved_size():
    config = _profile("wave")
    assert config.profile_id == "wave"
    assert config.max_levels == 2
    assert config.max_levels_per_instrument == 2
    # 单档减半，两档打满后的名义敞口和单档策略持平。
    assert config.margin_pct_per_level == "1.00"
    assert config.total_margin_pct == "2.00"


def test_short_profile_is_single_level():
    config = demo_config()
    assert config.profile_id == "short"
    assert config.max_levels == 1
    assert config.margin_pct_per_level == "2.00"
    assert config.ranking_min_quote_volume_usdt == "2000000"
    assert config.ranking_max_abs_change_24h_pct == "200"
    assert config.max_slippage_pct == "5.00"
    assert config.skip_after_liquidation is True
    assert config.entry_min_change_24h_pct == "0"
    assert config.entry_max_change_24h_pct == "0"
    assert config.reentry_cooldown_minutes == 0


def test_profiles_override_take_profit_and_stop_independently():
    """三套账本必须能各自设置止盈、止损、移动止损、波差。"""
    short, wave, pullback = _profile("short"), _profile("wave"), _profile("pullback")
    assert (short.take_profit_target_net_pct, short.stop_loss_max_avg_drawdown_pct) == ("1.50", "3.00")
    assert (wave.take_profit_target_net_pct, wave.stop_loss_max_avg_drawdown_pct) == ("1.50", "3.00")
    assert (pullback.take_profit_target_net_pct, pullback.stop_loss_max_avg_drawdown_pct) == ("2.00", "3.00")
    assert short.take_profit_trail_pct == "1.50"
    assert wave.wave_gap_pct == "4.00"


def test_profiles_disable_last_level_stop_in_favour_of_average_stop():
    """满档止损关掉后，唯一止损点是相对均价的，止损距离才不随入场方式漂移。"""
    for name in ("short", "wave", "pullback"):
        config = _profile(name)
        assert config.stop_loss_after_last_level_pct == "0"
        assert config.stop_loss_enabled is True


def test_profiles_use_unconditional_max_hold():
    for name in ("short", "wave", "pullback"):
        config = _profile(name)
        assert config.time_stop_after_minutes == 0
        assert config.max_hold_minutes == 15


def test_ranking_profiles_enable_trail_after_first_fill():
    """涨幅榜九套：开仓后触及止盈价就锁定移动止盈，回撤 trail_pct 才平。"""
    names = (
        "short",
        "wave",
        "pullback",
        "scalp_a",
        "scalp_b",
        "scalp_c",
        "short_fade",
        "wave_fade",
        "pullback_fade",
    )
    for name in names:
        cfg = _profile(name)
        assert cfg.take_profit_trail_enabled is True
        assert cfg.take_profit_trail_min_levels == 1


def test_unvalidated_ranking_profiles_do_not_open_new_cycles():
    names = (
        "short",
        "wave",
        "pullback",
        "scalp_a",
        "scalp_b",
        "scalp_c",
        "short_fade",
        "wave_fade",
        "pullback_fade",
    )
    assert all(_profile(name).enabled is False for name in names)
    assert _profile("h2l2").enabled is False
    assert _profile("mid50").enabled is False
    assert _profile("mid50_all").enabled is False
    assert _profile("ribbon").enabled is False


def test_long_profiles_stay_long():
    for name in ("short", "wave", "pullback"):
        assert _profile(name).direction in {"long", "long_only"}


def test_scalp_short_profiles_added():
    """在原有三套做多之外，另加空 A/B/C，各 1000 本金。"""
    a, b, c = _profile("scalp_a"), _profile("scalp_b"), _profile("scalp_c")
    assert (a.profile_label, a.direction, a.pullback_pct, a.take_profit_target_net_pct, a.max_hold_minutes) == (
        "空A·5m",
        "short",
        "1.50",
        "0.80",
        5,
    )
    assert (b.profile_label, b.direction, b.pullback_pct, b.take_profit_target_net_pct, b.max_hold_minutes) == (
        "空B·10m",
        "short",
        "2.00",
        "1.00",
        10,
    )
    assert (c.profile_label, c.direction, c.pullback_pct, c.take_profit_target_net_pct, c.max_hold_minutes) == (
        "空C·15m",
        "short",
        "2.50",
        "1.50",
        15,
    )
    for cfg in (a, b, c):
        assert cfg.ledger_initial_equity_usdt == "1000"
        assert cfg.max_levels == 1
        assert cfg.entry_mode == "pullback_on_rank"
        assert cfg.short_on_pullback is False


def test_fade_profiles_mirror_long_pullback_as_short():
    """三套做多的镜像：同一套 24h 榜、同一套回调幅度，但回踩到位后开空。"""
    pairs = (
        ("short", "short_fade", "短线空"),
        ("wave", "wave_fade", "波差空"),
        ("pullback", "pullback_fade", "回踩空"),
    )
    for long_name, fade_name, label in pairs:
        long_cfg = _profile(long_name)
        fade = _profile(fade_name)
        assert fade.profile_label == label
        assert fade.direction == "short"
        assert fade.short_on_pullback is True
        assert fade.entry_mode == "pullback_on_rank"
        assert fade.ledger_initial_equity_usdt == "1000"
        assert fade.pullback_pct == long_cfg.pullback_pct
        assert fade.take_profit_target_net_pct == long_cfg.take_profit_target_net_pct
        assert fade.stop_loss_max_avg_drawdown_pct == long_cfg.stop_loss_max_avg_drawdown_pct
        assert fade.max_hold_minutes == long_cfg.max_hold_minutes
        assert fade.max_levels == long_cfg.max_levels
        assert fade.margin_pct_per_level == long_cfg.margin_pct_per_level
        assert fade.take_profit_trail_min_levels == long_cfg.take_profit_trail_min_levels
        assert fade.take_profit_trail_pct == long_cfg.take_profit_trail_pct
    wave_fade = _profile("wave_fade")
    assert wave_fade.max_levels == 2
    assert wave_fade.wave_gap_pct == "4.00"


def test_structure_profiles_use_configured_timeframe_and_universe():
    universe = {
        "BTC-USDT-SWAP",
        "ETH-USDT-SWAP",
        "SOL-USDT-SWAP",
        "XRP-USDT-SWAP",
        "OKB-USDT-SWAP",
        "BNB-USDT-SWAP",
    }
    from app.config.loader import STRUCTURE_PROFILE_KINDS, structure_kinds_for

    for name, kinds in STRUCTURE_PROFILE_KINDS.items():
        cfg = _profile(name)
        assert cfg.ledger_initial_equity_usdt == "1000"
        assert cfg.leverage == "10"
        expected_margin = "20.00" if name in {"h2l2", "mid50", "mid50_all", "ribbon"} else "2.00"
        assert cfg.margin_pct_per_level == expected_margin
        assert cfg.max_levels == 1
        assert cfg.max_hold_minutes == 0
        if name in {"h2l2", "mid50", "mid50_all", "ribbon"}:
            assert cfg.signal_timeframe == "2h"
        else:
            assert cfg.signal_timeframe == "5m"
        expected = (
            {"ETH-USDT-SWAP", "SOL-USDT-SWAP", "OKB-USDT-SWAP", "BNB-USDT-SWAP"}
            if name == "h2l2"
            else {"ETH-USDT-SWAP", "SOL-USDT-SWAP", "XRP-USDT-SWAP", "BNB-USDT-SWAP"}
            if name == "mid50"
            else {"BTC-USDT-SWAP", "ETH-USDT-SWAP"}
            if name == "ribbon"
            else universe
        )
        assert set(cfg.universe) == expected
        assert cfg.entry_mode == "structure_signal"
        assert set(structure_kinds_for(cfg)) == set(kinds)


def test_bias_profile_is_five_by_five_isolated():
    cfg = _profile("bias")
    assert cfg.enabled is False
    assert cfg.entry_mode == "bias_sma"
    assert cfg.leverage == "7"
    assert cfg.margin_mode == "isolated"
    assert cfg.max_levels == 5
    assert cfg.max_levels_per_instrument == 5
    assert cfg.margin_pct_per_level == "1.00"
    assert cfg.wave_gap_pct == "1.50"
    assert cfg.take_profit_target_net_pct == "1.20"
    assert cfg.max_instrument_margin_pct == "5"
    assert cfg.max_total_margin_pct == "25"
    assert cfg.signal_timeframe == "2h"
    assert cfg.direction == "both"
    assert cfg.ranking_limit == 5
    assert cfg.profile_label == "逐仓开仓"
    raw = yaml.safe_load((ROOT / "config" / "strategy.demo.yaml").read_text(encoding="utf-8"))
    assert raw["strategies"]["bias"]["bias"]["compound"] is True
    assert raw["strategies"]["bias"]["bias"]["persist_bars"] == 2
    assert raw["strategies"]["bias_cross"]["bias"]["persist_bars"] == 2
    assert cfg.universe == [
        "ZEC-USDT-SWAP",
        "SOL-USDT-SWAP",
        "XRP-USDT-SWAP",
        "HYPE-USDT-SWAP",
        "PEPE-USDT-SWAP",
    ]
    assert "BTC-USDT-SWAP" not in cfg.universe
    assert "ETH-USDT-SWAP" not in cfg.universe
    assert _profile("ribbon").leverage == "10"


def test_bias_cross_profile_uses_cross_margin():
    cfg = _profile("bias_cross")
    iso = _profile("bias")
    assert cfg.enabled is True
    assert cfg.entry_mode == "bias_sma"
    assert cfg.margin_mode == "cross"
    assert cfg.profile_label == "混合开仓"
    assert cfg.universe == iso.universe
    assert cfg.leverage == iso.leverage
    assert cfg.max_levels == iso.max_levels
    assert cfg.wave_gap_pct == iso.wave_gap_pct
    assert cfg.take_profit_target_net_pct == iso.take_profit_target_net_pct


def test_demo_run_exposes_isolated_and_cross_bias():
    from app.config.loader import enabled_profile_names

    assert enabled_profile_names(ROOT / "config" / "strategy.demo.yaml") == ("bias_cross",)
    assert _profile("ribbon").structure_target_r == "2.00"
    assert _profile("ribbon").structure_stop_multiplier == "1.00"
    assert _profile("ribbon").direction == "both"
    assert _profile("mid50").structure_target_r == "3.00"
    assert _profile("mid50").structure_stop_multiplier == "1.50"
    assert _profile("h2l2").structure_target_r == "1.00"
    assert _profile("h2l2").structure_stop_multiplier == "2.00"
    assert _profile("mid50_all").direction == "both"


def test_live_trading_allowed_when_env_is_live(tmp_path):
    text = (ROOT / "config" / "strategy.demo.yaml").read_text(encoding="utf-8")
    path = tmp_path / "live.yaml"
    path.write_text(text, encoding="utf-8")
    config = load_strategy_config(path)
    assert config.trading_environment == "live"
    assert config.live_trading_enabled is True


def test_demo_yaml_cannot_enable_live(tmp_path):
    text = (ROOT / "config" / "strategy.demo.yaml").read_text(encoding="utf-8")
    text = text.replace("trading_environment: live", "trading_environment: demo")
    path = tmp_path / "bad.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(RuntimeError):
        load_strategy_config(path)


def test_okx_bar_normalizes_hourly_timeframes():
    from app.core.scheduler_time import okx_bar

    assert okx_bar("2h") == "2H"
    assert okx_bar("15m") == "15m"
