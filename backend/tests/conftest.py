from pathlib import Path

from app.config.loader import load_strategy_config

ROOT = Path(__file__).resolve().parents[2]


def demo_config():
    return load_strategy_config(ROOT / "config" / "strategy.demo.yaml")
