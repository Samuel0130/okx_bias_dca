"""用当前规则回放实际买过的周期（1m K 线）。"""
from __future__ import annotations

import json
import sqlite3
import time
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

DB = r"C:/Users/jinto/Desktop/okx_dca/data/okx_dca.sqlite"
CACHE = Path(r"C:/Users/jinto/Desktop/okx_dca/data/candle_cache.json")
OUT = Path(r"C:/Users/jinto/Desktop/okx_dca/data/current_rules_replay.json")
UA = {"User-Agent": "Mozilla/5.0"}
FEE = Decimal("0.0005")
ONE = Decimal("1")
Q = Decimal("0.00000001")
MIN_QUOTE = Decimal("1000000")
AVG_DD = Decimal("7.00")
LAST_STOP = Decimal("3.33")
TRAIL_PCT = Decimal("3.33")
TP_NET = Decimal("0.50")
MAX_LEVELS = {"short": 1, "wave": 4, "pullback": 1}
TRAIL_MIN = {"short": 1, "wave": 4, "pullback": 1}
TIME_STOP_MIN = {"short": 30, "wave": 0, "pullback": 30}


def D(x) -> Decimal:
    return Decimal(str(x or "0"))


def parse_dt(raw) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=timezone.utc)
        return raw.astimezone(timezone.utc)
    text = str(raw).replace("Z", "")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def ms(raw) -> int | None:
    dt = parse_dt(raw)
    if dt is None:
        return None
    return int(dt.timestamp() * 1000)


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def load_cache() -> dict:
    if CACHE.exists():
        return json.loads(CACHE.read_text(encoding="utf-8"))
    return {}


def save_cache(cache: dict) -> None:
    CACHE.write_text(json.dumps(cache), encoding="utf-8")


def candles(inst: str, start_ms: int, end_ms: int, cache: dict) -> list[list[str]]:
    key = f"{inst}:{start_ms}:{end_ms}:1m"
    if key in cache:
        return cache[key]
    out: list[list[str]] = []
    after = str(end_ms)
    guard = 0
    while guard < 100:
        guard += 1
        url = (
            "https://www.okx.com/api/v5/market/history-candles"
            f"?instId={inst}&bar=1m&after={after}&limit=100"
        )
        try:
            rows = fetch_json(url).get("data") or []
        except Exception as exc:
            print("fetch fail", inst, exc)
            break
        if not rows:
            break
        stop = False
        for row in rows:
            ts = int(row[0])
            if ts < start_ms:
                stop = True
                continue
            if ts <= end_ms:
                out.append(row)
        oldest = int(rows[-1][0])
        if stop or oldest <= start_ms:
            break
        after = str(oldest)
        time.sleep(0.08)
    out.sort(key=lambda x: int(x[0]))
    cache[key] = out
    return out


def net_tp(avg: Decimal) -> Decimal:
    return (avg * (ONE + TP_NET / Decimal("100"))) / (ONE - FEE)


def trade_pnl(avg: Decimal, qty: Decimal, ct: Decimal, px: Decimal, open_fee: Decimal) -> Decimal:
    if qty <= 0:
        return Decimal("0")
    close_n = qty * ct * px
    open_n = qty * ct * avg
    return (close_n - open_n) - close_n * FEE - open_fee


def load_ranking(con: sqlite3.Connection) -> list[tuple[int, dict[str, Decimal], set[str]]]:
    snaps = []
    for snap in con.execute("select id, scanned_at from ranking_snapshots order by scanned_at"):
        ts = ms(snap["scanned_at"])
        if ts is None:
            continue
        items = list(
            con.execute(
                """
                select inst_id, rank, quote_volume_est
                from ranking_items
                where snapshot_id=?
                order by rank
                """,
                (snap["id"],),
            )
        )
        vol = {r["inst_id"]: D(r["quote_volume_est"]) for r in items}
        liquid = [r["inst_id"] for r in items if D(r["quote_volume_est"]) >= MIN_QUOTE][:10]
        snaps.append((ts, vol, set(liquid)))
    return snaps


def volume_at(snaps: list, inst: str, t: int) -> Decimal | None:
    last = None
    for ts, vol, _hold in snaps:
        if ts <= t:
            last = vol.get(inst)
        else:
            break
    return last


def load_cycles(con: sqlite3.Connection) -> list[dict]:
    ledgers = {r["id"]: r["name"] for r in con.execute("select id, name from strategy_ledgers")}
    inst_ct = {
        r["inst_id"]: D(r["ct_val"]) * D(r["ct_mult"] or 1)
        for r in con.execute("select inst_id, ct_val, ct_mult from instrument_metadata")
    }
    liq_times: dict[tuple[str, str], int] = {}
    cycles = []
    for row in con.execute(
        """
        select id, short_id, ledger_id, inst_id, status, started_at, closed_at,
               realized_pnl, close_reason, current_level
        from strategy_cycles
        where inst_id not like 'TEST%'
        order by started_at
        """
    ):
        profile = ledgers.get(row["ledger_id"], "?")
        started = ms(row["started_at"]) or 0
        if row["close_reason"] == "exchange_forced_close":
            closed = ms(row["closed_at"]) or started
            key = (profile, row["inst_id"])
            liq_times[key] = min(closed, liq_times.get(key, closed))
        fills = []
        for f in con.execute(
            """
            select f.fill_time, f.price, f.size, ifnull(w.level_number, 1) as level_number
            from fills f
            join orders o on o.id = f.order_id
            left join wave_levels w on w.id = o.level_id
            where o.cycle_id=? and f.side='buy'
            order by f.fill_time
            """,
            (row["id"],),
        ):
            t = ms(f["fill_time"])
            if t is None:
                continue
            fills.append(
                {
                    "ts": t,
                    "px": D(f["price"]),
                    "qty": D(f["size"]),
                    "level": int(f["level_number"] or 1),
                }
            )
        if not fills:
            continue
        max_lv = MAX_LEVELS.get(profile, 1)
        kept = [x for x in fills if x["level"] <= max_lv]
        if not kept:
            continue
        cycles.append(
            {
                "id": row["id"],
                "short": row["short_id"],
                "profile": profile,
                "inst": row["inst_id"],
                "started": started,
                "closed": ms(row["closed_at"]),
                "actual_pnl": D(row["realized_pnl"] or 0),
                "actual_reason": row["close_reason"] or row["status"],
                "status": row["status"],
                "fills": kept,
                "raw_fill_n": len(fills),
                "ct": inst_ct.get(row["inst_id"], Decimal("1")),
                "max_levels": max_lv,
                "trail_min": TRAIL_MIN.get(profile, 1),
                "time_stop_min": TIME_STOP_MIN.get(profile, 0),
            }
        )
    for cyc in cycles:
        key = (cyc["profile"], cyc["inst"])
        first_liq = liq_times.get(key)
        cyc["banned"] = first_liq is not None and first_liq < cyc["fills"][0]["ts"]
    return cycles


def replay(cyc: dict, bars: list[list[str]], snaps: list) -> dict:
    fills = cyc["fills"]
    ct = cyc["ct"]
    fi = 0
    qty = Decimal("0")
    cost = Decimal("0")
    open_fee = Decimal("0")
    level = 0
    last_px_fill = None
    armed = False
    high = None
    stop = None
    floor = None
    last_close = None
    opened_ts = fills[0]["ts"]
    hold = None
    snap_i = 0

    def avg() -> Decimal | None:
        return (cost / qty) if qty > 0 else None

    for bar in bars:
        ts = int(bar[0])
        h, l, c = D(bar[2]), D(bar[3]), D(bar[4])
        while snap_i < len(snaps) and snaps[snap_i][0] <= ts:
            hold = snaps[snap_i][2]
            snap_i += 1
        while fi < len(fills) and fills[fi]["ts"] <= ts + 59_000:
            f = fills[fi]
            qty += f["qty"]
            cost += f["px"] * f["qty"]
            open_fee += f["qty"] * ct * f["px"] * FEE
            last_px_fill = f["px"]
            level = max(level, f["level"])
            fi += 1
        if qty <= 0:
            continue
        a = avg()
        last_close = c
        stop_px = a * (ONE - AVG_DD / Decimal("100"))
        if level >= cyc["max_levels"] and last_px_fill is not None:
            last_stop = last_px_fill * (ONE - LAST_STOP / Decimal("100"))
            if last_stop > stop_px:
                stop_px = last_stop
        if l <= stop_px:
            px = min(c, stop_px)
            return _done(cyc, a, qty, ct, px, open_fee, ts, "stop_loss", level)
        tp = net_tp(a)
        can_arm = level >= cyc["trail_min"]
        just = False
        if can_arm and (armed or h >= tp):
            if not armed:
                armed = True
                just = True
                high = h
                floor = tp
                stop = high * (ONE - TRAIL_PCT / Decimal("100"))
                if stop < floor:
                    stop = floor
            else:
                if h > high:
                    high = h
                    stop = high * (ONE - TRAIL_PCT / Decimal("100"))
                    if stop < floor:
                        stop = floor
            if (not just) and stop is not None and l <= stop:
                return _done(cyc, a, qty, ct, stop, open_fee, ts, "trail_stop", level)
        minutes = cyc["time_stop_min"]
        if minutes > 0 and not armed and ts >= opened_ts + minutes * 60_000 and c < a:
            return _done(cyc, a, qty, ct, c, open_fee, ts, "time_stop", level)
        if hold is not None and ts >= opened_ts + 60_000 and cyc["inst"] not in hold:
            return _done(cyc, a, qty, ct, c, open_fee, ts, "dropped_from_ranking", level)

    if qty <= 0 or last_close is None:
        return {
            "pnl": Decimal("0"),
            "reason": "no_pos",
            "exit": None,
            "level": 0,
            "ts": None,
        }
    a = avg()
    return _done(cyc, a, qty, ct, last_close, open_fee, None, "mark_to_market", level)


def _done(cyc, avg, qty, ct, px, open_fee, ts, reason, level) -> dict:
    pnl = trade_pnl(avg, qty, ct, px, open_fee).quantize(Q, rounding=ROUND_HALF_UP)
    return {
        "pnl": pnl,
        "reason": reason,
        "exit": px,
        "level": level,
        "ts": ts,
        "avg": avg,
        "qty": qty,
    }


def fnum(x) -> float:
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def main() -> None:
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    cycles = load_cycles(con)
    snaps = load_ranking(con)
    ledgers = {
        r["name"]: {
            "equity": fnum(r["current_equity"]),
            "realized": fnum(r["realized_pnl"]),
            "funding": fnum(r["total_funding"]),
            "fee": fnum(r["total_fee"]),
            "liq_fee": fnum(r["total_liquidation_fee"]),
        }
        for r in con.execute(
            "select name, current_equity, realized_pnl, total_funding, total_fee, total_liquidation_fee from strategy_ledgers"
        )
    }
    cache = load_cache()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    rows = []
    skipped = []
    for cyc in cycles:
        inst = cyc["inst"]
        start = cyc["fills"][0]["ts"]
        if cyc["banned"]:
            skipped.append(
                {
                    "profile": cyc["profile"],
                    "inst": inst.replace("-USDT-SWAP", ""),
                    "id": cyc["short"],
                    "actual": fnum(cyc["actual_pnl"]),
                    "replay": 0.0,
                    "reason": "skip_after_liquidation",
                    "actual_reason": cyc["actual_reason"],
                }
            )
            continue
        vol = volume_at(snaps, inst, start)
        if vol is not None and vol < MIN_QUOTE:
            skipped.append(
                {
                    "profile": cyc["profile"],
                    "inst": inst.replace("-USDT-SWAP", ""),
                    "id": cyc["short"],
                    "actual": fnum(cyc["actual_pnl"]),
                    "replay": 0.0,
                    "reason": "thin_volume",
                    "actual_reason": cyc["actual_reason"],
                    "quote_volume": float(vol),
                }
            )
            continue
        end = now_ms if cyc["closed"] is None else min(now_ms, cyc["closed"] + 180_000)
        end = min(end, start + 2 * 24 * 3600 * 1000)
        bars = candles(inst, start - 60_000, end, cache)
        if len(bars) < 3:
            print("skip no bars", inst, cyc["short"])
            skipped.append(
                {
                    "profile": cyc["profile"],
                    "inst": inst.replace("-USDT-SWAP", ""),
                    "id": cyc["short"],
                    "actual": fnum(cyc["actual_pnl"]),
                    "replay": 0.0,
                    "reason": "no_candles",
                    "actual_reason": cyc["actual_reason"],
                }
            )
            continue
        res = replay(cyc, bars, snaps)
        rows.append(
            {
                "profile": cyc["profile"],
                "inst": inst.replace("-USDT-SWAP", ""),
                "id": cyc["short"],
                "actual": fnum(cyc["actual_pnl"]),
                "replay": fnum(res["pnl"]),
                "delta": fnum(res["pnl"] - cyc["actual_pnl"]),
                "reason": res["reason"],
                "actual_reason": cyc["actual_reason"],
                "levels_used": res["level"],
                "raw_fills": cyc["raw_fill_n"],
                "status": cyc["status"],
            }
        )
        print(
            cyc["profile"],
            inst,
            cyc["short"],
            "actual",
            fnum(cyc["actual_pnl"]),
            "replay",
            fnum(res["pnl"]),
            res["reason"],
        )
    save_cache(cache)

    def agg(items: list[dict], key: str) -> float:
        return fnum(sum(D(x[key]) for x in items))

    profiles = ["short", "wave", "pullback"]
    by_profile = {}
    for p in profiles:
        actual_rows = [x for x in rows + skipped if x["profile"] == p]
        traded = [x for x in rows if x["profile"] == p]
        by_profile[p] = {
            "actual": agg(actual_rows, "actual"),
            "replay": agg(traded, "replay"),
            "n_actual": len(actual_rows),
            "n_replayed": len(traded),
            "n_skipped": len([x for x in skipped if x["profile"] == p]),
        }
    reason_counts: dict[str, int] = {}
    for x in rows:
        reason_counts[x["reason"]] = reason_counts.get(x["reason"], 0) + 1
    skip_counts: dict[str, int] = {}
    for x in skipped:
        skip_counts[x["reason"]] = skip_counts.get(x["reason"], 0) + 1
    payload = {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "ledgers": ledgers,
        "summary": {
            "actual": agg(rows + skipped, "actual"),
            "replay": agg(rows, "replay"),
            "n_cycles": len(rows) + len(skipped),
            "n_replayed": len(rows),
            "n_skipped": len(skipped),
        },
        "by_profile": by_profile,
        "exit_reasons": reason_counts,
        "skip_reasons": skip_counts,
        "rows": sorted(rows, key=lambda x: x["delta"]),
        "skipped": skipped,
        "assumptions": [
            " univers 是实际成交过买单的周期，不是全市场重跑涨幅榜。",
            " 开仓价/时间用真实买单；波差最多计入前 4 档，短线/回踩只计第 1 档。",
            " 出场按现行规则：均价回撤 7%、满档后再跌 3.33%、净利 0.50% 后回撤 3.33% 移动止损、短线/回踩 30 分钟时间止损、掉出过滤后前十。",
            " 估算成交额低于 100 万 U 的周期视为不会开仓（回放盈亏记 0）。",
            " 同一策略账本里已经实际强平过的币，后续周期不再开（回放盈亏记 0）。",
            " 不含资金费；账上权益里资金费是另一块。未平仓按最后一根 1m 收盘价盯市。",
        ],
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("wrote", OUT)
    print("actual", payload["summary"]["actual"], "replay", payload["summary"]["replay"])


if __name__ == "__main__":
    main()
