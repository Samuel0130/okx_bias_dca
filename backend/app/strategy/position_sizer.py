from dataclasses import dataclass
from decimal import Decimal

from app.core.decimal_utils import D, ZERO, pct_to_ratio


@dataclass(frozen=True, slots=True)
class SizeQuote:
    margin: Decimal
    notional: Decimal
    mode: str


def quote_position_size(
    *,
    mode: str,
    equity: Decimal,
    leverage: Decimal,
    margin_pct_per_level: Decimal,
    fixed_margin_usdt: Decimal,
    fixed_notional_usdt: Decimal,
    total_margin_pct: Decimal,
    ranking_limit: int,
) -> SizeQuote:
    if leverage <= ZERO:
        raise ValueError("杠杆必须为正")
    if mode == "equity_margin_pct":
        margin = equity * pct_to_ratio(margin_pct_per_level)
        return SizeQuote(margin=margin, notional=margin * leverage, mode=mode)
    if mode == "fixed_margin":
        return SizeQuote(
            margin=fixed_margin_usdt,
            notional=fixed_margin_usdt * leverage,
            mode=mode,
        )
    if mode == "fixed_notional":
        margin = fixed_notional_usdt / leverage
        return SizeQuote(margin=margin, notional=fixed_notional_usdt, mode=mode)
    if mode == "split_total_budget":
        if ranking_limit <= 0:
            raise ValueError("ranking_limit 必须为正")
        total_margin = equity * pct_to_ratio(total_margin_pct)
        margin = total_margin / Decimal(ranking_limit)
        return SizeQuote(margin=margin, notional=margin * leverage, mode=mode)
    raise ValueError(f"未知仓位模式: {mode}")
