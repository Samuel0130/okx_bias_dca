import pytest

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
    assert view["hypothesis"]["direction"] == "short_only"


def test_ranking_uses_top_three_without_skip():
    config = demo_config()
    assert config.ranking_limit == 3
    assert config.ranking_skip == 0


def test_all_profiles_are_scalp_short_on_pullback():
    """三套账本：涨幅榜前三，等反弹后开空。"""
    for name in ("short", "wave", "pullback"):
        config = _profile(name)
        assert config.entry_mode == "pullback_on_rank"
        assert config.direction in {"short", "short_only"}
        assert config.pullback_timeout_minutes > 0
        assert config.max_levels == 1
        assert config.ledger_initial_equity_usdt == "1000"


def test_profile_a_tight_5m():
    config = _profile("short")
    assert config.profile_label == "空A·5m"
    assert config.pullback_pct == "1.50"
    assert config.take_profit_target_net_pct == "0.80"
    assert config.stop_loss_max_avg_drawdown_pct == "1.50"
    assert config.max_hold_minutes == 5
    assert config.margin_pct_per_level == "2.00"


def test_profile_b_mid_10m():
    config = _profile("wave")
    assert config.profile_label == "空B·10m"
    assert config.pullback_pct == "2.00"
    assert config.take_profit_target_net_pct == "1.00"
    assert config.stop_loss_max_avg_drawdown_pct == "2.00"
    assert config.max_hold_minutes == 10


def test_profile_c_mirror_15m():
    config = _profile("pullback")
    assert config.profile_label == "空C·15m"
    assert config.pullback_pct == "2.50"
    assert config.take_profit_target_net_pct == "1.50"
    assert config.stop_loss_max_avg_drawdown_pct == "3.00"
    assert config.max_hold_minutes == 15


def test_profiles_disable_last_level_stop_in_favour_of_average_stop():
    for name in ("short", "wave", "pullback"):
        config = _profile(name)
        assert config.stop_loss_after_last_level_pct == "0"
        assert config.stop_loss_enabled is True


def test_profiles_use_unconditional_max_hold():
    holds = {_profile("short").max_hold_minutes, _profile("wave").max_hold_minutes, _profile("pullback").max_hold_minutes}
    assert holds == {5, 10, 15}
    for name in ("short", "wave", "pullback"):
        assert _profile(name).time_stop_after_minutes == 0


def test_profiles_disable_trail_so_fixed_take_profit_fires():
    for name in ("short", "wave", "pullback"):
        assert _profile(name).take_profit_trail_min_levels == 99


def test_live_trading_rejected_in_yaml(tmp_path):
    text = (ROOT / "config" / "strategy.demo.yaml").read_text(encoding="utf-8")
    text = text.replace("live_trading_enabled: false", "live_trading_enabled: true")
    path = tmp_path / "bad.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(RuntimeError):
        load_strategy_config(path)
