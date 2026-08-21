"""回放必须调用与实时相同的 StrategyEngine。"""

from app.strategy.engine import StrategyEngine


def engine_for_replay(config):
    return StrategyEngine(config)
