"""过去一周、无未来函数的三策略回测。

涨幅榜只用已收盘的 15m K 线重建 24h 涨幅和成交额。
扫描发生在 15m 收盘后；开平仓成交价用随后 1m 的开盘/触及价，不用当根未走完的数据。
K 线内部做多路径：先低后高，避免同一根里先用到未来的高点再决定止损。
"""
from __future__ import annotations

import json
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
from app.core.decimal_utils import D, ONE, ZERO
from app.ranking.engine import (
    RankingCandidate,
    change_24h_pct,
    estimate_quote_volume,
    is_excluded_inst,
    is_liquid_enough,
    take_open_slots,
)
from app.strategy.contract_size import InstrumentSpec, notional_of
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
MIN_QUOTE = D("1000000")
BAR_15 = 15 * 60 * 1000
BAR_1 = 60 * 1000
LIQ_PCT = D("10")  # 10x 逐仓大约 10% 穿仓
HOLD_RANK_N = 50
_RATE = threading.Lock()
_LAST_REQ = 0.0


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
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last = exc
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"fetch failed {url}: {last}")


def load_instruments() -> dict[str, dict]:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / "instruments.json"
    if path.exists() and now_utc().timestamp() - path.stat().st_mtime < 6 * 3600:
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


def fetch_history(inst_id: str, bar: str, start_ms: int, end_ms: int) -> list[list[str]]:
    path = candle_path(bar, inst_id)
    if path.exists():
        cached = json.loads(path.read_text(encoding="utf-8"))
        if cached:
            first, last = int(cached[0][0]), int(cached[-1][0])
            if first <= start_ms + BAR_15 and last >= end_ms - BAR_15:
                return [row for row in cached if start_ms <= int(row[0]) <= end_ms]
    out: list[list[str]] = []
    after = str(end_ms + 1)
    guard = 0
    bar_ms = BAR_1 if bar == "1m" else BAR_15
    max_pages = 120 if bar == "1m" else 20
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
    # merge with any previous cache
    if path.exists():
        prev = {int(r[0]): r for r in json.loads(path.read_text(encoding="utf-8"))}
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


def fill_px_for_sell(opened: Decimal, low: Decimal, stop: Decimal) -> Decimal | None:
    if opened <= stop:
        return opened
    if low <= stop:
        return stop
    return None


class WeekBacktest:
    def __init__(self, start_ms: int, end_ms: int) -> None:
        self.start_ms = start_ms
        self.end_ms = end_ms
        self.warmup_ms = start_ms - 24 * 60 * 60 * 1000
        self.instruments = load_instruments()
        self.bars_15: dict[str, Bars] = {}
        self.bars_1: dict[str, Bars] = {}
        self.ledgers: dict[str, LedgerSim] = {}
        for profile in STRATEGY_PROFILES:
            config = load_strategy_config(CONFIG, profile)
            config.execution_phase = "signal_only"
            self.ledgers[profile] = LedgerSim(
                profile=profile,
                config=config,
                engine=StrategyEngine(config),
                equity0=D(config.ledger_initial_equity_usdt),
            )

    def download_15m(self) -> None:
        inst_ids = list(self.instruments)
        print(f"拉取 15m：{len(inst_ids)} 个 USDT 永续，{iso(self.warmup_ms)} → {iso(self.end_ms)}", flush=True)
        done = 0

        def one(inst_id: str) -> tuple[str, list]:
            return inst_id, fetch_history(inst_id, "15m", self.warmup_ms, self.end_ms)

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(one, inst_id) for inst_id in inst_ids]
            for fut in as_completed(futures):
                inst_id, rows = fut.result()
                if rows:
                    self.bars_15[inst_id] = to_bars(rows)
                done += 1
                if done % 40 == 0 or done == len(inst_ids):
                    print(f"  15m {done}/{len(inst_ids)}", flush=True)

    def download_1m(self, inst_ids: set[str]) -> None:
        names = sorted(inst_ids)
        print(f"拉取 1m：{len(names)} 个曾进前十的币", flush=True)
        done = 0

        def one(inst_id: str) -> tuple[str, list]:
            return inst_id, fetch_history(inst_id, "1m", self.start_ms - BAR_15, self.end_ms)

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(one, inst_id) for inst_id in names]
            for fut in as_completed(futures):
                inst_id, rows = fut.result()
                if rows:
                    self.bars_1[inst_id] = to_bars(rows)
                done += 1
                if done % 5 == 0 or done == len(names):
                    print(f"  1m {done}/{len(names)} {inst_id}", flush=True)

    def universe_ts(self) -> list[int]:
        ref = self.bars_15.get("BTC-USDT-SWAP") or next(iter(self.bars_15.values()))
        return [ts for ts in ref.ts if self.start_ms <= ts <= self.end_ms - BAR_15]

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
            )
            ledger.cycles.append(cycle)
            if not payload.get("defer_entry"):
                ledger.pending_entry[cycle.cycle_id] = intent
            return
        if intent.kind == IntentKind.DROP_WATCH:
            cycle = self._cycle(ledger, intent.payload.get("cycle_id"))
            if cycle is not None and not cycle.lots:
                cycle.status = CycleStatus.CLOSED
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

    def execute_pending(self, ledger: LedgerSim, inst_id: str, px: Decimal, ts: int) -> None:
        for cycle_id, intent in list(ledger.pending_close.items()):
            cycle = self._cycle(ledger, cycle_id)
            if cycle is None or cycle.inst_id != inst_id:
                continue
            if cycle.status == CycleStatus.CLOSED:
                ledger.pending_close.pop(cycle_id, None)
                continue
            self._close(ledger, cycle, px, ts, str(intent.payload.get("close_reason") or "dropped_from_ranking"))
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
            self._fill(ledger, cycle, level, contracts, px, ts)
            ledger.pending_entry.pop(cycle_id, None)

    def _fill(self, ledger: LedgerSim, cycle: CycleState, level: int, contracts: Decimal, px: Decimal, ts: int) -> None:
        inst = self.instruments[cycle.inst_id]
        notional = notional_of(contracts, px, _spec(inst))
        fee_ratio = D(ledger.config.taker_fee_pct) / D("100")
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
        if reason == "exchange_forced_close":
            ledger.banned.add(cycle.inst_id)
        ledger.pending_entry.pop(cycle.cycle_id, None)
        ledger.pending_close.pop(cycle.cycle_id, None)

    def on_minute(self, ledger: LedgerSim, inst_id: str, o: Decimal, h: Decimal, l: Decimal, c: Decimal, ts: int) -> None:
        inst = self.instruments.get(inst_id)
        if inst is None:
            return
        self.execute_pending(ledger, inst_id, o, ts)
        cycle = next(
            (
                row
                for row in ledger.cycles
                if row.inst_id == inst_id and row.status != CycleStatus.CLOSED
            ),
            None,
        )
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
                        str(intent.payload.get("close_reason") or "stop_loss"),
                    )
                    closed = True
                    break
                if intent.kind == IntentKind.UPDATE_TRAIL:
                    self._queue_or_apply(ledger, intent)
                if intent.kind == IntentKind.FILL_LEVEL:
                    target = D(intent.payload.get("target_price") or str(px))
                    buy = fill_px_for_buy(o, l, target)
                    if buy is None:
                        continue
                    contracts = D(intent.payload.get("contracts") or "0")
                    if contracts > ZERO and not intent.payload.get("rejected"):
                        self._fill(ledger, cycle, int(intent.payload["level"]), contracts, buy, ts)
            if closed:
                return
        if cycle.status == CycleStatus.CLOSED or not cycle.lots:
            if cycle.status == CycleStatus.WATCHING:
                equity = ledger.equity0 + ledger.realized
                intents = ledger.engine.on_price(cycle, l, l, inst, equity, now=now)
                for intent in intents:
                    if intent.kind == IntentKind.FILL_LEVEL:
                        target = D(intent.payload.get("target_price") or str(l))
                        buy = fill_px_for_buy(o, l, target)
                        if buy is None:
                            continue
                        contracts = D(intent.payload.get("contracts") or "0")
                        if contracts > ZERO and not intent.payload.get("rejected"):
                            self._fill(ledger, cycle, 1, contracts, buy, ts)
            return
        equity = ledger.equity0 + ledger.realized
        trail_intents = ledger.engine.on_price(cycle, h, h, inst, equity, now=now)
        for intent in trail_intents:
            if intent.kind == IntentKind.UPDATE_TRAIL:
                self._queue_or_apply(ledger, intent)
            if intent.kind == IntentKind.CLOSE_CYCLE:
                stop = D(intent.payload.get("trail_stop_price") or intent.payload.get("market_price") or str(h))
                fill = fill_px_for_sell(o, l, stop)
                if fill is not None:
                    self._close(ledger, cycle, fill, ts, str(intent.payload.get("close_reason") or "trail_stop"))
                    return
        if cycle.status != CycleStatus.CLOSED:
            timed = ledger.engine.on_price(cycle, c, c, inst, equity, now=now)
            for intent in timed:
                if intent.kind == IntentKind.CLOSE_CYCLE:
                    self._close(ledger, cycle, c, ts + BAR_1, str(intent.payload.get("close_reason") or "time_stop"))
                    return
                if intent.kind == IntentKind.UPDATE_TRAIL:
                    self._queue_or_apply(ledger, intent)

    def run(self) -> dict:
        stamps = self.universe_ts()
        needed: set[str] = set()
        print(f"重建涨幅榜 {len(stamps)} 根 15m ...", flush=True)
        rank_cache: dict[int, list[RankingCandidate]] = {}
        for n, ts_open in enumerate(stamps, start=1):
            ranked = ranking_at(ts_open, self.bars_15, self.instruments)
            rank_cache[ts_open] = ranked
            liquid = [item for item in ranked if is_liquid_enough(item.quote_volume_est, MIN_QUOTE)]
            for item in liquid[:10]:
                needed.add(item.inst_id)
            if n % 50 == 0:
                print(f"  榜 {n}/{len(stamps)} 观察池 {len(needed)}", flush=True)
        self.download_1m(needed)

        last_px: dict[str, Decimal] = {}
        for n, ts_open in enumerate(stamps, start=1):
            ranked = rank_cache[ts_open]
            liquid = [item for item in ranked if is_liquid_enough(item.quote_volume_est, MIN_QUOTE)]
            for item in ranked:
                last_px[item.inst_id] = item.last
            scan_ms = ts_open + BAR_15
            for ledger in self.ledgers.values():
                entry = take_open_slots(liquid, ledger.config.ranking_limit, ledger.banned)
                hold = take_open_slots(
                    liquid,
                    max(ledger.config.ranking_hold_limit, ledger.config.ranking_limit),
                    ledger.banned,
                )
                self.apply_ranking(ledger, entry, hold, ranked, last_px)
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
                eq = self.equity(ledger, last_px)
                ledger.curve.append({"t": iso(scan_ms), "equity": float(eq), "pct": float((eq / ledger.equity0 - 1) * 100)})
            if n % 20 == 0:
                print(f"  回放 {n}/{len(stamps)} {iso(scan_ms)}", flush=True)

        for ledger in self.ledgers.values():
            for cycle in list(ledger.cycles):
                if cycle.status == CycleStatus.CLOSED or not cycle.lots:
                    if cycle.status != CycleStatus.CLOSED and not cycle.lots:
                        cycle.status = CycleStatus.CLOSED
                    continue
                px = last_px.get(cycle.inst_id)
                if px is None:
                    continue
                self._close(ledger, cycle, px, self.end_ms, "backtest_end")
        return self.report(stamps, last_px)

    def report(self, stamps: list[int], last_px: dict[str, Decimal]) -> dict:
        profiles = []
        for profile in STRATEGY_PROFILES:
            ledger = self.ledgers[profile]
            wins = [t for t in ledger.trades if t.pnl > 0]
            closed = [t for t in ledger.trades if t.reason != "backtest_end"]
            reasons: dict[str, int] = {}
            for trade in ledger.trades:
                reasons[trade.reason] = reasons.get(trade.reason, 0) + 1
            eq = ledger.equity0 + ledger.realized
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
        payload = {
            "start": iso(self.start_ms),
            "end": iso(self.end_ms),
            "bars15": len(stamps),
            "universe": len(self.bars_15),
            "oneMinuteNames": len(self.bars_1),
            "notes": [
                "涨幅榜用已收盘 15m 的 close / 24h 前 close，成交额用过去 96 根 volCcy×最新价。",
                "15m 收盘后才开仓，成交价用随后 1m 开盘或触及价，不用当根未收盘数据。",
                "K 线内做多先看低点再看高点；不含资金费。",
            ],
            "profiles": profiles,
        }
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


def main() -> None:
    end = align_15m(int(now_utc().timestamp() * 1000) - BAR_15)
    start = end - 7 * 24 * 60 * 60 * 1000
    bt = WeekBacktest(start, end)
    bt.download_15m()
    result = bt.run()
    print("\n=== 一周回测 ===", flush=True)
    print(f"{result['start']} → {result['end']}  UTC  15m根数={result['bars15']}", flush=True)
    for row in result["profiles"]:
        print(
            f"{row['label']}: 权益 {row['equity']}  盈亏 {row['pnl']} ({row['pnlPct']}%)  "
            f"交易 {row['trades']}  胜率 {row['winRate']}%",
            flush=True,
        )
    print(f"结果写入 {OUT}", flush=True)


if __name__ == "__main__":
    main()
