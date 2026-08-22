"""同一币多空双开：入榜价上下挂限价，两边成交后立刻对冲平掉，锁住价差。

纯套利：双腿成交 → 任意同一价平两边，毛利 ≈ 2×带宽，与之后涨跌无关。
单腿超时：市价平掉（不赌方向）。
单腿先碰到止损：记方向亏损，本轮结束。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

os.environ["BACKTEST_OFFLINE"] = "1"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.ranking.engine import is_liquid_enough
from backtest_week import BAR_15, MIN_QUOTE, load_market, resolve_window

MAKER = 0.0002
TAKER = 0.0005
MARGIN = 0.02
LEV = 10.0
NOTIONAL_FRAC = MARGIN * LEV  # 每腿名义 = 权益 × 20%
SL_PCT = 2.0
LIQ_PCT = 10.0


@dataclass
class Pair:
    inst_id: str
    start_i: int
    deadline_i: int
    anchor: float
    long_px: float
    short_px: float
    long_entry: float | None = None
    short_entry: float | None = None
    long_maker: bool = True
    short_maker: bool = True
    done: bool = False
    kind: str = ""
    pnl: float = 0.0


@dataclass
class Book:
    equity: float = 1000.0
    peak: float = 1000.0
    max_dd: float = 0.0
    dual: int = 0
    long_only: int = 0
    short_only: int = 0
    stopped: int = 0
    skipped: int = 0
    pnl_dual: float = 0.0
    pnl_single: float = 0.0
    pnl_stop: float = 0.0
    fees: float = 0.0
    curve: list[float] = field(default_factory=list)


def limit_long(o: float, low: float, trigger: float) -> tuple[float, bool] | None:
    if o <= trigger:
        return o, False
    if low < trigger:
        return trigger, True
    return None


def limit_short(o: float, high: float, trigger: float) -> tuple[float, bool] | None:
    if o >= trigger:
        return o, False
    if high > trigger:
        return trigger, True
    return None


def fee_open(notional: float, maker: bool) -> float:
    return notional * (MAKER if maker else TAKER)


def flatten_pnl(pair: Pair, exit_px: float, equity: float) -> tuple[float, float]:
    """返回 (净盈亏 U, 手续费 U)。qty 按当前权益每腿 20% 名义。"""
    pnl = 0.0
    fee = 0.0
    if pair.long_entry:
        n = equity * NOTIONAL_FRAC
        qty = n / pair.long_entry
        fee += fee_open(n, pair.long_maker) + exit_px * qty * TAKER
        pnl += (exit_px - pair.long_entry) * qty
    if pair.short_entry:
        n = equity * NOTIONAL_FRAC
        qty = n / pair.short_entry
        fee += fee_open(n, pair.short_maker) + exit_px * qty * TAKER
        pnl += (pair.short_entry - exit_px) * qty
    return pnl - fee, fee


def simulate(
    market,
    skip: int,
    take: int,
    band: float,
    wait: int,
    *,
    stop_pct: float | None = SL_PCT,
    same_window_only: bool = False,
) -> Book:
    book = Book()
    active: dict[str, Pair] = {}
    max_slots = take - skip

    for ts in market.stamps:
        liquid = [r for r in market.rank_cache[ts] if is_liquid_enough(r.quote_volume_est, MIN_QUOTE)]
        scan = ts + BAR_15
        live = {k: p for k, p in active.items() if not p.done}
        for item in liquid[skip:take]:
            if item.inst_id in live:
                continue
            if len(live) >= max_slots:
                book.skipped += 1
                continue
            bars = market.bars_1.get(item.inst_id)
            if bars is None:
                continue
            i = bars.at(scan)
            if i is None:
                continue
            anchor = float(bars.open[i])
            if anchor <= 0:
                continue
            pair = Pair(
                inst_id=item.inst_id,
                start_i=i,
                deadline_i=i + wait,
                anchor=anchor,
                long_px=anchor * (1.0 - band / 100.0),
                short_px=anchor * (1.0 + band / 100.0),
            )
            active[item.inst_id] = pair
            live[item.inst_id] = pair

        still: dict[str, Pair] = {}
        for inst_id, pair in list(active.items()):
            if pair.done:
                continue
            bars = market.bars_1.get(inst_id)
            if bars is None:
                continue
            win_end = bars.at(scan + BAR_15)
            if win_end is None:
                win_end = min(pair.start_i + 15, len(bars.ts))
            last = min(pair.deadline_i, win_end, len(bars.ts))
            resolved = False
            for j in range(pair.start_i, last):
                o = float(bars.open[j])
                h = float(bars.high[j])
                l = float(bars.low[j])
                c = float(bars.close[j])
                if pair.long_entry is None:
                    hit = limit_long(o, l, pair.long_px)
                    if hit:
                        pair.long_entry, pair.long_maker = hit
                if pair.short_entry is None:
                    hit = limit_short(o, h, pair.short_px)
                    if hit:
                        pair.short_entry, pair.short_maker = hit
                if pair.long_entry and pair.short_entry:
                    pnl, fee = flatten_pnl(pair, c, book.equity)
                    book.equity += pnl
                    book.fees += fee
                    book.dual += 1
                    book.pnl_dual += pnl
                    pair.done = True
                    resolved = True
                    break
                if pair.long_entry and not pair.short_entry:
                    liq = pair.long_entry * (1.0 - LIQ_PCT / 100.0)
                    if min(o, l) <= liq:
                        pnl, fee = flatten_pnl(pair, min(o, liq), book.equity)
                        book.equity += pnl
                        book.fees += fee
                        book.stopped += 1
                        book.pnl_stop += pnl
                        pair.done = True
                        resolved = True
                        break
                    if stop_pct is not None and l <= pair.long_entry * (1.0 - stop_pct / 100.0):
                        sl = pair.long_entry * (1.0 - stop_pct / 100.0)
                        pnl, fee = flatten_pnl(pair, sl, book.equity)
                        book.equity += pnl
                        book.fees += fee
                        book.stopped += 1
                        book.pnl_stop += pnl
                        pair.done = True
                        resolved = True
                        break
                if pair.short_entry and not pair.long_entry:
                    liq = pair.short_entry * (1.0 + LIQ_PCT / 100.0)
                    if max(o, h) >= liq:
                        pnl, fee = flatten_pnl(pair, max(o, liq), book.equity)
                        book.equity += pnl
                        book.fees += fee
                        book.stopped += 1
                        book.pnl_stop += pnl
                        pair.done = True
                        resolved = True
                        break
                    if stop_pct is not None and h >= pair.short_entry * (1.0 + stop_pct / 100.0):
                        sl = pair.short_entry * (1.0 + stop_pct / 100.0)
                        pnl, fee = flatten_pnl(pair, sl, book.equity)
                        book.equity += pnl
                        book.fees += fee
                        book.stopped += 1
                        book.pnl_stop += pnl
                        pair.done = True
                        resolved = True
                        break
            if resolved:
                continue
            pair.start_i = last
            if last >= pair.deadline_i or last >= len(bars.ts):
                close_i = min(max(last - 1, 0), len(bars.ts) - 1)
                c = float(bars.close[close_i])
                if pair.long_entry or pair.short_entry:
                    pnl, fee = flatten_pnl(pair, c, book.equity)
                    book.equity += pnl
                    book.fees += fee
                    book.pnl_single += pnl
                    if pair.long_entry:
                        book.long_only += 1
                    else:
                        book.short_only += 1
                pair.done = True
                continue
            still[inst_id] = pair
        active = still
        book.peak = max(book.peak, book.equity)
        if book.peak > 0:
            book.max_dd = max(book.max_dd, (book.peak - book.equity) / book.peak * 100.0)

    for pair in active.values():
        bars = market.bars_1.get(pair.inst_id)
        if bars is None or not (pair.long_entry or pair.short_entry):
            continue
        c = float(bars.close[-1])
        pnl, fee = flatten_pnl(pair, c, book.equity)
        book.equity += pnl
        book.fees += fee
        book.pnl_single += pnl
        if pair.long_entry and not pair.short_entry:
            book.long_only += 1
        elif pair.short_entry:
            book.short_only += 1

    return book


def simulate_paired_only(market, skip: int, take: int, band: float, wait: int) -> Book:
    """两边都碰到才成交，否则整单作废。没有单腿库存。"""
    book = Book()
    max_slots = take - skip
    busy: dict[str, int] = {}
    for ts in market.stamps:
        scan = ts + BAR_15
        busy = {k: v for k, v in busy.items() if v > scan}
        liquid = [r for r in market.rank_cache[ts] if is_liquid_enough(r.quote_volume_est, MIN_QUOTE)]
        opened = 0
        for item in liquid[skip:take]:
            if item.inst_id in busy:
                continue
            if opened + len(busy) >= max_slots:
                book.skipped += 1
                continue
            bars = market.bars_1.get(item.inst_id)
            if bars is None:
                continue
            i = bars.at(scan)
            if i is None:
                continue
            anchor = float(bars.open[i])
            if anchor <= 0:
                continue
            long_px = anchor * (1.0 - band / 100.0)
            short_px = anchor * (1.0 + band / 100.0)
            last = min(i + wait, len(bars.ts))
            hit_long = hit_short = False
            long_entry = short_entry = 0.0
            long_maker = short_maker = True
            exit_j = last - 1
            for j in range(i, last):
                o = float(bars.open[j])
                h = float(bars.high[j])
                l = float(bars.low[j])
                if not hit_long:
                    hit = limit_long(o, l, long_px)
                    if hit:
                        long_entry, long_maker = hit
                        hit_long = True
                if not hit_short:
                    hit = limit_short(o, h, short_px)
                    if hit:
                        short_entry, short_maker = hit
                        hit_short = True
                if hit_long and hit_short:
                    exit_j = j
                    break
            opened += 1
            busy[item.inst_id] = int(bars.ts[min(exit_j, len(bars.ts) - 1)])
            if not (hit_long and hit_short):
                continue
            pair = Pair(
                inst_id=item.inst_id,
                start_i=i,
                deadline_i=i + wait,
                anchor=anchor,
                long_px=long_px,
                short_px=short_px,
                long_entry=long_entry,
                short_entry=short_entry,
                long_maker=long_maker,
                short_maker=short_maker,
            )
            c = float(bars.close[exit_j])
            pnl, fee = flatten_pnl(pair, c, book.equity)
            book.equity += pnl
            book.fees += fee
            book.dual += 1
            book.pnl_dual += pnl
            book.peak = max(book.peak, book.equity)
            if book.peak > 0:
                book.max_dd = max(book.max_dd, (book.peak - book.equity) / book.peak * 100.0)
    return book


def pct(book: Book) -> float:
    return (book.equity / 1000.0 - 1.0) * 100.0


def row(wlabel, mode, book) -> None:
    print(
        f"{wlabel:<14}{mode:<18}{pct(book):>9.2f}{book.dual:>6}{book.long_only:>6}"
        f"{book.short_only:>6}{book.stopped:>6}{book.pnl_dual:>9.1f}"
        f"{book.pnl_single:>9.1f}{book.pnl_stop:>9.1f}{book.max_dd:>8.2f}{book.fees:>8.1f}"
    )


def main() -> None:
    windows = [
        ("07-17→07-24", "2026-07-24 18:15"),
        ("07-24→07-31", "2026-07-31 18:15"),
        ("07-31→08-07", "2026-08-07 18:15"),
        ("08-07→08-14", "2026-08-14 18:15"),
        ("08-14→08-21", "2026-08-21 18:15"),
    ]
    print(
        f"{'窗口':<14}{'模型':<18}{'权益%':>9}{'双腿':>6}{'单多':>6}{'单空':>6}"
        f"{'止损':>6}{'双腿U':>9}{'单腿U':>9}{'止损U':>9}{'回撤%':>8}{'费U':>8}"
    )
    for wlabel, end in windows:
        start, end_ms = resolve_window(end, 7)
        market = load_market(start, end_ms, quiet=True)
        row(wlabel, "双开+2%止损", simulate(market, 0, 3, 1.5, 60, stop_pct=2.0))
        row(wlabel, "双开无止损超时平", simulate(market, 0, 3, 1.5, 60, stop_pct=None))
        row(wlabel, "成对成交等15m", simulate_paired_only(market, 0, 3, 1.5, 15))
        row(wlabel, "成对成交等60m", simulate_paired_only(market, 0, 3, 1.5, 60))
        row(wlabel, "成对1.0%等15m", simulate_paired_only(market, 0, 3, 1.0, 15))


if __name__ == "__main__":
    main()
