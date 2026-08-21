import pytest

from app.config.loader import load_strategy_config
from tests.conftest import ROOT, demo_config


def test_config_splits_confirmed_and_hypothesis():
    config = demo_config()
    view = config.public_view()
    assert view["hypothesis_label"] == "待验证规则"
    assert view["confirmed"]["ranking_limit"] == 3
    assert view["hypothesis"]["entry_mode"] == "immediate_on_rank"


def test_wave_profile_uses_four_levels():
    config = load_strategy_config(ROOT / "config" / "strategy.demo.yaml", profile="wave")
    assert config.profile_id == "wave"
    assert config.max_levels == 4
    assert config.margin_pct_per_level == "3.33"
    assert config.max_levels_per_instrument == 4
    assert config.stop_loss_max_avg_drawdown_pct == "7.00"
    assert config.time_stop_after_minutes == 0


def test_short_profile_is_single_level():
    config = demo_config()
    assert config.profile_id == "short"
    assert config.max_levels == 1
    assert config.margin_pct_per_level == "2.00"
    assert config.entry_mode == "immediate_on_rank"
    assert config.time_stop_after_minutes == 30
    assert config.ranking_min_quote_volume_usdt == "1000000"
    assert config.skip_after_liquidation is True


def test_pullback_profile_waits_for_dip():
    config = load_strategy_config(ROOT / "config" / "strategy.demo.yaml", profile="pullback")
    assert config.profile_id == "pullback"
    assert config.entry_mode == "pullback_on_rank"
    assert config.pullback_pct == "1.00"
    assert config.max_levels == 1
    assert config.time_stop_after_minutes == 30


def test_live_trading_rejected_in_yaml(tmp_path):
    text = (ROOT / "config" / "strategy.demo.yaml").read_text(encoding="utf-8")
    text = text.replace("live_trading_enabled: false", "live_trading_enabled: true")
    path = tmp_path / "bad.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(RuntimeError):
        load_strategy_config(path)
