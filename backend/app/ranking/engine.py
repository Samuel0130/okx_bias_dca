from dataclasses import dataclass
from decimal import Decimal

from app.core.decimal_utils import HUNDRED, ZERO


def change_24h_pct(last: Decimal, open_24h: Decimal) -> Decimal:
    if open_24h <= ZERO:
        raise ValueError("24小时开盘价必须为正")
    return (last - open_24h) / open_24h * HUNDRED


@dataclass(frozen=True, slots=True)
class RankingCandidate:
    inst_id: str
    last: Decimal
    open_24h: Decimal
    change_24h: Decimal
    vol_24h: Decimal
    vol_ccy_24h: Decimal
    quote_volume_est: Decimal
    ts_ms: int
    state: str
    settle_ccy: str
    inst_type: str


def is_excluded_inst(inst_id: str) -> bool:
    """OKX 模拟盘测试合约（TEST01 等）不参与涨幅榜和交易。"""
    base = (inst_id or "").split("-", 1)[0].upper()
    return base.startswith("TEST")


def is_tradable_usdt_swap(
    inst_type: str,
    settle_ccy: str,
    state: str,
) -> bool:
    return inst_type == "SWAP" and settle_ccy == "USDT" and state == "live"


def rank_candidates(
    candidates: list[RankingCandidate],
    limit: int,
) -> list[RankingCandidate]:
    valid = [
        item
        for item in candidates
        if is_tradable_usdt_swap(item.inst_type, item.settle_ccy, item.state)
        and item.last > ZERO
        and item.open_24h > ZERO
        and not is_excluded_inst(item.inst_id)
    ]
    ordered = sorted(valid, key=lambda item: item.change_24h, reverse=True)
    return ordered[:limit]


def estimate_quote_volume(vol_ccy_24h: Decimal, last: Decimal) -> Decimal:
    """USDT 线性永续没有官方 quote 成交额字段时，用 base 量 × 最新价估算。"""
    return vol_ccy_24h * last
