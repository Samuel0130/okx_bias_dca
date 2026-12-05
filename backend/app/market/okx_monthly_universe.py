"""每月 1 号用上月 OKX 加密 USDT 永续成交额前五换 BIAS 币池。下单仍走 Gate。"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import httpx

OKX_REST = "https://www.okx.com"
EXCLUDE_BASE = {"BTC", "ETH"}
CRYPTO_CATEGORY = "1"
TOP_N = 5
CANDIDATE_N = 50
_UNIVERSE_OVERRIDE: Path | None = None


@dataclass(frozen=True, slots=True)
class MonthlyUniverse:
    source_month: str
    universe: list[str]
    volumes: list[dict[str, Any]]
    updated_at: str


def monthly_universe_path() -> Path:
    if _UNIVERSE_OVERRIDE is not None:
        return _UNIVERSE_OVERRIDE
    return Path(__file__).resolve().parents[3] / "data" / "okx_monthly_universe.json"


def previous_month(now: datetime) -> str:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    year, month = now.year, now.month
    if month == 1:
        return f"{year - 1}-12"
    return f"{year}-{month - 1:02d}"


def month_bounds_ms(yyyy_mm: str) -> tuple[int, int]:
    year, month = (int(part) for part in yyyy_mm.split("-"))
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def needs_refresh(stored: MonthlyUniverse | None, now: datetime) -> bool:
    want = previous_month(now)
    if stored is None:
        return True
    if stored.source_month != want:
        return True
    return len(stored.universe) < TOP_N


def quote_volume_24h(ticker: dict[str, Any]) -> float:
    last = float(ticker.get("last") or 0)
    vol_ccy = float(ticker.get("volCcy24h") or 0)
    if last <= 0:
        return 0.0
    return vol_ccy * last


def month_volume_from_candles(bars: Iterable[list[Any]], start_ms: int, end_ms: int) -> float:
    total = 0.0
    for bar in bars:
        if not bar:
            continue
        ts = int(bar[0])
        if ts < start_ms or ts >= end_ms:
            continue
        if len(bar) >= 8 and bar[7] not in (None, ""):
            total += float(bar[7] or 0)
        elif len(bar) >= 7:
            close = float(bar[4] or 0)
            vol_ccy = float(bar[6] or 0)
            total += vol_ccy * close
    return total


def select_universe(
    ranked: list[tuple[str, float]],
    gate_live: set[str],
    *,
    n: int = TOP_N,
    previous: list[str] | None = None,
) -> list[str]:
    picked: list[str] = []
    seen: set[str] = set()
    for inst_id, _vol in ranked:
        if inst_id in seen or inst_id not in gate_live:
            continue
        picked.append(inst_id)
        seen.add(inst_id)
        if len(picked) >= n:
            return picked
    for inst_id in previous or []:
        if inst_id in seen or inst_id not in gate_live:
            continue
        picked.append(inst_id)
        seen.add(inst_id)
        if len(picked) >= n:
            break
    return picked


def load_monthly_universe(path: Path | None = None) -> MonthlyUniverse | None:
    file_path = path or monthly_universe_path()
    if not file_path.exists():
        return None
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    universe = [str(item) for item in (raw.get("universe") or []) if str(item).strip()]
    if not universe:
        return None
    return MonthlyUniverse(
        source_month=str(raw.get("sourceMonth") or ""),
        universe=universe,
        volumes=list(raw.get("volumes") or []),
        updated_at=str(raw.get("updatedAt") or ""),
    )


def save_monthly_universe(snapshot: MonthlyUniverse, path: Path | None = None) -> Path:
    file_path = path or monthly_universe_path()
    file_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "sourceMonth": snapshot.source_month,
        "universe": snapshot.universe,
        "volumes": snapshot.volumes,
        "updatedAt": snapshot.updated_at,
    }
    file_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return file_path


def apply_bias_universe(configs: Iterable[Any], universe: list[str]) -> None:
    coins = list(universe)
    for config in configs:
        if getattr(config, "entry_mode", "") in {"bias_sma"}:
            config.universe = list(coins)


async def _okx_json(http: httpx.AsyncClient, path: str, params: dict[str, Any] | None = None) -> list[Any]:
    response = await http.get(f"{OKX_REST}{path}", params=params, timeout=20.0)
    response.raise_for_status()
    body = response.json()
    if str(body.get("code") or "0") != "0":
        raise RuntimeError(str(body.get("msg") or "OKX 请求失败"))
    data = body.get("data") or []
    return data if isinstance(data, list) else []


async def rank_okx_month(
    http: httpx.AsyncClient,
    yyyy_mm: str,
    *,
    candidate_n: int = CANDIDATE_N,
) -> list[tuple[str, float]]:
    instruments = await _okx_json(http, "/api/v5/public/instruments", {"instType": "SWAP"})
    crypto = {
        str(row.get("instId") or "")
        for row in instruments
        if str(row.get("instCategory") or "") == CRYPTO_CATEGORY
        and str(row.get("instId") or "").endswith("-USDT-SWAP")
        and str(row.get("instId") or "").split("-")[0] not in EXCLUDE_BASE
        and str(row.get("state") or "") == "live"
    }
    tickers = await _okx_json(http, "/api/v5/market/tickers", {"instType": "SWAP"})
    day_rank = []
    for row in tickers:
        inst_id = str(row.get("instId") or "")
        if inst_id not in crypto:
            continue
        day_rank.append((quote_volume_24h(row), inst_id))
    day_rank.sort(reverse=True)
    watch = [inst_id for _vol, inst_id in day_rank[:candidate_n]]
    start_ms, end_ms = month_bounds_ms(yyyy_mm)
    monthly: list[tuple[str, float]] = []
    for inst_id in watch:
        bars = await _okx_json(
            http,
            "/api/v5/market/history-candles",
            {"instId": inst_id, "bar": "1D", "after": str(end_ms), "limit": "40"},
        )
        monthly.append((inst_id, month_volume_from_candles(bars, start_ms, end_ms)))
        await asyncio.sleep(0.05)
    monthly.sort(key=lambda item: item[1], reverse=True)
    return monthly


async def ensure_current_universe(
    *,
    gate_live: set[str],
    now: datetime | None = None,
    http: httpx.AsyncClient | None = None,
    force: bool = False,
) -> tuple[bool, MonthlyUniverse | None]:
    """若当前存储不是「上个月」的前五，就重算并落盘。"""
    now = now or datetime.now(timezone.utc)
    source_month = previous_month(now)
    stored = load_monthly_universe()
    if not force and not needs_refresh(stored, now):
        return False, stored
    own_http = http is None
    client = http or httpx.AsyncClient(headers={"User-Agent": "okx-dca-monthly-universe"}, trust_env=False)
    try:
        ranked = await rank_okx_month(client, source_month)
    finally:
        if own_http:
            await client.aclose()
    universe = select_universe(ranked, gate_live, previous=stored.universe if stored else None)
    if not universe:
        return False, stored
    snapshot = MonthlyUniverse(
        source_month=source_month,
        universe=universe,
        volumes=[{"instId": inst_id, "quoteVol": vol} for inst_id, vol in ranked[:20]],
        updated_at=now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    save_monthly_universe(snapshot)
    changed = stored is None or stored.universe != snapshot.universe or stored.source_month != snapshot.source_month
    return changed, snapshot
