"""交易方向：配置里的 long_only / short_only → OKX posSide。"""


def trade_side(direction: str | None) -> str:
    """返回 'long' 或 'short'（对应 OKX posSide）。"""
    raw = (direction or "long").strip().lower()
    if raw in {"short", "short_only"}:
        return "short"
    return "long"


def is_short(direction: str | None) -> bool:
    return trade_side(direction) == "short"
