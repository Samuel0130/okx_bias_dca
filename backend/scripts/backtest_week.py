"""过去一周、无未来函数的三策略回测。

涨幅榜只用已收盘的 15m K 线重建 24h 涨幅和成交额。
扫描发生在 15m 收盘后；开平仓成交价用随后 1m 的开盘/触及价，不用当根未走完的数据。
K 线内部做多路径：先低后高，避免同一根里先用到未来的高点再决定止损。
信号（回踩触价、止损、移动止损、到期）本根只确认，下一根 1m 才允许成交。
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config.loader import STRATEGY_PROFILES, load_strategy_config

# 涨幅榜九套（不含结构手册）。
RANKING_PROFILES = (
    "short",
    "wave",
    "pullback",
    "scalp_a",
    "scalp_b",
    "scalp_c",
    "short_fade",
    "wave_fade",
    "pullback_fade",
)
from app.core.decimal_utils import D, ONE, ZERO, pct_to_ratio
from app.ranking.engine import (
    RankingCandidate,
    change_24h_pct,
    estimate_quote_volume,
    is_excluded_inst,
    is_liquid_enough,
    is_sane_change_24h,
    take_entry_slots,
    take_open_slots,
)
from app.strategy.contract_size import InstrumentSpec, notional_of
from app.strategy.direction import is_short
from app.strategy.engine import (
    CycleState,
    Intent,
    IntentKind,
    StrategyEngine,
    apply_fill_to_cycle,
)
from app.strategy.level_calculator import WaveLevelQuote
from app.strategy.state_machine import CycleStatus
from app.strategy.take_profit import total_contracts, total_open_fee, weighted_average_price

UA = {"User-Agent": "okx-dca-backtest"}
CACHE = Path(r"C:/Users/jinto/Desktop/okx_dca/data/backtest_week")
OUT = Path(r"C:/Users/jinto/Desktop/okx_dca/data/week_backtest.json")
CONFIG = Path(r"C:/Users/jinto/Desktop/okx_dca/config/strategy.demo.yaml")
MIN_QUOTE = D("2000000")
MAX_ABS_CHG = D("200")
# 市价成交的固定不利滑点（%）。0 = 关闭。与线上「最多允许多偏」的闸门分开。
# 旧默认 3 会直接吃掉 1.5% 止盈，回测胜率会被滑点打成 0；改为接近 taker 冲击的 0.05%。
SLIPPAGE_PCT = D(os.environ.get("BACKTEST_SLIPPAGE_PCT", "0.05"))
# 限价：low 严格低于挂单价时，按该概率判定排队成交（1=旧行为≈100%触价成交）。
LIMIT_FILL_PROB = D(os.environ.get("BACKTEST_LIMIT_FILL_PROB", "1"))
# 市价：价格触达触发价时，按该概率判定能成交（模拟 WS 延迟、闸门拦截、吃单失败等）。
TOUCH_FILL_PROB = D(os.environ.get("BACKTEST_TOUCH_FILL_PROB", "1"))
BAR_15 = 15 * 60 * 1000
BAR_5 = 5 * 60 * 1000
BAR_1 = 60 * 1000
LIQ_PCT = D("10")  # 10x 逐仓大约 10% 穿仓
HOLD_RANK_N = 50
# OFFLINE=1 时只读 data/backtest_week 缓存，任何缺口直接跳过，保证同一窗口可重复复跑。
OFFLINE = os.environ.get("BACKTEST_OFFLINE") == "1"
_RATE = threading.Lock()
_LAST_REQ = 0.0


def _entry_ok(item: RankingCandidate) -> bool:
    return is_liquid_enough(item.quote_volume_est, MIN_QUOTE) and is_sane_change_24h(
        item.change_24h, MAX_ABS_CHG
    )


def within_entry_gate(last: Decimal, trigger: Decimal, max_slippage_pct: Decimal) -> bool:
    """对齐线上 can_submit_market 的触发价偏离检查。"""
    if max_slippage_pct <= ZERO or trigger <= ZERO or last <= ZERO:
        return True
    return abs(last - trigger) / trigger <= pct_to_ratio(max_slippage_pct)


def adverse_buy(px: Decimal, slip_pct: Decimal = SLIPPAGE_PCT) -> Decimal:
    """做多开仓：买贵。"""
    if slip_pct <= ZERO or px <= ZERO:
        return px
    return px * (ONE + pct_to_ratio(slip_pct))


def adverse_sell(px: Decimal, slip_pct: Decimal = SLIPPAGE_PCT) -> Decimal:
    """做多平仓：卖便宜。"""
    if slip_pct <= ZERO or px <= ZERO:
        return px
    return px * (ONE - pct_to_ratio(slip_pct))


def rate_limit(min_interval: float = 0.08) -> None:
    global _LAST_REQ
    with _RATE:
        now = time.time()
        wait = min_interval - (now - _LAST_REQ)
        if wait > 0:
            time.sleep(wait)
        _LAST_REQ = time.time()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def fetch_json(url: str, retries: int = 6) -> dict:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            rate_limit()
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except (
            urllib.error.URLError,
            http.client.HTTPException,  # 含 IncompleteRead，长时间批量拉取时会出现
            OSError,
            json.JSONDecodeError,
        ) as exc:
            last = exc
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"fetch failed {url}: {last}")


def load_instruments() -> dict[str, dict]:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / "instruments.json"
    fresh = path.exists() and now_utc().timestamp() - path.stat().st_mtime < 6 * 3600
    if path.exists() and (fresh or OFFLINE):
        rows = json.loads(path.read_text(encoding="utf-8"))
    else:
        data = fetch_json("https://www.okx.com/api/v5/public/instruments?instType=SWAP")
        rows = data.get("data") or []
        path.write_text(json.dumps(rows), encoding="utf-8")
        time.sleep(0.08)
    out = {}
    for item in rows:
        if (
            item.get("instType") == "SWAP"
            and item.get("settleCcy") == "USDT"
            and item.get("state") == "live"
            and item.get("ctType") == "linear"
            and not is_excluded_inst(item.get("instId") or "")
        ):
            out[item["instId"]] = item
    return out


def candle_path(bar: str, inst_id: str) -> Path:
    folder = CACHE / f"candles_{bar}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{inst_id.replace('/', '-')}.json"


def bar_duration_ms(bar: str) -> int:
    """Return the exact duration used for history pagination and coverage."""
    value = {"1m": BAR_1, "5m": BAR_5, "15m": BAR_15}.get(bar)
    if value is None:
        raise ValueError(f"unsupported candle interval: {bar}")
    return value


def fetch_history(inst_id: str, bar: str, start_ms: int, end_ms: int) -> list[list[str]]:
    path = candle_path(bar, inst_id)
    # OKX supports several history-candle granularities.  Treating every
    # non-1m bar as 15m silently truncated 5m downloads at the page guard
    # (roughly 8,300 rows for a multi-month request), leaving the beginning
    # of the requested window unavailable.  Keep the interval explicit so
    # pagination and cache coverage checks use the actual bar size.
    bar_ms = bar_duration_ms(bar)
    expected = max(1, (end_ms - start_ms) // bar_ms)
    cached: list[list[str]] = []
    if path.exists():
        cached = json.loads(path.read_text(encoding="utf-8"))
    in_range = [row for row in cached if start_ms <= int(row[0]) <= end_ms]
    if cached:
        first, last = int(cached[0][0]), int(cached[-1][0])
        # 只看首尾会把中间空洞当成齐全：BTC 缓存 7/16～8/21，但 7/24～7/31 只有 1 根。
        covered = (
            first <= start_ms + bar_ms
            and last >= end_ms - bar_ms
            and len(in_range) >= expected * 0.9
        )
        if OFFLINE or covered:
            return in_range
    if OFFLINE:
        return []
    out: list[list[str]] = []
    after = str(end_ms + 1)
    guard = 0
    max_pages = expected // 100 + 5
    while guard < max_pages:
        guard += 1
        url = (
            "https://www.okx.com/api/v5/market/history-candles"
            f"?instId={inst_id}&bar={bar}&after={after}&limit=100"
        )
        try:
            rows = fetch_json(url).get("data") or []
        except Exception as exc:
            print(f"  fetch fail {inst_id} {bar}: {exc}", flush=True)
            break
        if not rows:
            break
        stop = False
        for row in rows:
            ts = int(row[0])
            if ts < start_ms:
                stop = True
                continue
            if ts <= end_ms and str(row[8] if len(row) > 8 else "1") == "1":
                out.append(row)
        oldest = int(rows[-1][0])
        if stop or oldest <= start_ms:
            break
        after = str(oldest)
        if oldest + bar_ms > end_ms and not out:
            break
    out.sort(key=lambda row: int(row[0]))
    if cached:
        prev = {int(r[0]): r for r in cached}
        for row in out:
            prev[int(row[0])] = row
        merged = [prev[k] for k in sorted(prev)]
        path.write_text(json.dumps(merged), encoding="utf-8")
        return [row for row in merged if start_ms <= int(row[0]) <= end_ms]
    path.write_text(json.dumps(out), encoding="utf-8")
    return out


@dataclass
class Bars:
    ts: list[int]
    open: list[Decimal]
    high: list[Decimal]
    low: list[Decimal]
    close: list[Decimal]
    vol_ccy: list[Decimal]
    vol_prefix: list[Decimal]
    index: dict[int, int] = field(default_factory=dict)

    def at(self, ts: int) -> int | None:
        return self.index.get(ts)


def to_bars(rows: list[list[str]]) -> Bars:
    bars = Bars(ts=[], open=[], high=[], low=[], close=[], vol_ccy=[], vol_prefix=[ZERO], index={})
    for row in rows:
        ts = int(row[0])
        bars.index[ts] = len(bars.ts)
        bars.ts.append(ts)
        bars.open.append(D(row[1]))
        bars.high.append(D(row[2]))
        bars.low.append(D(row[3]))
        bars.close.append(D(row[4]))
        vol_ccy = D(row[6] or "0") if len(row) > 6 else ZERO
        bars.vol_ccy.append(vol_ccy)
        bars.vol_prefix.append(bars.vol_prefix[-1] + vol_ccy)
    return bars


def parse_dt_ms(raw: str | datetime) -> int:
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        return align_15m(int(dt.astimezone(timezone.utc).timestamp() * 1000))
    text = str(raw).replace("Z", "+00:00")
    if "+" not in text and text.count("-") <= 2:
        text = text + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        dt = datetime.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return align_15m(int(dt.astimezone(timezone.utc).timestamp() * 1000))


def load_live_rank_cache(path: Path) -> tuple[dict[int, list[RankingCandidate]], list[int]]:
    """Load production ranking_snapshots export keyed by 15m candle open ms."""
    data = json.loads(path.read_text(encoding="utf-8"))
    rank_cache: dict[int, list[RankingCandidate]] = {}
    for snap in data.get("snapshots") or []:
        ts_open = parse_dt_ms(snap["candle_open_at"])
        items: list[RankingCandidate] = []
        for row in snap.get("items") or []:
            last = D(row["last_price"])
            open_24h = D(row["open_24h"])
            vol = D(row.get("vol_24h") or "0")
            vol_ccy = D(row.get("vol_ccy_24h") or vol)
            items.append(
                RankingCandidate(
                    inst_id=row["inst_id"],
                    last=last,
                    open_24h=open_24h,
                    change_24h=D(row["change_24h"]),
                    vol_24h=vol,
                    vol_ccy_24h=vol_ccy,
                    quote_volume_est=D(row.get("quote_volume_est") or "0"),
                    ts_ms=ts_open + BAR_15,
                    state="live",
                    settle_ccy="USDT",
                    inst_type="SWAP",
                )
            )
        items.sort(key=lambda item: item.change_24h, reverse=True)
        rank_cache[ts_open] = items
    return rank_cache, sorted(rank_cache)


def ranking_at(
    ts_open: int,
    bars_15: dict[str, Bars],
    instruments: dict[str, dict],
) -> list[RankingCandidate]:
    """ts_open 是刚收盘的 15m 开盘时间。只用这根及更早的 K 线。"""
    lookback = ts_open - 24 * 60 * 60 * 1000
    out: list[RankingCandidate] = []
    for inst_id, bars in bars_15.items():
        i = bars.at(ts_open)
        j = bars.at(lookback)
        if i is None or j is None:
            continue
        last = bars.close[i]
        open_24h = bars.close[j]
        if last <= ZERO or open_24h <= ZERO:
            continue
        vol = bars.vol_prefix[i + 1] - bars.vol_prefix[j + 1]
        inst = instruments[inst_id]
        try:
            change = change_24h_pct(last, open_24h)
        except ValueError:
            continue
        out.append(
            RankingCandidate(
                inst_id=inst_id,
                last=last,
                open_24h=open_24h,
                change_24h=change,
                vol_24h=vol,
                vol_ccy_24h=vol,
                quote_volume_est=estimate_quote_volume(vol, last),
                ts_ms=ts_open + BAR_15,
                state=inst.get("state") or "live",
                settle_ccy=inst.get("settleCcy") or "USDT",
                inst_type=inst.get("instType") or "SWAP",
            )
        )
    out.sort(key=lambda item: item.change_24h, reverse=True)
    return out


@dataclass
class Trade:
    profile: str
    inst_id: str
    reason: str
    opened_at: int
    closed_at: int
    entry_rank: int
    levels: int
    pnl: Decimal
    fee: Decimal


@dataclass
class LedgerSim:
    profile: str
    config: object
    engine: StrategyEngine
    equity0: Decimal
    realized: Decimal = ZERO
    fees: Decimal = ZERO
    cycles: list[CycleState] = field(default_factory=list)
    banned: set[str] = field(default_factory=set)
    trades: list[Trade] = field(default_factory=list)
    curve: list[dict] = field(default_factory=list)
    pending_entry: dict[str, Intent] = field(default_factory=dict)
    pending_close: dict[str, Intent] = field(default_factory=dict)
    cycle_outcomes: dict[str, str] = field(default_factory=dict)
    last_cycle_closed_ms: dict[str, int] = field(default_factory=dict)


def spec_unit(inst: dict) -> Decimal:
    return D(inst.get("ctVal") or "0") * D(inst.get("ctMult") or "1")


def cycle_qty(cycle: CycleState) -> Decimal:
    return total_contracts(cycle.lots) if cycle.lots else ZERO


def mtm_pnl(cycle: CycleState, px: Decimal, inst: dict) -> Decimal:
    if not cycle.lots or px <= ZERO:
        return ZERO
    avg = weighted_average_price(cycle.lots)
    qty = cycle_qty(cycle)
    return (px - avg) * qty * spec_unit(inst)


def fill_px_for_buy(opened: Decimal, low: Decimal, target: Decimal) -> Decimal | None:
    if opened <= target:
        return opened
    if low <= target:
        return target
    return None


def _fill_roll(inst_id: str, ts: int, target: Decimal, prob: Decimal) -> bool:
    """Deterministic pseudo-random fill gate for reproducible backtests."""
    if prob >= ONE:
        return True
    if prob <= ZERO:
        return False
    digest = hashlib.sha256(f"{inst_id}:{ts}:{target}".encode()).hexdigest()
    bucket = D(str(int(digest[:8], 16))) / D(str(0xFFFFFFFF))
    return bucket < prob


def limit_buy_fill(
    opened: Decimal,
    low: Decimal,
    target: Decimal,
    *,
    inst_id: str = "",
    ts: int = 0,
    fill_prob: Decimal = LIMIT_FILL_PROB,
) -> tuple[Decimal, bool] | None:
    """限价买单成交判定，返回（成交价, 是否吃到 maker 费率）。

    开盘价已在挂单价下方时挂单会立刻吃掉对手盘，只能算 taker。
    盘中要严格跌破挂单价才算被动成交；仅触及不算，避免高估排队成交的概率。
    """
    if opened <= target:
        if inst_id and not _fill_roll(inst_id, ts, target, fill_prob):
            return None
        return opened, False
    if low < target:
        if inst_id and not _fill_roll(inst_id, ts, target, fill_prob):
            return None
        return target, True
    return None


def fill_px_for_sell(opened: Decimal, low: Decimal, stop: Decimal) -> Decimal | None:
    if opened <= stop:
        return opened
    if low <= stop:
        return stop
    return None


@dataclass
class MarketCache:
    """一个回测窗口的全部行情与涨幅榜快照，可被多次模拟复用。"""

    start_ms: int
    end_ms: int
    instruments: dict[str, dict]
    bars_15: dict[str, Bars]
    bars_1: dict[str, Bars]
    stamps: list[int]
    rank_cache: dict[int, list[RankingCandidate]]
    rank_source: str = "rebuilt"


def _assert_no_gaps(
    bars_15: dict[str, Bars],
    bars_1: dict[str, Bars],
    names: list[str],
    warmup_ms: int,
    start_ms: int,
    end_ms: int,
    log,
) -> None:
    """抓取失败只打印 fetch fail 不中断，缺口会让回测静默给出错误结论，所以在这里拦住。"""
    full_15 = 0
    if bars_15:
        want_15 = max(1, (end_ms - warmup_ms) // BAR_15)
        full_15 = sum(1 for b in bars_15.values() if len(b.ts) >= want_15 * 0.9)
    ratio_15 = full_15 / len(bars_15) if bars_15 else 0.0

    want_1 = max(1, (end_ms - (start_ms - BAR_15)) // BAR_1)
    full_1 = sum(1 for b in bars_1.values() if len(b.ts) >= want_1 * 0.9)
    have_1 = len(bars_1) / len(names) if names else 1.0
    ratio_1 = full_1 / len(names) if names else 1.0

    log(
        f"数据完整度：15m {full_15}/{len(bars_15)} 完整({ratio_15:.0%})，"
        f"1m {len(bars_1)}/{len(names)} 有数据({have_1:.0%})、{full_1} 完整({ratio_1:.0%})"
    )
    if ratio_15 >= 0.9 and have_1 >= 0.9 and ratio_1 >= 0.8:
        return
    msg = (
        f"K 线缺口过大：15m 完整 {ratio_15:.0%}（要求 90%），"
        f"1m 有数据 {have_1:.0%}（要求 90%）、完整 {ratio_1:.0%}（要求 80%）。"
        "抓取期间大概率断过网，此时回测仍会输出看似正常的数字。"
        "补齐数据后重跑，或设 BACKTEST_ALLOW_GAPS=1 明确接受缺口。"
    )
    if os.environ.get("BACKTEST_ALLOW_GAPS") == "1":
        log(f"警告（已允许缺口）：{msg}")
        return
    raise RuntimeError(msg)


def load_market(
    start_ms: int,
    end_ms: int,
    quiet: bool = False,
    *,
    rank_cache: dict[int, list[RankingCandidate]] | None = None,
    rank_source: str = "rebuilt",
) -> MarketCache:
    def log(msg: str) -> None:
        if not quiet:
            print(msg, flush=True)

    warmup_ms = start_ms - 24 * 60 * 60 * 1000
    instruments = load_instruments()
    bars_15: dict[str, Bars] = {}
    inst_ids = list(instruments)
    log(f"拉取 15m：{len(inst_ids)} 个 USDT 永续，{iso(warmup_ms)} → {iso(end_ms)}")
    done = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {
            pool.submit(fetch_history, inst_id, "15m", warmup_ms, end_ms): inst_id
            for inst_id in inst_ids
        }
        for fut in as_completed(futures):
            inst_id = futures[fut]
            rows = fut.result()
            if rows:
                bars_15[inst_id] = to_bars(rows)
            done += 1
            if done % 40 == 0 or done == len(inst_ids):
                log(f"  15m {done}/{len(inst_ids)}")

    if rank_cache is None:
        ref = bars_15.get("BTC-USDT-SWAP") or next(iter(bars_15.values()))
        stamps = [ts for ts in ref.ts if start_ms <= ts <= end_ms - BAR_15]
        log(f"重建涨幅榜 {len(stamps)} 根 15m ...")
        rank_cache = {}
        needed: set[str] = set()
        for n, ts_open in enumerate(stamps, start=1):
            ranked = ranking_at(ts_open, bars_15, instruments)
            rank_cache[ts_open] = ranked
            liquid = [item for item in ranked if _entry_ok(item)]
            for item in liquid[:10]:
                needed.add(item.inst_id)
            if n % 50 == 0:
                log(f"  榜 {n}/{len(stamps)} 观察池 {len(needed)}")
    else:
        stamps = [ts for ts in sorted(rank_cache) if start_ms <= ts <= end_ms - BAR_15]
        needed = set()
        log(f"使用{rank_source}涨幅榜 {len(stamps)} 根 15m ...")
        for ts_open in stamps:
            ranked = rank_cache[ts_open]
            liquid = [item for item in ranked if _entry_ok(item)]
            for item in liquid[:10]:
                needed.add(item.inst_id)

    bars_1: dict[str, Bars] = {}
    names = sorted(needed)
    log(f"拉取 1m：{len(names)} 个曾进前十的币")
    done = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {
            pool.submit(fetch_history, inst_id, "1m", start_ms - BAR_15, end_ms): inst_id
            for inst_id in names
        }
        for fut in as_completed(futures):
            inst_id = futures[fut]
            rows = fut.result()
            if rows:
                bars_1[inst_id] = to_bars(rows)
            done += 1
            if done % 25 == 0 or done == len(names):
                log(f"  1m {done}/{len(names)}")

    _assert_no_gaps(bars_15, bars_1, names, warmup_ms, start_ms, end_ms, log)

    return MarketCache(
        start_ms=start_ms,
        end_ms=end_ms,
        instruments=instruments,
        bars_15=bars_15,
        bars_1=bars_1,
        stamps=stamps,
        rank_cache=rank_cache,
        rank_source=rank_source,
    )


def export_cycle_rows(ledger: LedgerSim) -> list[dict]:
    rows: list[dict] = []
    for cycle in ledger.cycles:
        opened = int(cycle.opened_at.timestamp() * 1000) if cycle.opened_at else None
        watch_ms = int(cycle.watch_started_at.timestamp() * 1000) if cycle.watch_started_at else None
        filled = bool(cycle.filled_levels)
        rows.append(
            {
                "profile": ledger.profile,
                "inst_id": cycle.inst_id,
                "cycle_id": cycle.cycle_id,
                "watch_ms": watch_ms,
                "candle_ms": align_15m(watch_ms) if watch_ms is not None else None,
                "opened_ms": opened,
                "anchor_price": str(cycle.anchor_price),
                "entry_rank": cycle.entry_rank,
                "filled": filled,
                "close_reason": ledger.cycle_outcomes.get(cycle.cycle_id),
                "status": cycle.status.value if hasattr(cycle.status, "value") else str(cycle.status),
                "levels": len(cycle.filled_levels),
            }
        )
    return rows


class WeekBacktest:
    def __init__(
        self,
        market: MarketCache,
        configs: dict[str, object] | None = None,
        quiet: bool = False,
        invert_profiles: set[str] | None = None,
    ) -> None:
        self.market = market
        self.quiet = quiet
        self.invert_profiles = set(invert_profiles or ())
        self.scan_ms = market.start_ms
        self.start_ms = market.start_ms
        self.end_ms = market.end_ms
        self.instruments = market.instruments
        self.bars_15 = market.bars_15
        self.bars_1 = market.bars_1
        self.rank_source = market.rank_source
        self.ledgers: dict[str, LedgerSim] = {}
        if configs is None:
            configs = {}
            for profile in STRATEGY_PROFILES:
                configs[profile] = load_strategy_config(CONFIG, profile)
        for profile, config in configs.items():
            config.execution_phase = "signal_only"
            # 回测用价格镜像做空：引擎仍跑多头逻辑，真实上涨翻成引擎看到的下跌。
            if is_short(config.direction):
                self.invert_profiles.add(profile)
                config = config.model_copy(update={"direction": "long_only"})
            self.ledgers[profile] = LedgerSim(
                profile=profile,
                config=config,
                engine=StrategyEngine(config),
                equity0=D(config.ledger_initial_equity_usdt),
            )

    def _active_cycle(self, ledger: LedgerSim, inst_id: str) -> CycleState | None:
        return next(
            (
                row
                for row in ledger.cycles
                if row.inst_id == inst_id and row.status != CycleStatus.CLOSED
            ),
            None,
        )

    def _mirror_px(self, anchor: Decimal, px: Decimal) -> Decimal | None:
        inv = anchor + anchor - px
        return inv if inv > ZERO else None

    def _mirror_ohlc(
        self,
        ledger: LedgerSim,
        inst_id: str,
        o: Decimal,
        h: Decimal,
        l: Decimal,
        c: Decimal,
    ) -> tuple[Decimal, Decimal, Decimal, Decimal] | None:
        """绕入榜价翻转 1m 路径：真实上涨变成引擎看到的下跌，做多逻辑即做空镜像。"""
        if ledger.profile not in self.invert_profiles:
            return o, h, l, c
        cycle = self._active_cycle(ledger, inst_id)
        if cycle is None or cycle.anchor_price <= ZERO:
            return o, h, l, c
        a = cycle.anchor_price
        io, ic = self._mirror_px(a, o), self._mirror_px(a, c)
        # 真实低点对应翻转后的高点
        ih, il = self._mirror_px(a, l), self._mirror_px(a, h)
        if io is None or ic is None or ih is None or il is None:
            return None
        return io, ih, il, ic

    def _ledger_last_px(self, ledger: LedgerSim, last_px: dict[str, Decimal]) -> dict[str, Decimal]:
        if ledger.profile not in self.invert_profiles:
            return last_px
        out = dict(last_px)
        for cycle in ledger.cycles:
            if cycle.status == CycleStatus.CLOSED or cycle.anchor_price <= ZERO:
                continue
            px = out.get(cycle.inst_id)
            if px is None:
                continue
            inv = self._mirror_px(cycle.anchor_price, px)
            if inv is not None:
                out[cycle.inst_id] = inv
        return out

    def log(self, msg: str) -> None:
        if not self.quiet:
            print(msg, flush=True)

    def equity(self, ledger: LedgerSim, last_px: dict[str, Decimal]) -> Decimal:
        eq = ledger.equity0 + ledger.realized
        for cycle in ledger.cycles:
            if cycle.status == CycleStatus.CLOSED or not cycle.lots:
                continue
            inst = self.instruments.get(cycle.inst_id)
            px = last_px.get(cycle.inst_id)
            if inst is None or px is None:
                continue
            eq += mtm_pnl(cycle, px, inst)
        return eq

    def apply_ranking(self, ledger: LedgerSim, entry: list, hold: list, all_ranked: list, last_px: dict[str, Decimal]) -> None:
        cooldown_ms = max(0, int(ledger.config.reentry_cooldown_minutes or 0)) * 60 * 1000
        if cooldown_ms:
            entry = [
                item
                for item in entry
                if self.scan_ms - ledger.last_cycle_closed_ms.get(item.inst_id, -cooldown_ms)
                >= cooldown_ms
            ]
        active = [c for c in ledger.cycles if c.status != CycleStatus.CLOSED]
        raw_hold_ids = {item.inst_id for item in all_ranked[: max(ledger.config.ranking_hold_limit, ledger.config.ranking_limit)]}
        intents = ledger.engine.on_ranking(
            entry,
            active,
            self.instruments,
            self.equity(ledger, last_px),
            stop_new_entries=False,
            ws_ok=True,
            hold_ranked=hold,
            last_by_inst=last_px,
            protect_hold_ids=raw_hold_ids,
            banned_inst_ids=ledger.banned,
        )
        for intent in intents:
            self._queue_or_apply(ledger, intent)

    def _queue_or_apply(self, ledger: LedgerSim, intent: Intent) -> None:
        if intent.kind == IntentKind.CREATE_CYCLE:
            if intent.payload.get("rejected"):
                return
            payload = intent.payload
            status = CycleStatus.WATCHING if payload.get("defer_entry") else CycleStatus.ENTRY_PENDING
            cycle = CycleState(
                cycle_id=payload["cycle_id"],
                short_id=payload["short_id"],
                inst_id=intent.inst_id,
                status=status,
                anchor_price=D(payload["anchor_price"]),
                levels=[
                    WaveLevelQuote(level_number=int(lv["level"]), target_price=D(lv["target_price"]))
                    for lv in payload["levels"]
                ],
                filled_levels=set(),
                lots=[],
                take_profit_price=None,
                entry_rank=int(payload["entry_rank"]),
                entry_change_24h=D(payload["entry_change_24h"]),
                in_ranking=True,
                opened_at=None,
                watch_started_at=datetime.fromtimestamp(self.scan_ms / 1000, tz=timezone.utc),
            )
            ledger.cycles.append(cycle)
            if not payload.get("defer_entry"):
                ledger.pending_entry[cycle.cycle_id] = intent
            return
        if intent.kind == IntentKind.DROP_WATCH:
            cycle = self._cycle(ledger, intent.payload.get("cycle_id"))
            if cycle is not None and not cycle.lots:
                reason = str(intent.payload.get("reason_code") or "pullback_timeout")
                ledger.cycle_outcomes[cycle.cycle_id] = reason
                cycle.status = CycleStatus.CLOSED
                ledger.last_cycle_closed_ms[cycle.inst_id] = self.scan_ms
            return
        if intent.kind == IntentKind.CLOSE_CYCLE:
            ledger.pending_close[intent.payload["cycle_id"]] = intent
            return
        if intent.kind == IntentKind.UPDATE_TRAIL:
            cycle = self._cycle(ledger, intent.payload.get("cycle_id"))
            if cycle is None:
                return
            cycle.trail_armed = True
            cycle.trail_high = D(intent.payload["trail_high"])
            cycle.trail_stop_price = D(intent.payload["trail_stop_price"])
            return
        if intent.kind == IntentKind.UPDATE_TAKE_PROFIT:
            cycle = self._cycle(ledger, intent.payload.get("cycle_id"))
            if cycle is None:
                return
            cycle.take_profit_price = D(intent.payload["take_profit_price"])
            return
        if intent.kind == IntentKind.FILL_LEVEL:
            ledger.pending_entry[intent.payload["cycle_id"]] = intent

    def _cycle(self, ledger: LedgerSim, cycle_id: str | None) -> CycleState | None:
        if not cycle_id:
            return None
        for cycle in ledger.cycles:
            if cycle.cycle_id == cycle_id:
                return cycle
        return None

    def execute_pending(
        self,
        ledger: LedgerSim,
        inst_id: str,
        opened: Decimal,
        low: Decimal,
        ts: int,
    ) -> None:
        """上一根确认的信号，在本根才尝试成交（更接近实盘）。"""
        for cycle_id, intent in list(ledger.pending_close.items()):
            cycle = self._cycle(ledger, cycle_id)
            if cycle is None or cycle.inst_id != inst_id:
                continue
            if cycle.status == CycleStatus.CLOSED:
                ledger.pending_close.pop(cycle_id, None)
                continue
            # 市价止损/到期：下一根开盘成交；若开盘已跳空穿过止损价，按更差的开盘价出。
            stop = D(
                intent.payload.get("stop_loss_price")
                or intent.payload.get("trail_stop_price")
                or intent.payload.get("market_price")
                or str(opened)
            )
            fill = fill_px_for_sell(opened, low, stop)
            self._close(
                ledger,
                cycle,
                fill if fill is not None else opened,
                ts,
                str(intent.payload.get("close_reason") or "dropped_from_ranking"),
            )
            ledger.pending_close.pop(cycle_id, None)
        for cycle_id, intent in list(ledger.pending_entry.items()):
            cycle = self._cycle(ledger, cycle_id)
            if cycle is None or cycle.inst_id != inst_id:
                continue
            if cycle.status == CycleStatus.CLOSED:
                ledger.pending_entry.pop(cycle_id, None)
                continue
            level = int(intent.payload.get("level") or 1)
            contracts = D(intent.payload.get("contracts") or "0")
            if contracts <= ZERO or intent.payload.get("rejected"):
                ledger.pending_entry.pop(cycle_id, None)
                continue
            target = D(
                intent.payload.get("target_price")
                or intent.payload.get("anchor_price")
                or str(opened)
            )
            # 回踩触价后的市价单：下一根开盘直接成交（不必再触价）。
            # 限价单：本根仍需开盘/低点满足挂单价。
            if ledger.config.entry_order_type == "limit":
                hit = self._entry_fill(
                    ledger, opened, low, target, inst_id=inst_id, ts=ts
                )
                if hit is None:
                    continue
                fill_px, maker = hit
                self._fill(ledger, cycle, level, contracts, fill_px, ts, maker)
            else:
                if not within_entry_gate(
                    opened, target, D(ledger.config.max_slippage_pct)
                ):
                    continue
                self._fill(ledger, cycle, level, contracts, adverse_buy(opened), ts)
            ledger.pending_entry.pop(cycle_id, None)

    def _defer_close(self, ledger: LedgerSim, intent: Intent) -> None:
        cycle_id = str(intent.payload.get("cycle_id") or "")
        if cycle_id:
            ledger.pending_close[cycle_id] = intent

    def _defer_entry(self, ledger: LedgerSim, intent: Intent) -> None:
        """本根只确认信号，下一根再成交。"""
        payload = dict(intent.payload)
        payload["touch_required"] = True
        cycle_id = str(payload.get("cycle_id") or "")
        if not cycle_id:
            return
        ledger.pending_entry[cycle_id] = Intent(
            intent.kind,
            intent.inst_id,
            intent.reason,
            payload,
        )

    def _entry_fill(
        self,
        ledger: LedgerSim,
        opened: Decimal,
        low: Decimal,
        target: Decimal,
        inst_id: str = "",
        ts: int = 0,
    ) -> tuple[Decimal, bool] | None:
        """按配置的入场订单类型判定成交价与费率档。"""
        if ledger.config.entry_order_type == "limit":
            return limit_buy_fill(
                opened,
                low,
                target,
                inst_id=inst_id,
                ts=ts,
                fill_prob=LIMIT_FILL_PROB,
            )
        px = fill_px_for_buy(opened, low, target)
        if px is None:
            return None
        if inst_id and not _fill_roll(inst_id, ts, target, TOUCH_FILL_PROB):
            return None
        # 闸门看「当时市价相对触发价」：跳空用开盘价，触价用成交候选价。
        ref = opened if opened <= target else px
        if not within_entry_gate(ref, target, D(ledger.config.max_slippage_pct)):
            return None
        return adverse_buy(px), False

    def _fill(
        self,
        ledger: LedgerSim,
        cycle: CycleState,
        level: int,
        contracts: Decimal,
        px: Decimal,
        ts: int,
        maker: bool = False,
    ) -> None:
        inst = self.instruments[cycle.inst_id]
        notional = notional_of(contracts, px, _spec(inst))
        rate = ledger.config.maker_fee_pct if maker else ledger.config.taker_fee_pct
        fee_ratio = D(rate) / D("100")
        fee = notional * fee_ratio
        apply_fill_to_cycle(cycle, level, px, contracts, fee, notional)
        if cycle.opened_at is None:
            cycle.opened_at = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
        ledger.fees += fee
        tp = ledger.engine.after_fill(cycle, inst)
        if tp is not None:
            cycle.take_profit_price = D(tp.payload["take_profit_price"])

    def _close(self, ledger: LedgerSim, cycle: CycleState, px: Decimal, ts: int, reason: str) -> None:
        if cycle.status == CycleStatus.CLOSED:
            return
        px = adverse_sell(px)
        inst = self.instruments.get(cycle.inst_id)
        pnl = ZERO
        fee = ZERO
        if cycle.lots and inst is not None:
            qty = cycle_qty(cycle)
            avg = weighted_average_price(cycle.lots)
            close_n = qty * spec_unit(inst) * px
            open_n = qty * spec_unit(inst) * avg
            fee_ratio = D(ledger.config.taker_fee_pct) / D("100")
            fee = close_n * fee_ratio
            pnl = (close_n - open_n) - fee - total_open_fee(cycle.lots)
        ledger.realized += pnl
        ledger.fees += fee
        opened = int(cycle.opened_at.timestamp() * 1000) if cycle.opened_at else ts
        ledger.trades.append(
            Trade(
                profile=ledger.profile,
                inst_id=cycle.inst_id,
                reason=reason,
                opened_at=opened,
                closed_at=ts,
                entry_rank=cycle.entry_rank,
                levels=len(cycle.filled_levels),
                pnl=pnl,
                fee=fee + (total_open_fee(cycle.lots) if cycle.lots else ZERO),
            )
        )
        cycle.status = CycleStatus.CLOSED
        cycle.lots = []
        ledger.cycle_outcomes[cycle.cycle_id] = reason
        ledger.last_cycle_closed_ms[cycle.inst_id] = ts
        if reason == "exchange_forced_close":
            ledger.banned.add(cycle.inst_id)
        ledger.pending_entry.pop(cycle.cycle_id, None)
        ledger.pending_close.pop(cycle.cycle_id, None)

    def on_minute(self, ledger: LedgerSim, inst_id: str, o: Decimal, h: Decimal, l: Decimal, c: Decimal, ts: int) -> None:
        inst = self.instruments.get(inst_id)
        if inst is None:
            return
        mirrored = self._mirror_ohlc(ledger, inst_id, o, h, l, c)
        if mirrored is None:
            cycle = self._active_cycle(ledger, inst_id)
            if cycle is not None and cycle.lots:
                crush = cycle.anchor_price * D("0.01")
                self._close(ledger, cycle, crush, ts, "exchange_forced_close")
            return
        o, h, l, c = mirrored
        self.execute_pending(ledger, inst_id, o, l, ts)
        cycle = self._active_cycle(ledger, inst_id)
        if cycle is None:
            return
        now = datetime.fromtimestamp((ts + BAR_1) / 1000, tz=timezone.utc)
        if cycle.lots:
            avg = weighted_average_price(cycle.lots)
            liq = avg * (ONE - LIQ_PCT / D("100"))
            if o <= liq:
                self._close(ledger, cycle, o, ts, "exchange_forced_close")
                return
        for px in (o, l):
            if cycle.status == CycleStatus.CLOSED:
                return
            if cycle.lots:
                avg = weighted_average_price(cycle.lots)
                liq = avg * (ONE - LIQ_PCT / D("100"))
                hit = fill_px_for_sell(o, px, liq)
                if hit is not None and px == l and hit <= liq and o > liq:
                    self._close(ledger, cycle, hit, ts, "exchange_forced_close")
                    return
            equity = ledger.equity0 + ledger.realized
            intents = ledger.engine.on_price(cycle, px, px, inst, equity, now=now)
            closed = False
            for intent in intents:
                if intent.kind == IntentKind.CLOSE_CYCLE:
                    # 强平仍当根处理；策略止损/止盈本根只挂起，下根成交。
                    if intent.payload.get("close_reason") == "exchange_forced_close":
                        stop = D(
                            intent.payload.get("stop_loss_price")
                            or intent.payload.get("trail_stop_price")
                            or intent.payload.get("market_price")
                            or str(px)
                        )
                        fill = fill_px_for_sell(o, l, stop) if cycle.lots else px
                        self._close(
                            ledger,
                            cycle,
                            fill if fill is not None else px,
                            ts,
                            "exchange_forced_close",
                        )
                    else:
                        self._defer_close(ledger, intent)
                    closed = True
                    break
                if intent.kind == IntentKind.DROP_WATCH:
                    self._queue_or_apply(ledger, intent)
                    closed = True
                    break
                if intent.kind == IntentKind.UPDATE_TRAIL:
                    self._queue_or_apply(ledger, intent)
                if intent.kind == IntentKind.FILL_LEVEL:
                    self._defer_entry(ledger, intent)
            if closed:
                return
        if cycle.status == CycleStatus.CLOSED or not cycle.lots:
            if cycle.status == CycleStatus.WATCHING:
                equity = ledger.equity0 + ledger.realized
                intents = ledger.engine.on_price(cycle, l, l, inst, equity, now=now)
                for intent in intents:
                    if intent.kind == IntentKind.DROP_WATCH:
                        self._queue_or_apply(ledger, intent)
                        return
                    if intent.kind == IntentKind.FILL_LEVEL:
                        self._defer_entry(ledger, intent)
            return
        equity = ledger.equity0 + ledger.realized
        trail_intents = ledger.engine.on_price(cycle, h, h, inst, equity, now=now)
        for intent in trail_intents:
            if intent.kind == IntentKind.UPDATE_TRAIL:
                self._queue_or_apply(ledger, intent)
            if intent.kind == IntentKind.CLOSE_CYCLE:
                self._defer_close(ledger, intent)
                return
        if cycle.status != CycleStatus.CLOSED:
            timed = ledger.engine.on_price(cycle, c, c, inst, equity, now=now)
            for intent in timed:
                if intent.kind == IntentKind.CLOSE_CYCLE:
                    self._defer_close(ledger, intent)
                    return
                if intent.kind == IntentKind.UPDATE_TRAIL:
                    self._queue_or_apply(ledger, intent)

    def run(self, write_out: bool = True) -> dict:
        stamps = self.market.stamps
        rank_cache = self.market.rank_cache
        last_px: dict[str, Decimal] = {}
        for n, ts_open in enumerate(stamps, start=1):
            ranked = rank_cache[ts_open]
            liquid = [item for item in ranked if _entry_ok(item)]
            for item in ranked:
                last_px[item.inst_id] = item.last
            scan_ms = ts_open + BAR_15
            self.scan_ms = scan_ms
            for ledger in self.ledgers.values():
                entry = take_entry_slots(
                    liquid,
                    ledger.config.ranking_limit,
                    ledger.config.ranking_skip,
                    ledger.banned,
                )
                hold = take_open_slots(
                    liquid,
                    max(ledger.config.ranking_hold_limit, ledger.config.ranking_limit),
                    ledger.banned,
                )
                self.apply_ranking(ledger, entry, hold, ranked, self._ledger_last_px(ledger, last_px))
            window_start = scan_ms
            window_end = scan_ms + BAR_15
            active_insts = {
                cycle.inst_id
                for ledger in self.ledgers.values()
                for cycle in ledger.cycles
                if cycle.status != CycleStatus.CLOSED
            }
            active_insts |= {intent.inst_id for ledger in self.ledgers.values() for intent in ledger.pending_entry.values()}
            active_insts |= {
                self._cycle(ledger, cid).inst_id
                for ledger in self.ledgers.values()
                for cid in ledger.pending_close
                if self._cycle(ledger, cid) is not None
            }
            t = window_start
            while t < window_end:
                for inst_id in list(active_insts):
                    bars = self.bars_1.get(inst_id)
                    if bars is None:
                        continue
                    i = bars.at(t)
                    if i is None:
                        continue
                    for ledger in self.ledgers.values():
                        self.on_minute(ledger, inst_id, bars.open[i], bars.high[i], bars.low[i], bars.close[i], t)
                    last_px[inst_id] = bars.close[i]
                t += BAR_1
            for ledger in self.ledgers.values():
                eq = self.equity(ledger, self._ledger_last_px(ledger, last_px))
                ledger.curve.append({"t": iso(scan_ms), "equity": float(eq), "pct": float((eq / ledger.equity0 - 1) * 100)})
            if n % 100 == 0:
                self.log(f"  回放 {n}/{len(stamps)} {iso(scan_ms)}")

        for ledger in self.ledgers.values():
            for cycle in list(ledger.cycles):
                if cycle.status == CycleStatus.CLOSED or not cycle.lots:
                    if cycle.status != CycleStatus.CLOSED and not cycle.lots:
                        cycle.status = CycleStatus.CLOSED
                    continue
                px = last_px.get(cycle.inst_id)
                if px is None:
                    continue
                if ledger.profile in self.invert_profiles and cycle.anchor_price > ZERO:
                    inv = self._mirror_px(cycle.anchor_price, px)
                    px = inv if inv is not None else cycle.anchor_price * D("0.01")
                self._close(ledger, cycle, px, self.end_ms, "backtest_end")
        return self.report(stamps, last_px, write_out=write_out)

    def report(self, stamps: list[int], last_px: dict[str, Decimal], write_out: bool = True) -> dict:
        profiles = []
        for profile, ledger in self.ledgers.items():
            wins = [t for t in ledger.trades if t.pnl > 0]
            losses = [t for t in ledger.trades if t.pnl <= 0]
            closed = [t for t in ledger.trades if t.reason != "backtest_end"]
            reasons: dict[str, int] = {}
            for trade in ledger.trades:
                reasons[trade.reason] = reasons.get(trade.reason, 0) + 1
            eq = ledger.equity0 + ledger.realized
            peak = ledger.equity0
            max_dd = ZERO
            for point in ledger.curve:
                value = D(str(point["equity"]))
                peak = max(peak, value)
                if peak > ZERO:
                    max_dd = max(max_dd, (peak - value) / peak * D("100"))
            gross_win = sum((t.pnl for t in wins), ZERO)
            gross_loss = sum((-t.pnl for t in losses), ZERO)
            profiles.append(
                {
                    "id": profile,
                    "label": ledger.config.profile_label,
                    "equity": str(eq),
                    "pnl": str(ledger.realized),
                    "pnlPct": str((ledger.realized / ledger.equity0) * 100 if ledger.equity0 else ZERO),
                    "fees": str(ledger.fees),
                    "trades": len(ledger.trades),
                    "closed": len(closed),
                    "wins": len(wins),
                    "winRate": str((D(len(wins)) / D(len(ledger.trades)) * 100) if ledger.trades else ZERO),
                    "maxDrawdownPct": str(max_dd),
                    "profitFactor": str(gross_win / gross_loss) if gross_loss > ZERO else "inf",
                    "avgPnl": str(ledger.realized / D(len(ledger.trades))) if ledger.trades else "0",
                    "banned": sorted(ledger.banned),
                    "reasons": reasons,
                    "curve": ledger.curve[:: max(1, len(ledger.curve) // 80)] if ledger.curve else [],
                    "topTrades": [
                        {
                            "inst": t.inst_id.replace("-USDT-SWAP", ""),
                            "reason": t.reason,
                            "pnl": str(t.pnl),
                            "levels": t.levels,
                            "rank": t.entry_rank,
                            "open": iso(t.opened_at),
                            "close": iso(t.closed_at),
                        }
                        for t in sorted(ledger.trades, key=lambda x: x.pnl)[:8]
                    ]
                    + [
                        {
                            "inst": t.inst_id.replace("-USDT-SWAP", ""),
                            "reason": t.reason,
                            "pnl": str(t.pnl),
                            "levels": t.levels,
                            "rank": t.entry_rank,
                            "open": iso(t.opened_at),
                            "close": iso(t.closed_at),
                        }
                        for t in sorted(ledger.trades, key=lambda x: x.pnl, reverse=True)[:5]
                    ],
                }
            )
        cycle_rows = [
            row for ledger in self.ledgers.values() for row in export_cycle_rows(ledger)
        ]
        payload = {
            "start": iso(self.start_ms),
            "end": iso(self.end_ms),
            "bars15": len(stamps),
            "universe": len(self.bars_15),
            "oneMinuteNames": len(self.bars_1),
            "rankSource": getattr(self, "rank_source", "rebuilt"),
            "limitFillProb": str(LIMIT_FILL_PROB),
            "touchFillProb": str(TOUCH_FILL_PROB),
            "slippagePct": str(SLIPPAGE_PCT),
            "cycleRows": cycle_rows,
            "notes": [
                "涨幅榜用已收盘 15m 的 close / 24h 前 close，成交额用过去 96 根 volCcy×最新价。",
                "15m 收盘后才开仓，成交价用随后 1m 开盘或触及价，不用当根未收盘数据。",
                "回踩触价、止损、移动止损、到期：本根只确认信号，下一根 1m 才成交。",
                "K 线内做多先看低点再看高点。",
                "开平仓按配置扣 taker/maker 手续费；不含资金费（funding）。",
                "可配置 24h 涨幅入场区间与同币再入场冷却；只影响新周期，不影响持仓退出。",
                f"入场过滤：估算成交额≥{MIN_QUOTE} USDT，且 |24h涨跌幅|≤{MAX_ABS_CHG}%。",
                f"市价开平仓另加固定不利滑点 {SLIPPAGE_PCT}%；"
                "相对触发价偏离超过策略 max_slippage_pct 则本根不成交（对齐线上闸门）。",
            ],
            "profiles": profiles,
        }
        if write_out:
            OUT.parent.mkdir(parents=True, exist_ok=True)
            OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return payload


def _spec(inst: dict) -> InstrumentSpec:
    max_mkt = inst.get("maxMktSz") or None
    return InstrumentSpec(
        inst_id=inst["instId"],
        ct_val=D(inst.get("ctVal") or "0"),
        ct_mult=D(inst.get("ctMult") or "1"),
        ct_type=inst.get("ctType") or "linear",
        lot_sz=D(inst.get("lotSz") or "1"),
        min_sz=D(inst.get("minSz") or "1"),
        tick_sz=D(inst.get("tickSz") or "0.0001"),
        max_mkt_sz=D(max_mkt) if max_mkt else None,
    )


def align_15m(ms: int) -> int:
    return ms - (ms % BAR_15)


def parse_ts(text: str) -> int:
    dt = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    return align_15m(int(dt.timestamp() * 1000))


def resolve_window(end_text: str | None, days: float) -> tuple[int, int]:
    if end_text:
        end = parse_ts(end_text)
    else:
        end = align_15m(int(now_utc().timestamp() * 1000) - BAR_15)
    return end - int(days * 24 * 60 * 60 * 1000), end


def main() -> None:
    parser = argparse.ArgumentParser(description="涨幅榜策略回测")
    parser.add_argument("--end", help="窗口结束时间 UTC，格式 '2026-08-21 18:15'")
    parser.add_argument("--days", type=float, default=7.0)
    parser.add_argument(
        "--profiles",
        default="ranking",
        help="ranking=涨幅榜九套；all=全部；或逗号分隔 profile 名",
    )
    args = parser.parse_args()
    start, end = resolve_window(args.end, args.days)
    market = load_market(start, end)
    if args.profiles.strip() == "ranking":
        names = RANKING_PROFILES
    elif args.profiles.strip() == "all":
        names = STRATEGY_PROFILES
    else:
        names = tuple(p.strip() for p in args.profiles.split(",") if p.strip())
    configs = {name: load_strategy_config(CONFIG, name) for name in names}
    bt = WeekBacktest(market, configs=configs)
    result = bt.run()
    print("\n=== 一周回测 ===", flush=True)
    print(f"{result['start']} → {result['end']}  UTC  15m根数={result['bars15']}", flush=True)
    print("成交规则: 信号本根确认，下一根 1m 成交", flush=True)
    for row in result["profiles"]:
        print(
            f"{row['label']}: 权益 {row['equity']}  盈亏 {row['pnl']} ({row['pnlPct']}%)  "
            f"交易 {row['trades']}  胜率 {row['winRate']}%  退出 {row.get('reasons')}",
            flush=True,
        )
    print(f"结果写入 {OUT}", flush=True)


if __name__ == "__main__":
    main()
