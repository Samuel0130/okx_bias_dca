from datetime import datetime, timezone
from decimal import Decimal

from app.core.decimal_utils import D, ZERO
from app.exchange.base import ExchangeClient
from app.ranking.engine import (
    RankingCandidate,
    change_24h_pct,
    estimate_quote_volume,
    is_tradeable_instrument,
)


def parse_ticker(
    ticker: dict,
    instrument: dict,
) -> RankingCandidate | None:
    inst_id = ticker.get("instId") or ""
    last_raw = ticker.get("last") or ""
    open_raw = ticker.get("open24h") or ""
    if not inst_id or not last_raw or not open_raw:
        return None
    try:
        last = D(last_raw)
        open_24h = D(open_raw)
        if last <= ZERO or open_24h <= ZERO:
            return None
        vol_24h = D(ticker.get("vol24h") or "0")
        vol_ccy_24h = D(ticker.get("volCcy24h") or "0")
        ts_ms = int(ticker.get("ts") or "0")
        change = change_24h_pct(last, open_24h)
    except (TypeError, ValueError):
        return None
    return RankingCandidate(
        inst_id=inst_id,
        last=last,
        open_24h=open_24h,
        change_24h=change,
        vol_24h=vol_24h,
        vol_ccy_24h=vol_ccy_24h,
        quote_volume_est=estimate_quote_volume(vol_ccy_24h, last),
        ts_ms=ts_ms,
        state=instrument.get("state") or "",
        settle_ccy=instrument.get("settleCcy") or "",
        inst_type=instrument.get("instType") or ticker.get("instType") or "",
    )


async def collect_candidates(
    client: ExchangeClient,
    inst_type: str = "SWAP",
    settle_ccy: str = "USDT",
) -> tuple[list[RankingCandidate], dict[str, dict], int]:
    instruments = await client.get_instruments(inst_type)
    instrument_map = {
        item["instId"]: item
        for item in instruments
        if item.get("instType") == inst_type
        and item.get("settleCcy") == settle_ccy
        and item.get("state") == "live"
        and is_tradeable_instrument(item)
    }
    tickers = await client.get_tickers(inst_type)
    candidates: list[RankingCandidate] = []
    max_ts = 0
    for ticker in tickers:
        inst_id = ticker.get("instId")
        instrument = instrument_map.get(inst_id or "")
        if instrument is None:
            continue
        parsed = parse_ticker(ticker, instrument)
        if parsed is None:
            continue
        candidates.append(parsed)
        max_ts = max(max_ts, parsed.ts_ms)
    return candidates, instrument_map, max_ts


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def isoformat_z(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
