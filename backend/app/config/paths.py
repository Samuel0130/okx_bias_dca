from pathlib import Path


def resolve_strategy_config_path(raw: str) -> str:
    candidates = [
        Path(raw),
        Path(__file__).resolve().parents[3] / "config" / "strategy.demo.yaml",
        Path.cwd() / "config" / "strategy.demo.yaml",
        Path.cwd().parent / "config" / "strategy.demo.yaml",
    ]
    for path in candidates:
        if path.exists():
            return str(path.resolve())
    raise FileNotFoundError(f"找不到策略配置: {raw}")
