from dataclasses import dataclass
from decimal import Decimal

from app.core.decimal_utils import ONE, ZERO, pct_to_ratio


@dataclass(frozen=True, slots=True)
class PositionLot:
    price: Decimal
    contracts: Decimal
    fee: Decimal
    notional: Decimal


@dataclass(frozen=True, slots=True)
class TakeProfitQuote:
    mode: str
    price: Decimal
    average_price: Decimal


def weighted_average_price(lots: list[PositionLot]) -> Decimal:
    total_contracts = sum((lot.contracts for lot in lots), ZERO)
    if total_contracts <= ZERO:
        raise ValueError("没有持仓无法计算均价")
    weighted = sum((lot.price * lot.contracts for lot in lots), ZERO)
    return weighted / total_contracts


def total_open_fee(lots: list[PositionLot]) -> Decimal:
    return sum((lot.fee for lot in lots), ZERO)


def total_contracts(lots: list[PositionLot]) -> Decimal:
    return sum((lot.contracts for lot in lots), ZERO)


def total_open_notional(lots: list[PositionLot]) -> Decimal:
    return sum((lot.notional for lot in lots), ZERO)


def stop_price_from_last_fill(
    last_price: Decimal, stop_pct: Decimal, *, short: bool = False
) -> Decimal:
    if last_price <= ZERO:
        raise ValueError("最后一档价格必须为正")
    if stop_pct <= ZERO:
        raise ValueError("止损比例必须为正")
    if short:
        return last_price * (ONE + pct_to_ratio(stop_pct))
    return last_price * (ONE - pct_to_ratio(stop_pct))


def stop_price_from_average(
    average_price: Decimal, drawdown_pct: Decimal, *, short: bool = False
) -> Decimal:
    if average_price <= ZERO:
        raise ValueError("均价必须为正")
    if drawdown_pct <= ZERO:
        raise ValueError("均价回撤止损必须为正")
    if short:
        return average_price * (ONE + pct_to_ratio(drawdown_pct))
    return average_price * (ONE - pct_to_ratio(drawdown_pct))


def trailing_stop_price(
    high_watermark: Decimal,
    trail_pct: Decimal,
    floor_price: Decimal,
    *,
    short: bool = False,
) -> Decimal:
    """做多：新高回撤 trail_pct，止损不低于已锁定的止盈价。
    做空：新低反弹 trail_pct，止损不高于已锁定的止盈价。"""
    if high_watermark <= ZERO:
        raise ValueError("水位价必须为正")
    if trail_pct <= ZERO:
        raise ValueError("移动止损比例必须为正")
    if floor_price <= ZERO:
        raise ValueError("止盈锁定价必须为正")
    if short:
        candidate = high_watermark * (ONE + pct_to_ratio(trail_pct))
        return candidate if candidate < floor_price else floor_price
    candidate = high_watermark * (ONE - pct_to_ratio(trail_pct))
    return candidate if candidate > floor_price else floor_price


def previous_level_price(level_prices: list[Decimal], filled_level: int) -> Decimal:
    if filled_level <= 1:
        return level_prices[0]
    idx = filled_level - 2
    return level_prices[idx]


def calculate_take_profit(
    *,
    mode: str,
    lots: list[PositionLot],
    target_pct: Decimal,
    target_net_pct: Decimal,
    taker_fee_pct: Decimal,
    level_prices: list[Decimal] | None = None,
    current_filled_level: int = 1,
    short: bool = False,
) -> TakeProfitQuote:
    avg = weighted_average_price(lots)
    if mode == "average_price_pct":
        mult = ONE - pct_to_ratio(target_pct) if short else ONE + pct_to_ratio(target_pct)
        return TakeProfitQuote(mode=mode, price=avg * mult, average_price=avg)
    if mode == "net_profit_pct":
        open_fee = total_open_fee(lots)
        contracts = total_contracts(lots)
        if contracts <= ZERO:
            raise ValueError("持仓数量为 0")
        # 线性合约：close_notional = open_notional / avg * tp
        open_notional = total_open_notional(lots)
        unit = open_notional / avg
        fee_ratio = pct_to_ratio(taker_fee_pct)
        net_ratio = pct_to_ratio(target_net_pct)
        if short:
            # tp = [avg*(1-r) - open_fee/unit] / (1+f)
            numerator = avg * (ONE - net_ratio) - (open_fee / unit)
            denominator = ONE + fee_ratio
            if numerator <= ZERO:
                raise ValueError("做空止盈价无效")
        else:
            # tp = [avg*(1+r) + open_fee/unit] / (1-f)
            numerator = avg * (ONE + net_ratio) + (open_fee / unit)
            denominator = ONE - fee_ratio
        if denominator <= ZERO:
            raise ValueError("手续费率无效")
        return TakeProfitQuote(mode=mode, price=numerator / denominator, average_price=avg)
    if mode == "previous_level":
        if not level_prices:
            raise ValueError("previous_level 模式需要档位价格")
        return TakeProfitQuote(
            mode=mode,
            price=previous_level_price(level_prices, current_filled_level),
            average_price=avg,
        )
    raise ValueError(f"未知止盈模式: {mode}")
