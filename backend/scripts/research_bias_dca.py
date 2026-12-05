"""BIAS 分层 DCA：复现 tvcbots #indicator/bias 公开参数，并对照当前 ribbon。

页面公开规则（非源码）：
- 每单名义 = 权益 * Capital% （示例 1000 * 30% / 5x 保证金 = 60）
- 未平仓最多加仓 order_count 次
- 加仓间距 order_gap_pct（示例 1%）
- 限价平仓：均价上方 tp_pct（示例 1%）
- 手续费按他们自称的最高档 0.06%/边
- 订单条件越小越频繁 → 解释成 |BIAS| 入场阈值

本脚本只做研究回测，不改生产 YAML、不下单。
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "backend" / "scripts"))

CACHE_ROOT = ROOT / "data" / "backtest_week"
CACHE = CACHE_ROOT / "candles_5m"
CONFIG = ROOT / "config" / "strategy.demo.yaml"
OUT = ROOT / "data" / "bias_dca_research.json"
OUT_SHARED = ROOT / "data" / "bias_dca_shared.json"
OUT_SLICE = ROOT / "data" / "bias_dca_slice100.json"
DEFAULT_COINS = (
    "ZEC",
    "SOL",
    "XRP",
    "HYPE",
    "PEPE",
)
FEE = 0.0006
SLIP = 0.0005
MMR = 0.004
INITIAL = 1000.0
BAR_5M_MS = 5 * 60 * 1000
TF_FACTOR = {"5m": 1, "15m": 3, "2h": 24, "4h": 48, "8h": 96, "1d": 288}
TF_FACTOR_2H = {"2h": 1, "4h": 2, "8h": 4, "1d": 12}
ACTIVE_TF = TF_FACTOR
SOURCE_BAR_MS = BAR_5M_MS
CANDLE_DIR = {
    "5m": CACHE_ROOT / "candles_5m",
    "2H": CACHE_ROOT / "candles_2h",
}


def parse_ms(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=UTC).timestamp() * 1000)


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M")


def month_key(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m")


@dataclass(frozen=True)
class Params:
    name: str
    sma_len: int
    bias_th: float
    gap_pct: float
    tp_pct: float
    max_orders: int
    leverage: float
    capital_pct: float
    always_in: bool
    compound: bool
    both_sides: bool
    dual_hold: bool
    filter_tf: str
    max_inst_margin: float
    max_total_margin: float
    persist_bars: int = 0
    max_hold_bars: int = 0
    size_equity_cap: float = 0.0


def load_bars(coin: str, start_ms: int, end_ms: int, bar: str = "5m") -> tuple[np.ndarray, ...]:
    folder = CANDLE_DIR[bar]
    path = folder / f"{coin}-USDT-SWAP.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    rows = sorted(
        (
            row
            for row in raw
            if len(row) >= 6
            and (len(row) < 9 or str(row[8]) == "1")
            and start_ms <= int(row[0]) <= end_ms
        ),
        key=lambda row: int(row[0]),
    )
    if len(rows) < 200:
        raise RuntimeError(f"{coin} {bar} bars={len(rows)}")
    ts = np.asarray([int(row[0]) for row in rows], dtype=np.int64)
    opened = np.asarray([float(row[1]) for row in rows])
    high = np.asarray([float(row[2]) for row in rows])
    low = np.asarray([float(row[3]) for row in rows])
    closed = np.asarray([float(row[4]) for row in rows])
    return ts, opened, high, low, closed


def load_5m(coin: str, start_ms: int, end_ms: int) -> tuple[np.ndarray, ...]:
    return load_bars(coin, start_ms, end_ms, "5m")


def aggregate(ts: np.ndarray, o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, factor: int):
    n = (len(ts) // factor) * factor
    ts, o, h, l, c = ts[:n], o[:n], h[:n], l[:n], c[:n]
    shape = (len(ts) // factor, factor)
    return (
        ts.reshape(shape)[:, 0],
        o.reshape(shape)[:, 0],
        h.reshape(shape).max(axis=1),
        l.reshape(shape).min(axis=1),
        c.reshape(shape)[:, -1],
    )


def sma(series: np.ndarray, length: int) -> np.ndarray:
    out = np.full_like(series, np.nan, dtype=float)
    if length <= 1:
        return series.astype(float)
    csum = np.cumsum(series, dtype=float)
    out[length - 1 :] = (csum[length - 1 :] - np.concatenate(([0.0], csum[:-length]))) / length
    return out


def liq_price(avg: float, leverage: float, side: int) -> float:
    # isolated: px = avg * (1 + side * (mmr - 1/lev))
    move = MMR - 1.0 / leverage
    return avg * (1.0 + side * move)


def htf_arrays(
    ts: np.ndarray,
    opened: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    closed: np.ndarray,
    tf: str,
    sma_len: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    factor = ACTIVE_TF.get(tf)
    if not factor or factor <= 1:
        return None
    if len(ts) < factor * sma_len:
        return None
    h_ts, _, _, _, h_c = aggregate(ts, opened, high, low, closed, factor)
    h_ma = sma(h_c, sma_len)
    close_ms = h_ts + factor * SOURCE_BAR_MS
    return close_ms, h_c, h_ma


def htf_allow(close_ms: np.ndarray, h_c: np.ndarray, h_ma: np.ndarray, decision_ms: int) -> tuple[bool, bool]:
    idx = int(np.searchsorted(close_ms, decision_ms, side="right")) - 1
    if idx < 0 or np.isnan(h_ma[idx]):
        return False, False
    up = h_c[idx] > h_ma[idx]
    return up, (not up)


def simulate(
    ts: np.ndarray,
    opened: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    closed: np.ndarray,
    params: Params,
    raw_5m: tuple[np.ndarray, ...] | None = None,
    initial: float = INITIAL,
    record_curve: bool = False,
) -> dict:
    ma = sma(closed, params.sma_len)
    bias = (closed / ma - 1.0) * 100.0
    bar_ms = int(np.median(np.diff(ts))) if len(ts) > 1 else BAR_5M_MS
    htf = None
    if params.filter_tf and raw_5m is not None:
        htf = htf_arrays(*raw_5m, params.filter_tf, params.sma_len)
    equity = initial
    peak = initial
    max_dd = 0.0
    trades = 0
    wins = 0
    liquidations = 0
    fees = 0.0
    max_fills = 0
    pnls: list[float] = []
    curve_ts: list[int] = []
    curve_eq: list[float] = []

    books = [
        {
            "side": 0,
            "fills": 0,
            "avg": 0.0,
            "qty": 0.0,
            "last_fill": 0.0,
            "pending": 0,
        }
    ]
    if params.dual_hold:
        books.append(
            {
                "side": 0,
                "fills": 0,
                "avg": 0.0,
                "qty": 0.0,
                "last_fill": 0.0,
                "pending": 0,
            }
        )

    def mark_dd() -> None:
        nonlocal peak, max_dd
        peak = max(peak, equity)
        dd = (peak - equity) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

    def used_margin() -> float:
        total = 0.0
        for book in books:
            if book["qty"] > 0 and book["side"] != 0:
                total += (book["qty"] * book["avg"]) / params.leverage
        return total

    def position_mtm(px: float) -> float:
        total = 0.0
        for book in books:
            if book["qty"] <= 0 or book["side"] == 0:
                continue
            total += book["side"] * (px - book["avg"]) / book["avg"] * (book["qty"] * book["avg"])
        return total

    def close_at(book: dict, px: float) -> None:
        nonlocal equity, trades, wins, fees
        if book["side"] == 0 or book["qty"] <= 0:
            return
        fill = px * (1.0 - SLIP * book["side"])
        notional = book["qty"] * book["avg"]
        gross = book["side"] * (fill - book["avg"]) / book["avg"] * notional
        fee = abs(book["qty"] * fill) * FEE
        pnl = gross - fee
        equity += pnl
        fees += fee
        trades += 1
        if pnl > 0:
            wins += 1
        pnls.append(pnl)
        book["side"] = 0
        book["fills"] = 0
        book["avg"] = 0.0
        book["qty"] = 0.0
        book["last_fill"] = 0.0
        mark_dd()

    def open_fill(book: dict, px: float, new_side: int) -> None:
        nonlocal equity, fees, max_fills, liquidations
        if equity <= 1:
            return
        room = max(0.0, equity * 0.95 - used_margin())
        size_eq = equity
        if params.size_equity_cap > 0:
            size_eq = min(size_eq, params.size_equity_cap)
        notional = size_eq * params.capital_pct if params.compound else initial * params.capital_pct
        margin = notional / params.leverage
        if margin > room:
            if room <= equity * 0.01:
                return
            notional = room * params.leverage
        fill = px * (1.0 + SLIP * new_side)
        fee = abs(notional) * FEE
        extra_qty = notional / fill
        if book["qty"] <= 0:
            book["side"] = new_side
            book["avg"] = fill
            book["qty"] = extra_qty
            book["fills"] = 1
            book["opened_i"] = None
            book["extreme_streak"] = 0
        else:
            new_notional = book["qty"] * book["avg"] + extra_qty * fill
            book["qty"] = book["qty"] + extra_qty
            book["avg"] = new_notional / book["qty"]
            book["fills"] += 1
        book["last_fill"] = fill
        equity -= fee
        fees += fee
        max_fills = max(max_fills, book["fills"])
        lp = liq_price(book["avg"], params.leverage, book["side"])
        if (book["side"] > 0 and fill <= lp) or (book["side"] < 0 and fill >= lp):
            liquidations += 1
            close_at(book, lp)

    def manage_book(book: dict, i: int) -> None:
        nonlocal liquidations
        if book["pending"] and book["side"] == 0 and equity > 1:
            open_fill(book, opened[i], book["pending"])
            if book["side"] != 0:
                book["opened_i"] = i
                book["extreme_streak"] = 0
        book["pending"] = 0
        if book["side"] == 0 or book["qty"] <= 0:
            return
        lp = liq_price(book["avg"], params.leverage, book["side"])
        bar_ext = low[i] if book["side"] > 0 else high[i]
        hit_liq = (book["side"] > 0 and bar_ext <= lp) or (book["side"] < 0 and bar_ext >= lp)
        if hit_liq:
            liquidations += 1
            close_at(book, lp)
            return
        while book["side"] != 0 and book["fills"] < params.max_orders and equity > 1:
            next_px = book["last_fill"] * (1.0 - params.gap_pct * book["side"])
            if book["side"] > 0 and low[i] <= next_px:
                open_fill(book, next_px, book["side"])
                continue
            if book["side"] < 0 and high[i] >= next_px:
                open_fill(book, next_px, book["side"])
                continue
            break
        if book["side"] != 0 and book["qty"] > 0:
            tp = book["avg"] * (1.0 + params.tp_pct * book["side"])
            if book["side"] > 0 and high[i] >= tp:
                close_at(book, tp)
            elif book["side"] < 0 and low[i] <= tp:
                close_at(book, tp)
        if book["side"] == 0 or book["qty"] <= 0:
            return
        opened_i = book.get("opened_i")
        if opened_i is not None and i > opened_i:
            bval = float(bias[i])
            extreme = (not np.isnan(bval)) and (
                (book["side"] > 0 and bval <= -params.bias_th)
                or (book["side"] < 0 and bval >= params.bias_th)
            )
            if params.persist_bars > 0:
                book["extreme_streak"] = book.get("extreme_streak", 0) + 1 if extreme else 0
                if book["extreme_streak"] >= params.persist_bars:
                    close_at(book, closed[i])
                    return
            if params.max_hold_bars > 0 and i - opened_i >= params.max_hold_bars:
                close_at(book, closed[i])

    n = len(closed)
    for i in range(n):
        for book in books:
            manage_book(book, i)

        if equity > 1 and i + 1 < n and not np.isnan(bias[i]):
            allow_long = True
            allow_short = params.both_sides
            if htf is not None:
                allow_long, allow_short = htf_allow(*htf, int(ts[i]) + bar_ms)
                allow_short = allow_short and params.both_sides
            long_sig = params.always_in or bias[i] <= -params.bias_th
            short_sig = params.always_in or bias[i] >= params.bias_th
            if params.dual_hold:
                if allow_long and long_sig and books[0]["side"] == 0:
                    books[0]["pending"] = 1
                if allow_short and short_sig and books[1]["side"] == 0:
                    books[1]["pending"] = -1
            else:
                book = books[0]
                if book["side"] == 0:
                    if allow_long and long_sig:
                        book["pending"] = 1
                    elif allow_short and short_sig:
                        book["pending"] = -1

        mtm = equity + position_mtm(closed[i])
        peak = max(peak, mtm)
        dd = (peak - mtm) / peak if peak > 0 else 0.0
        max_dd = max(max_dd, dd)
        if record_curve:
            curve_ts.append(int(ts[i]))
            curve_eq.append(mtm)

    for book in books:
        if book["side"] != 0:
            close_at(book, closed[-1])

    ret = equity / initial - 1.0
    win_rate = (wins / trades) if trades else 0.0
    return {
        "finalEquity": round(equity, 2),
        "returnPct": round(ret * 100, 2),
        "maxDdPct": round(max_dd * 100, 2),
        "trades": trades,
        "wins": wins,
        "winRate": round(win_rate * 100, 1),
        "liquidations": liquidations,
        "fees": round(fees, 2),
        "maxFills": max_fills,
        "bars": int(n),
        "start": iso(int(ts[0])),
        "end": iso(int(ts[-1])),
        **(
            {
                "curveTs": curve_ts,
                "curveEq": curve_eq,
            }
            if record_curve
            else {}
        ),
    }


def _empty_book() -> dict:
    return {
        "side": 0,
        "fills": 0,
        "avg": 0.0,
        "qty": 0.0,
        "last_fill": 0.0,
        "pending": 0,
        "score": 0.0,
        "opened_t": 0,
        "extreme_streak": 0,
    }


def simulate_shared(
    series: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]],
    params: Params,
    initial: float = INITIAL,
    record_curve: bool = False,
    universe_by_month: dict[str, tuple[str, ...]] | None = None,
    funding: dict[str, dict[int, float]] | None = None,
) -> dict:
    """One shared book. Isolated per coin, shared cash/margin caps."""
    states: dict[str, dict] = {}
    for coin, (ts, o, h, l, c) in series.items():
        ma = sma(c, params.sma_len)
        bias = (c / ma - 1.0) * 100.0
        index = {int(t): i for i, t in enumerate(ts)}
        locks = (1, -1) if params.dual_hold else (0,)
        for lock in locks:
            key = coin if lock == 0 else f"{coin}:{'L' if lock > 0 else 'S'}"
            states[key] = {
                "label": coin,
                "lock": lock,
                "ts": ts,
                "o": o,
                "h": h,
                "l": l,
                "c": c,
                "bias": bias,
                "index": index,
                "book": _empty_book(),
                "pnl": 0.0,
                "trades": 0,
                "wins": 0,
                "liqs": 0,
                "skipped": 0,
            }
    timeline = sorted({int(t) for st in states.values() for t in st["ts"]})
    bar_ms = 2 * 60 * 60 * 1000
    equity = initial
    peak = initial
    max_dd = 0.0
    fees = 0.0
    funding_pnl = 0.0
    trade_pnls: list[float] = []
    max_open_coins = 0
    max_open_fills = 0
    blocked_entries = 0
    curve_ts: list[int] = []
    curve_eq: list[float] = []
    funding_rates = funding or {}

    def book_margin(book: dict) -> float:
        if book["qty"] <= 0 or book["side"] == 0:
            return 0.0
        return (book["qty"] * book["avg"]) / params.leverage

    def total_margin() -> float:
        return sum(book_margin(st["book"]) for st in states.values())

    def mtm_all(t: int) -> float:
        total = 0.0
        for st in states.values():
            book = st["book"]
            i = st["index"].get(t)
            if i is None or book["qty"] <= 0 or book["side"] == 0:
                continue
            px = float(st["c"][i])
            total += book["side"] * (px - book["avg"]) / book["avg"] * (book["qty"] * book["avg"])
        return total

    def size_equity() -> float:
        if params.size_equity_cap > 0:
            return min(equity, params.size_equity_cap)
        return equity

    def room_for(book: dict) -> float:
        used = total_margin()
        inst = book_margin(book)
        sized = size_equity()
        cap = min(
            equity * 0.95 - used,
            sized * params.max_total_margin - used,
            sized * params.max_inst_margin - inst,
        )
        return max(0.0, cap)

    def close_at(st: dict, px: float) -> None:
        nonlocal equity, fees
        book = st["book"]
        if book["side"] == 0 or book["qty"] <= 0:
            return
        fill = px * (1.0 - SLIP * book["side"])
        notional = book["qty"] * book["avg"]
        gross = book["side"] * (fill - book["avg"]) / book["avg"] * notional
        fee = abs(book["qty"] * fill) * FEE
        pnl = gross - fee
        equity += pnl
        fees += fee
        st["pnl"] += pnl
        st["trades"] += 1
        trade_pnls.append(pnl)
        if pnl > 0:
            st["wins"] += 1
        st["book"] = _empty_book()

    def open_fill(st: dict, px: float, new_side: int) -> bool:
        nonlocal equity, fees, blocked_entries
        if equity <= 1:
            return False
        book = st["book"]
        room = room_for(book)
        sized = size_equity()
        notional = sized * params.capital_pct if params.compound else initial * params.capital_pct
        margin = notional / params.leverage
        if margin > room:
            if book["side"] == 0 or room <= equity * 0.002:
                if book["side"] == 0:
                    blocked_entries += 1
                return False
            notional = room * params.leverage
        fill = px * (1.0 + SLIP * new_side)
        fee = abs(notional) * FEE
        extra_qty = notional / fill
        if book["qty"] <= 0:
            book["side"] = new_side
            book["avg"] = fill
            book["qty"] = extra_qty
            book["fills"] = 1
            book["opened_t"] = 0
            book["extreme_streak"] = 0
        else:
            new_notional = book["qty"] * book["avg"] + extra_qty * fill
            book["qty"] += extra_qty
            book["avg"] = new_notional / book["qty"]
            book["fills"] += 1
        book["last_fill"] = fill
        equity -= fee
        fees += fee
        lp = liq_price(book["avg"], params.leverage, book["side"])
        if (book["side"] > 0 and fill <= lp) or (book["side"] < 0 and fill >= lp):
            st["liqs"] += 1
            close_at(st, lp)
        return True

    def coins_at(t: int) -> list[str]:
        return [coin for coin, st in states.items() if t in st["index"]]

    for t in timeline:
        active = coins_at(t)
        if funding_rates:
            for coin in active:
                st = states[coin]
                book = st["book"]
                if book["side"] == 0 or book["qty"] <= 0:
                    continue
                rate = funding_rates.get(st["label"], {}).get(t)
                if rate is None:
                    continue
                pay = book["side"] * float(rate) * (book["qty"] * book["avg"])
                equity -= pay
                funding_pnl -= pay
                st["pnl"] -= pay
        pending = []
        for coin in active:
            st = states[coin]
            book = st["book"]
            if book["pending"] and book["side"] == 0:
                pending.append((abs(book["score"]), coin))
        for _, coin in sorted(pending, reverse=True):
            st = states[coin]
            i = st["index"][t]
            side = st["book"]["pending"]
            if open_fill(st, float(st["o"][i]), side):
                if st["book"]["side"] != 0:
                    st["book"]["pending"] = 0
                    st["book"]["opened_t"] = t
                    st["book"]["extreme_streak"] = 0
            else:
                st["skipped"] += 1

        for coin in active:
            st = states[coin]
            book = st["book"]
            i = st["index"][t]
            if book["side"] == 0 or book["qty"] <= 0:
                continue
            lp = liq_price(book["avg"], params.leverage, book["side"])
            ext = float(st["l"][i] if book["side"] > 0 else st["h"][i])
            if (book["side"] > 0 and ext <= lp) or (book["side"] < 0 and ext >= lp):
                st["liqs"] += 1
                close_at(st, lp)

        adds = []
        for coin in active:
            st = states[coin]
            book = st["book"]
            if book["side"] == 0 or book["fills"] >= params.max_orders:
                continue
            next_px = book["last_fill"] * (1.0 - params.gap_pct * book["side"])
            i = st["index"][t]
            hit = (book["side"] > 0 and float(st["l"][i]) <= next_px) or (
                book["side"] < 0 and float(st["h"][i]) >= next_px
            )
            if hit:
                adds.append((book["fills"], coin, next_px))
        for _, coin, next_px in sorted(adds, reverse=True):
            st = states[coin]
            book = st["book"]
            while book["side"] != 0 and book["fills"] < params.max_orders and equity > 1:
                px = book["last_fill"] * (1.0 - params.gap_pct * book["side"])
                i = st["index"][t]
                if book["side"] > 0 and float(st["l"][i]) <= px:
                    if not open_fill(st, px, book["side"]):
                        break
                    continue
                if book["side"] < 0 and float(st["h"][i]) >= px:
                    if not open_fill(st, px, book["side"]):
                        break
                    continue
                break

        for coin in active:
            st = states[coin]
            book = st["book"]
            if book["side"] == 0 or book["qty"] <= 0:
                continue
            i = st["index"][t]
            tp = book["avg"] * (1.0 + params.tp_pct * book["side"])
            if book["side"] > 0 and float(st["h"][i]) >= tp:
                close_at(st, tp)
            elif book["side"] < 0 and float(st["l"][i]) <= tp:
                close_at(st, tp)
            if book["side"] == 0 or book["qty"] <= 0:
                continue
            opened_t = int(book.get("opened_t") or 0)
            if opened_t and opened_t < t:
                bval = float(st["bias"][i])
                extreme = (not np.isnan(bval)) and (
                    (book["side"] > 0 and bval <= -params.bias_th)
                    or (book["side"] < 0 and bval >= params.bias_th)
                )
                if params.persist_bars > 0:
                    book["extreme_streak"] = (
                        int(book.get("extreme_streak") or 0) + 1 if extreme else 0
                    )
                    if book["extreme_streak"] >= params.persist_bars:
                        close_at(st, float(st["c"][i]))
                        continue
                if params.max_hold_bars > 0:
                    held = (t - opened_t) // bar_ms
                    if held >= params.max_hold_bars:
                        close_at(st, float(st["c"][i]))

        if t != timeline[-1]:
            ranked = []
            allowed = None
            if universe_by_month is not None:
                allowed = set(universe_by_month.get(month_key(t), ()))
            for coin in active:
                st = states[coin]
                book = st["book"]
                i = st["index"][t]
                b = float(st["bias"][i])
                if allowed is not None and st["label"] not in allowed:
                    continue
                if book["side"] != 0 or np.isnan(b):
                    continue
                long_sig = params.always_in or b <= -params.bias_th
                short_sig = params.both_sides and (params.always_in or b >= params.bias_th)
                lock = st["lock"]
                if lock == 1:
                    if long_sig:
                        ranked.append((abs(b), coin, 1, b))
                elif lock == -1:
                    if short_sig:
                        ranked.append((abs(b), coin, -1, b))
                elif long_sig:
                    ranked.append((abs(b), coin, 1, b))
                elif short_sig:
                    ranked.append((abs(b), coin, -1, b))
            for _, coin, side, b in sorted(ranked, reverse=True):
                st = states[coin]
                if st["book"]["side"] != 0:
                    continue
                st["book"]["pending"] = side
                st["book"]["score"] = b

        open_coins = sum(1 for st in states.values() if st["book"]["side"] != 0)
        open_fills = sum(st["book"]["fills"] for st in states.values())
        max_open_coins = max(max_open_coins, open_coins)
        max_open_fills = max(max_open_fills, open_fills)
        mtm = equity + mtm_all(t)
        peak = max(peak, mtm)
        max_dd = max(max_dd, (peak - mtm) / peak if peak > 0 else 0.0)
        if record_curve:
            curve_ts.append(int(t))
            curve_eq.append(mtm)

    last_t = timeline[-1]
    for st in states.values():
        if st["book"]["side"] != 0:
            i = st["index"].get(last_t)
            px = float(st["c"][i]) if i is not None else st["book"]["avg"]
            close_at(st, px)

    trades = sum(st["trades"] for st in states.values())
    wins = sum(st["wins"] for st in states.values())
    liqs = sum(st["liqs"] for st in states.values())
    win_pnls = [x for x in trade_pnls if x > 0]
    loss_pnls = [x for x in trade_pnls if x <= 0]
    win_pnl = float(sum(win_pnls))
    loss_pnl = float(sum(loss_pnls))
    avg_win = win_pnl / len(win_pnls) if win_pnls else 0.0
    avg_loss = abs(loss_pnl) / len(loss_pnls) if loss_pnls else 0.0
    profit_factor = (win_pnl / abs(loss_pnl)) if loss_pnl < 0 else (99.0 if win_pnls else 0.0)
    payoff = (avg_win / avg_loss) if avg_loss > 0 else 0.0
    expectancy = (float(sum(trade_pnls)) / trades) if trades else 0.0
    grouped: dict[str, dict] = {}
    for st in states.values():
        label = st["label"]
        row = grouped.setdefault(
            label,
            {"pnl": 0.0, "trades": 0, "wins": 0, "liqs": 0, "skipped": 0},
        )
        row["pnl"] += st["pnl"]
        row["trades"] += st["trades"]
        row["wins"] += st["wins"]
        row["liqs"] += st["liqs"]
        row["skipped"] += st["skipped"]
    per_coin = {
        coin: {
            "pnl": round(row["pnl"], 2),
            "returnPct": round(row["pnl"] / initial * 100, 2),
            "trades": row["trades"],
            "wins": row["wins"],
            "winRate": round((row["wins"] / row["trades"] * 100) if row["trades"] else 0.0, 1),
            "liquidations": row["liqs"],
            "skipped": row["skipped"],
        }
        for coin, row in grouped.items()
    }
    return {
        "finalEquity": round(equity, 2),
        "returnPct": round((equity / initial - 1.0) * 100, 2),
        "maxDdPct": round(max_dd * 100, 2),
        "trades": trades,
        "wins": wins,
        "winRate": round((wins / trades * 100) if trades else 0.0, 1),
        "losses": len(loss_pnls),
        "winPnl": round(win_pnl, 2),
        "lossPnl": round(loss_pnl, 2),
        "avgWin": round(avg_win, 4),
        "avgLoss": round(avg_loss, 4),
        "payoff": round(payoff, 4),
        "profitFactor": round(profit_factor, 4),
        "expectancy": round(expectancy, 4),
        "liquidations": liqs,
        "fees": round(fees, 2),
        "maxOpenCoins": max_open_coins,
        "maxOpenFills": max_open_fills,
        "blockedEntries": blocked_entries,
        "fundingPnl": round(funding_pnl, 2),
        "bars": len(timeline),
        "start": iso(timeline[0]),
        "end": iso(timeline[-1]),
        "perCoin": per_coin,
        **(
            {
                "curveTs": curve_ts,
                "curveEq": curve_eq,
            }
            if record_curve
            else {}
        ),
    }


def params_from_yaml() -> Params:
    raw = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
    overlay = ((raw.get("strategies") or {}).get("bias") or {})
    nested = overlay.get("bias") or {}
    leverage = float(overlay["leverage"])
    margin = float(overlay["margin_pct_per_level"]) / 100.0
    direction = str(overlay.get("direction", "long")).strip().lower()
    both_sides = direction in {"both", "both_sides", "long_short"}
    return Params(
        name="yaml",
        sma_len=int(nested.get("sma_len", 20)),
        bias_th=float(nested.get("threshold", 2)),
        gap_pct=float(overlay["wave_gap_pct"]) / 100.0,
        tp_pct=float(overlay["take_profit_pct"]) / 100.0,
        max_orders=int(overlay["max_levels"]),
        leverage=leverage,
        capital_pct=margin * leverage,
        always_in=False,
        compound=bool(nested.get("compound", False)),
        both_sides=both_sides,
        dual_hold=bool(nested.get("dual_hold", False)),
        filter_tf=str(nested.get("filter_timeframe", "") or ""),
        max_inst_margin=float(overlay.get("max_instrument_margin_pct", 5)) / 100.0,
        max_total_margin=float(overlay.get("max_total_margin_pct", 20)) / 100.0,
        persist_bars=int(nested.get("persist_bars", 0) or 0),
        max_hold_bars=0,
        size_equity_cap=0.0,
    )


def research_variants(base: Params) -> tuple[Params, ...]:
    return (
        replace(base, name="long", both_sides=False, dual_hold=False, filter_tf=""),
        replace(base, name="both", both_sides=True, dual_hold=False, filter_tf=""),
        replace(base, name="dual", both_sides=True, dual_hold=True, filter_tf=""),
        replace(base, name="both_8h", both_sides=True, dual_hold=False, filter_tf="8h"),
        replace(base, name="both_1d", both_sides=True, dual_hold=False, filter_tf="1d"),
        replace(base, name="dual_1d", both_sides=True, dual_hold=True, filter_tf="1d"),
    )

WINDOWS = {
    "year": ("2025-11-01 00:00", "2026-12-02 00:00"),
    "nov_apr": ("2025-11-01 00:00", "2026-04-24 00:00"),
    "full": ("2026-04-24 00:00", "2026-12-02 00:00"),
    "may_aug": ("2026-05-01 00:00", "2026-09-01 00:00"),
    "sep_dec": ("2026-09-01 00:00", "2026-12-02 00:00"),
}


def span_windows(start: str, end: str) -> dict[str, tuple[str, str]]:
    fmt = "%Y-%m-%d %H:%M"
    start_dt = datetime.strptime(start, fmt).replace(tzinfo=UTC)
    end_dt = datetime.strptime(end, fmt).replace(tzinfo=UTC)
    out: dict[str, tuple[str, str]] = {"all": (start, end)}
    cursor = start_dt
    index = 1
    while cursor < end_dt:
        nxt = datetime(
            cursor.year + 1,
            cursor.month,
            cursor.day,
            cursor.hour,
            cursor.minute,
            tzinfo=UTC,
        )
        stop = min(nxt, end_dt)
        out[f"y{index}"] = (cursor.strftime(fmt), stop.strftime(fmt))
        cursor = nxt
        index += 1
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2025-11-01 00:00")
    parser.add_argument("--end", default="2026-12-02 00:00")
    parser.add_argument(
        "--coins",
        default=",".join(DEFAULT_COINS),
        help="comma-separated symbols without -USDT-SWAP",
    )
    parser.add_argument(
        "--shared",
        action="store_true",
        help="one 1000U book across coins; YAML instrument/total margin caps",
    )
    parser.add_argument(
        "--slice",
        type=float,
        default=0.0,
        help="isolated USDT per coin; 100 → ten 100U books, total 1000",
    )
    parser.add_argument(
        "--compound",
        action="store_true",
        help="size each fill from current equity, not initial",
    )
    parser.add_argument(
        "--bar",
        default="5m",
        choices=("5m", "2H"),
        help="source candles: 5m aggregated to 2h, or native OKX 2H",
    )
    parser.add_argument(
        "--yearly",
        action="store_true",
        help="windows = full span plus consecutive 12-month slices",
    )
    parser.add_argument("--tag", default="", help="suffix for output json names")
    args = parser.parse_args()
    global ACTIVE_TF, SOURCE_BAR_MS, OUT, OUT_SHARED
    if args.bar == "2H":
        ACTIVE_TF = TF_FACTOR_2H
        SOURCE_BAR_MS = 2 * 60 * 60 * 1000
    if args.tag:
        OUT = OUT.with_name(f"{OUT.stem}_{args.tag}{OUT.suffix}")
        OUT_SHARED = OUT_SHARED.with_name(f"{OUT_SHARED.stem}_{args.tag}{OUT_SHARED.suffix}")
    full_start, full_end = parse_ms(args.start), parse_ms(args.end)
    coins = tuple(
        dict.fromkeys(part.strip().upper() for part in args.coins.split(",") if part.strip())
    )
    windows = span_windows(args.start, args.end) if args.yearly else WINDOWS

    data: dict[str, tuple[np.ndarray, ...]] = {}
    coverage = {}
    for coin in coins:
        print(f"load {coin} {args.bar}", flush=True)
        try:
            bars = load_bars(coin, full_start, full_end, args.bar)
        except (FileNotFoundError, RuntimeError) as exc:
            print(f"  skip {coin}: {exc}", flush=True)
            continue
        ts = bars[0]
        coverage[coin] = {
            "bars": int(len(ts)),
            "start": iso(int(ts[0])),
            "end": iso(int(ts[-1])),
            "gaps": int(np.sum(np.diff(ts) != SOURCE_BAR_MS)),
        }
        print(f"  {coverage[coin]}", flush=True)
        data[coin] = bars
    if not data:
        raise SystemExit("no coins loaded")

    variants = research_variants(params_from_yaml())
    if args.compound:
        variants = tuple(replace(item, compound=True) for item in variants)
    tfs = {"2h": 1 if args.bar == "2H" else 24}
    if args.slice > 0:
        slice_eq = float(args.slice)
        slice_variants = tuple(v for v in variants if v.name in {"long", "both"})
        slice_rows = []
        n_coins_total = 0
        for window_name, (w_start, w_end) in windows.items():
            w0, w1 = parse_ms(w_start), parse_ms(w_end)
            for params in slice_variants:
                per_coin = {}
                curves: dict[str, tuple[list[int], list[float]]] = {}
                for coin, bars in data.items():
                    mask = (bars[0] >= w0) & (bars[0] <= w1)
                    sliced = tuple(arr[mask] for arr in bars)
                    if len(sliced[0]) < 200:
                        continue
                    ts, o, h, l, c = aggregate(*sliced, 24)
                    stats = simulate(
                        ts, o, h, l, c, params, raw_5m=sliced, initial=slice_eq, record_curve=True
                    )
                    curves[coin] = (stats.pop("curveTs"), stats.pop("curveEq"))
                    per_coin[coin] = {
                        "pnl": round(stats["finalEquity"] - slice_eq, 2),
                        **stats,
                    }
                if len(per_coin) < 2:
                    continue
                n_coins_total = len(per_coin)
                capital = slice_eq * len(per_coin)
                all_ts = sorted({t for ts_, _ in curves.values() for t in ts_})
                last = {coin: slice_eq for coin in curves}
                idx = {coin: 0 for coin in curves}
                peak = capital
                max_dd = 0.0
                port_final = 0.0
                for t in all_ts:
                    total = 0.0
                    for coin, (cts, ceq) in curves.items():
                        i = idx[coin]
                        while i < len(cts) and cts[i] <= t:
                            last[coin] = ceq[i]
                            i += 1
                        idx[coin] = i
                        total += last[coin]
                    peak = max(peak, total)
                    max_dd = max(max_dd, (peak - total) / peak if peak else 0.0)
                    port_final = total
                trades = sum(p["trades"] for p in per_coin.values())
                wins = sum(p["wins"] for p in per_coin.values())
                liqs = sum(p["liquidations"] for p in per_coin.values())
                fees = round(sum(p["fees"] for p in per_coin.values()), 2)
                row = {
                    "window": window_name,
                    "variant": params.name,
                    "tf": "2h",
                    "coins": len(per_coin),
                    "capital": capital,
                    "finalEquity": round(port_final, 2),
                    "returnPct": round((port_final / capital - 1.0) * 100, 2),
                    "maxDdPct": round(max_dd * 100, 2),
                    "trades": trades,
                    "wins": wins,
                    "winRate": round((wins / trades * 100) if trades else 0.0, 1),
                    "liquidations": liqs,
                    "fees": fees,
                    "perCoin": {
                        coin: {
                            "pnl": part["pnl"],
                            "returnPct": part["returnPct"],
                            "finalEquity": part["finalEquity"],
                            "maxDdPct": part["maxDdPct"],
                            "trades": part["trades"],
                            "winRate": part["winRate"],
                            "liquidations": part["liquidations"],
                            "fees": part["fees"],
                        }
                        for coin, part in per_coin.items()
                    },
                }
                slice_rows.append(row)
                print(
                    f"slice{slice_eq:.0f} {window_name:8} {params.name:6} "
                    f"cap={capital:.0f} ret={row['returnPct']:+7.2f}% "
                    f"dd={row['maxDdPct']:6.2f}% n={trades:5} wr={row['winRate']:5.1f}% "
                    f"liq={liqs} end={row['finalEquity']:.2f}",
                    flush=True,
                )
                for coin, part in row["perCoin"].items():
                    print(
                        f"         {coin:4} pnl={part['pnl']:+8.2f} "
                        f"ret={part['returnPct']:+7.2f}% dd={part['maxDdPct']:5.2f} "
                        f"n={part['trades']:4} liq={part['liquidations']}",
                        flush=True,
                    )
        payload = {
            "generatedAt": datetime.now(UTC).isoformat(),
            "mode": f"isolated_{slice_eq:.0f}_x{n_coins_total}",
            "assumptions": {
                "feePerSide": FEE,
                "slippage": SLIP,
                "mmr": MMR,
                "perCoin": slice_eq,
                "isolated": True,
                "compound": bool(slice_variants[0].compound),
                "notionalPerFill": slice_eq * slice_variants[0].capital_pct,
            },
            "params": [asdict(item) for item in slice_variants],
            "coverage": coverage,
            "results": slice_rows,
        }
        out_path = (
            OUT_SLICE.with_name("bias_dca_slice100_compound.json")
            if args.compound
            else OUT_SLICE
        )
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"wrote {out_path}", flush=True)
        return

    if args.shared:
        shared_variants = tuple(v for v in variants if v.name in {"long", "both", "dual"})
        shared_rows = []
        for window_name, (w_start, w_end) in windows.items():
            w0, w1 = parse_ms(w_start), parse_ms(w_end)
            series: dict[str, tuple[np.ndarray, ...]] = {}
            for coin, bars in data.items():
                mask = (bars[0] >= w0) & (bars[0] <= w1)
                sliced = tuple(arr[mask] for arr in bars)
                if len(sliced[0]) < 200:
                    continue
                series[coin] = aggregate(*sliced, 24)
            if len(series) < 2:
                continue
            for params in shared_variants:
                stats = simulate_shared(series, params)
                row = {"window": window_name, "variant": params.name, "tf": "2h", **stats}
                shared_rows.append(row)
                print(
                    f"shared {window_name:8} {params.name:6} "
                    f"ret={stats['returnPct']:+7.2f}% dd={stats['maxDdPct']:6.2f}% "
                    f"n={stats['trades']:5} wr={stats['winRate']:5.1f}% "
                    f"liq={stats['liquidations']} open={stats['maxOpenCoins']}/"
                    f"{stats['maxOpenFills']} block={stats['blockedEntries']}",
                    flush=True,
                )
                for coin, part in stats["perCoin"].items():
                    print(
                        f"         {coin:4} pnl={part['pnl']:+8.2f} "
                        f"n={part['trades']:4} wr={part['winRate']:5.1f} "
                        f"liq={part['liquidations']} skip={part['skipped']}",
                        flush=True,
                    )
        payload = {
            "generatedAt": datetime.now(UTC).isoformat(),
            "mode": "shared_1000",
            "assumptions": {
                "feePerSide": FEE,
                "slippage": SLIP,
                "mmr": MMR,
                "initial": INITIAL,
                "maxInstrumentMarginPct": shared_variants[0].max_inst_margin,
                "maxTotalMarginPct": shared_variants[0].max_total_margin,
                "entryPriority": "|BIAS| desc",
                "addPriority": "deeper fills first",
            },
            "params": [asdict(item) for item in shared_variants],
            "coverage": coverage,
            "results": shared_rows,
        }
        OUT_SHARED.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"wrote {OUT_SHARED}", flush=True)
        return

    results = []
    for window_name, (w_start, w_end) in windows.items():
        w0, w1 = parse_ms(w_start), parse_ms(w_end)
        for coin, bars in data.items():
            mask = (bars[0] >= w0) & (bars[0] <= w1)
            sliced = tuple(arr[mask] for arr in bars)
            if len(sliced[0]) < 200:
                continue
            for tf_name, factor in tfs.items():
                ts, o, h, l, c = sliced if factor == 1 else aggregate(*sliced, factor)
                bh = (c[-1] / c[0] - 1.0) * 100.0
                for params in variants:
                    stats = simulate(ts, o, h, l, c, params, raw_5m=sliced)
                    row = {
                        "window": window_name,
                        "coin": coin,
                        "tf": tf_name,
                        "variant": params.name,
                        "buyHoldPct": round(bh, 2),
                        **stats,
                    }
                    results.append(row)
                    print(
                        f"{window_name:8} {coin:4} {tf_name:3} {params.name:14} "
                        f"ret={stats['returnPct']:+8.1f}% dd={stats['maxDdPct']:6.1f}% "
                        f"n={stats['trades']:5} wr={stats['winRate']:5.1f}% "
                        f"liq={stats['liquidations']} bh={bh:+6.1f}%",
                        flush=True,
                    )

    payload = {
        "generatedAt": datetime.now(UTC).isoformat(),
        "window": {"start": args.start, "end": args.end},
        "assumptions": {
            "feePerSide": FEE,
            "slippage": SLIP,
            "mmr": MMR,
            "initial": INITIAL,
            "path": "long: low then high; first fill next open",
            "capitalPctIsNotionalPerFill": True,
            "htfFilter": "completed higher-tf close vs SMA; no partial bar",
        },
        "params": [asdict(item) for item in variants],
        "coverage": coverage,
        "results": results,
    }
    OUT.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"wrote {OUT}", flush=True)


if __name__ == "__main__":
    main()
