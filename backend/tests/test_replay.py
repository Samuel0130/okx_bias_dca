from app.replay.runner import engine_for_replay
from app.strategy.engine import StrategyEngine
from tests.conftest import demo_config


def test_replay_uses_same_engine():
    config = demo_config()
    assert type(engine_for_replay(config)) is StrategyEngine
