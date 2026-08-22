from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from time import time

from app.core.decimal_utils import D, ZERO, pct_to_ratio


@dataclass(frozen=True, slots=True)
class QuoteGuard:
    last: Decimal
    bid: Decimal | None
    ask: Decimal | None
    ts_ms: int
    trigger_price: Decimal | None = None


def quote_age_ms(quote: QuoteGuard, now_ms: int | None = None) -> int:
    now = now_ms if now_ms is not None else int(time() * 1000)
    return max(0, now - quote.ts_ms)


def spread_pct(quote: QuoteGuard) -> Decimal | None:
    if quote.bid is None or quote.ask is None or quote.bid <= ZERO:
        return None
    return (quote.ask - quote.bid) / quote.bid


def deviation_from_trigger(quote: QuoteGuard) -> Decimal | None:
    if quote.trigger_price is None or quote.trigger_price <= ZERO:
        return None
    return abs(quote.last - quote.trigger_price) / quote.trigger_price


def can_submit_market(
    quote: QuoteGuard,
    *,
    max_quote_age_ms: int,
    max_slippage_pct: Decimal,
    now_ms: int | None = None,
    check_trigger_deviation: bool = True,
) -> tuple[bool, str]:
    if quote_age_ms(quote, now_ms) > max_quote_age_ms:
        return False, "行情超过有效期，禁止下单"
    spread = spread_pct(quote)
    if spread is not None and spread > pct_to_ratio(max_slippage_pct):
        return False, "买卖价差过大，禁止下单"
    if check_trigger_deviation:
        deviation = deviation_from_trigger(quote)
        if deviation is not None and deviation > pct_to_ratio(max_slippage_pct):
            return False, "当前价格偏离策略触发价过多，禁止下单"
    return True, "ok"


def can_submit_limit(
    quote: QuoteGuard,
    *,
    max_quote_age_ms: int,
    max_slippage_pct: Decimal,
    now_ms: int | None = None,
) -> tuple[bool, str]:
    """限价挂单的准入检查。

    挂单价就是策略触发价，成交价不会比它更差，所以不检查「当前价偏离触发价」——
    那个检查是为市价单防滑点的，用在挂单上会把正常的深度回踩误判成异常。
    价差过大仍然拦，因为那通常意味着盘口枯竭。
    """
    if quote_age_ms(quote, now_ms) > max_quote_age_ms:
        return False, "行情超过有效期，禁止下单"
    spread = spread_pct(quote)
    if spread is not None and spread > pct_to_ratio(max_slippage_pct):
        return False, "买卖价差过大，禁止下单"
    return True, "ok"


def request_exp_time_ms(request_expiry_ms: int, now_ms: int | None = None) -> str:
    now = now_ms if now_ms is not None else int(time() * 1000)
    return str(now + request_expiry_ms)
