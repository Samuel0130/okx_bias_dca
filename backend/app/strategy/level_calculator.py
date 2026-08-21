from dataclasses import dataclass
from decimal import Decimal

from app.core.decimal_utils import D, ONE, ZERO, pct_to_ratio, quantize_to_step


@dataclass(frozen=True, slots=True)
class WaveLevelQuote:
    level_number: int
    target_price: Decimal


def calculate_level_price(
    anchor_price: Decimal,
    gap_pct: Decimal,
    level_number: int,
    mode: str,
) -> Decimal:
    if level_number < 1:
        raise ValueError("档位编号从 1 开始")
    if anchor_price <= ZERO:
        raise ValueError("基准价必须为正")
    if gap_pct <= ZERO:
        raise ValueError("波差必须为正")
    gap = pct_to_ratio(gap_pct)
    if mode == "linear":
        factor = ONE - gap * Decimal(level_number - 1)
        if factor <= ZERO:
            raise ValueError(f"线性档位 {level_number} 价格非正")
        return anchor_price * factor
    if mode == "geometric":
        return anchor_price * (ONE - gap) ** (level_number - 1)
    raise ValueError(f"未知档位算法: {mode}")


def build_wave_levels(
    anchor_price: Decimal,
    gap_pct: Decimal,
    max_levels: int,
    mode: str,
    tick_sz: Decimal | None = None,
    rounding: str = "floor",
) -> list[WaveLevelQuote]:
    levels: list[WaveLevelQuote] = []
    for n in range(1, max_levels + 1):
        raw = calculate_level_price(anchor_price, gap_pct, n, mode)
        price = quantize_to_step(raw, tick_sz, rounding) if tick_sz is not None else raw
        if price <= ZERO:
            raise ValueError(f"档位 {n} 取整后价格非正")
        levels.append(WaveLevelQuote(level_number=n, target_price=price))
    return levels


def crossed_unfilled_levels(
    levels: list[WaveLevelQuote],
    filled_levels: set[int],
    market_price: Decimal,
    behavior: str,
) -> list[WaveLevelQuote]:
    """做多 DCA：市价跌破或触及目标价视为跨过该档。"""
    crossed = [
        level
        for level in levels
        if level.level_number not in filled_levels and market_price <= level.target_price
    ]
    if not crossed:
        return []
    if behavior == "all_crossed":
        return crossed
    if behavior == "pause_and_alert":
        if len(crossed) > 1:
            return crossed
        return crossed
    if behavior == "nearest_only":
        nearest = min(crossed, key=lambda item: abs(item.target_price - market_price))
        return [nearest]
    raise ValueError(f"未知跨档行为: {behavior}")
