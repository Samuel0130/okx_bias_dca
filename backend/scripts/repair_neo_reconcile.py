"""把 9:07 NEO 对账虚减改回交易所强平成交盈亏，并修正权益曲线。"""
from __future__ import annotations

import sqlite3
from decimal import Decimal

DB = r"C:/Users/jinto/Desktop/okx_dca/data/okx_dca.sqlite"
CUT = "2026-08-22 01:07:19"
FILL_PNL = Decimal("-79.61228377880617")


def D(x) -> Decimal:
    return Decimal(str(x or "0"))


def main() -> None:
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    rows = list(
        con.execute(
            """
            select sc.id, sc.ledger_id, sl.name, sc.realized_pnl
            from strategy_cycles sc
            join strategy_ledgers sl on sl.id = sc.ledger_id
            where sc.inst_id='NEO-USDT-SWAP'
              and sc.close_reason='reconcile_qty'
              and sc.closed_at like '2026-08-22 01:07:19%'
            order by sl.name, sc.started_at
            """
        )
    )
    if not rows:
        print("没有需要修正的 NEO 对账周期")
        return
    weights: dict[str, Decimal] = {}
    for row in rows:
        filled = con.execute(
            "select coalesce(sum(filled_sz),0) as q from orders where cycle_id=? and action='OPEN'",
            (row["id"],),
        ).fetchone()["q"]
        weights[row["id"]] = D(filled)
    total_w = sum(weights.values(), Decimal("0"))
    if total_w <= 0:
        raise SystemExit("找不到开仓张数")
    print("weights", {k: str(v) for k, v in weights.items()}, "pnl", FILL_PNL)

    ledger_delta: dict[str, Decimal] = {}
    for row in rows:
        old = D(row["realized_pnl"])
        new = FILL_PNL * weights[row["id"]] / total_w
        delta = new - old
        ledger_delta[row["ledger_id"]] = ledger_delta.get(row["ledger_id"], Decimal("0")) + delta
        con.execute(
            """
            update strategy_cycles
            set realized_pnl=?, close_reason='exchange_forced_close'
            where id=?
            """,
            (str(new), row["id"]),
        )
        print(row["name"], old, "->", new)

    for ledger_id, delta in ledger_delta.items():
        led = con.execute(
            "select name, realized_pnl, current_equity, initial_equity, unrealized_pnl, total_fee, total_funding, total_liquidation_fee, peak_equity from strategy_ledgers where id=?",
            (ledger_id,),
        ).fetchone()
        realized = D(led["realized_pnl"]) + delta
        liq = D(led["total_liquidation_fee"])
        equity = (
            D(led["initial_equity"])
            + realized
            + D(led["unrealized_pnl"])
            - D(led["total_fee"])
            - liq
            + D(led["total_funding"])
        )
        con.execute(
            "update strategy_ledgers set realized_pnl=?, current_equity=?, available_equity=? where id=?",
            (str(realized), str(equity), str(equity), ledger_id),
        )
        n = con.execute(
            "update equity_snapshots set equity = equity + ? where ledger_id=? and captured_at>=?",
            (str(delta), ledger_id, CUT),
        ).rowcount
        print(led["name"], "ledger +", delta, "snapshots", n, "equity", equity)

    con.commit()
    con.close()
    print("已写入", DB)


if __name__ == "__main__":
    main()
