from pathlib import Path

from app.config.loader import load_strategy_config

ROOT = Path(__file__).resolve().parents[2]


def demo_config():
    # 行为测试显式启用；提交入库的 demo 配置会因 OOS 未通过而禁开新仓。
    return load_strategy_config(ROOT / "config" / "strategy.demo.yaml").model_copy(
        update={"enabled": True}
    )


def engine_config(profile: str = "short", **overrides):
    """行为测试专用配置。

    yaml 里的止盈、止损、持有时间是回测调出来的，会随调参变动。行为测试要断言
    的是引擎逻辑而不是某一版参数，所以这里显式钉死相关字段，再按需覆盖。
    """
    config = load_strategy_config(ROOT / "config" / "strategy.demo.yaml", profile)
    fixed = {
        "enabled": True,
        "direction": "long_only",
        "take_profit_target_pct": "0.50",
        "take_profit_target_net_pct": "0.50",
        "take_profit_trail_enabled": True,
        "take_profit_trail_pct": "3.33",
        "take_profit_trail_min_levels": 1,
        "stop_loss_enabled": True,
        "stop_loss_after_last_level_pct": "3.33",
        "stop_loss_max_avg_drawdown_pct": "7.00",
        "time_stop_after_minutes": 0,
        "max_hold_minutes": 0,
        "pullback_timeout_minutes": 0,
        "wave_gap_pct": "3.33",
    }
    fixed.update(overrides)
    return config.model_copy(update=fixed)
