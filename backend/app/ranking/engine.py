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


# 预上市/预报价合约成交价可与标记价严重偏离（如 LIT fillPx≈25 vs mark≈8），禁止交易。
BLOCKED_OPEN_TYPES = frozenset({"pre_quote"})


def is_tradable_open_type(open_type: str | None) -> bool:
    if not open_type:
        return True
    return open_type not in BLOCKED_OPEN_TYPES


def is_tradeable_instrument(instrument: dict) -> bool:
    inst_id = str(instrument.get("instId") or "")
    return (
        not is_excluded_inst(inst_id)
        and is_tradable_open_type(instrument.get("openType"))
        and is_tradable_usdt_swap(
            str(instrument.get("instType") or ""),
            str(instrument.get("settleCcy") or ""),
            str(instrument.get("state") or ""),
        )
    )


def is_tradable_usdt_swap(
    inst_type: str,
    settle_ccy: str,
    state: str,
) -> bool:
    return inst_type == "SWAP" and settle_ccy == "USDT" and state == "live"


def is_liquid_enough(quote_volume_est: Decimal, min_quote_volume: Decimal) -> bool:
    if min_quote_volume <= ZERO:
        return True
    return quote_volume_est >= min_quote_volume


# 模拟盘偶发 open24h≈0 或新上线合约，会算出百万级「涨幅」并霸榜。
# 超过该绝对值的 24h 涨跌幅视为脏数据，不参与开仓名次（持仓掉榜仍看原始榜）。
DEFAULT_MAX_ABS_CHANGE_24H_PCT = Decimal("200")


def is_sane_change_24h(
    change_24h: Decimal,
    max_abs_change_24h_pct: Decimal = DEFAULT_MAX_ABS_CHANGE_24H_PCT,
) -> bool:
    if max_abs_change_24h_pct <= ZERO:
        return True
    return abs(change_24h) <= max_abs_change_24h_pct


def take_open_slots(items: list, limit: int, banned: set[str] | None = None) -> list:
    """跳过本策略已强平的币，把开仓/持仓名额让给后面的可交易币。"""
    blocked = banned or set()
    out = []
    for item in items:
        inst_id = getattr(item, "inst_id", None)
        if inst_id in blocked:
            continue
        out.append(item)
        if len(out) >= limit:
            break
    return out


def take_entry_slots(
    items: list,
    limit: int,
    skip: int = 0,
    banned: set[str] | None = None,
) -> list:
    """只从液态榜前 limit 名开新仓，跳过最热的 skip 名。

    被 ban 的币从 4～limit 里拿掉，不把 limit 之后的名次补进来。
    持仓是否保留仍由 hold_limit 决定，进了前 skip 名不会只因为变热就被平掉。
    """
    blocked = banned or set()
    window = items[: max(limit, 0)]
    skipped = 0
    out = []
    for item in window:
        inst_id = getattr(item, "inst_id", None)
        if skipped < skip:
            skipped += 1
            continue
        if inst_id in blocked:
            continue
        out.append(item)
    return out


def rank_candidates(
    candidates: list[RankingCandidate],
    limit: int,
    min_quote_volume: Decimal | None = None,
    max_abs_change_24h_pct: Decimal | None = DEFAULT_MAX_ABS_CHANGE_24H_PCT,
) -> list[RankingCandidate]:
    min_vol = min_quote_volume if min_quote_volume is not None else ZERO
    max_chg = (
        max_abs_change_24h_pct
        if max_abs_change_24h_pct is not None
        else DEFAULT_MAX_ABS_CHANGE_24H_PCT
    )
    valid = [
        item
        for item in candidates
        if is_tradable_usdt_swap(item.inst_type, item.settle_ccy, item.state)
        and item.last > ZERO
        and item.open_24h > ZERO
        and not is_excluded_inst(item.inst_id)
        and is_liquid_enough(item.quote_volume_est, min_vol)
        and is_sane_change_24h(item.change_24h, max_chg)
    ]
    ordered = sorted(valid, key=lambda item: item.change_24h, reverse=True)
    return ordered[:limit]


def estimate_quote_volume(vol_ccy_24h: Decimal, last: Decimal) -> Decimal:
    """USDT 线性永续没有官方 quote 成交额字段时，用 base 量 × 最新价估算。"""
    return vol_ccy_24h * last
