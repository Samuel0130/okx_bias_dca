"""把模拟盘的交易状态清空，让三个账本从初始权益重新开始。

用在交易所侧已经手工平完仓、而本地还残留未平周期的时候：那些周期会让 worker
每轮都去平一个不存在的仓（sCode 51169），每次失败都写一条事件，最终把
strategy_events 撑到百万行并拖垮价格轮询。

保留 ranking_snapshots / ranking_items（市场快照，不是交易状态）和 control_state。
运行前请先停掉 worker，否则它会边清边写。
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

DB = Path(r"C:/Users/jinto/Desktop/okx_dca/data/okx_dca.sqlite")

# 交易状态表，按依赖顺序删（fills 依赖 orders，orders 依赖 cycles）
WIPE = [
    "strategy_events",
    "fills",
    "orders",
    "wave_levels",
    "strategy_cycles",
    "equity_snapshots",
    "position_snapshots",
    "account_snapshots",
    "account_bills",
    "positions",
    "instrument_guards",
    "reconciliation_runs",
    "system_events",
]


def main() -> None:
    parser = argparse.ArgumentParser(description="清空模拟盘交易状态并重置账本")
    parser.add_argument("--yes", action="store_true", help="确认执行")
    parser.add_argument("--no-backup", action="store_true", help="跳过备份")
    args = parser.parse_args()

    if not DB.exists():
        sys.exit(f"找不到数据库 {DB}")

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    print("=== 当前状态 ===")
    for row in conn.execute(
        "select status, count(*) n from strategy_cycles where status != 'CLOSED' group by status"
    ):
        print(f"  未平周期 {row['status']}={row['n']}")
    for table in WIPE:
        try:
            n = conn.execute(f"select count(*) from {table}").fetchone()[0]
        except sqlite3.OperationalError:
            continue
        if n:
            print(f"  {table:<22}{n:>10,} 行")
    print(f"  库大小 {DB.stat().st_size / 1024 / 1024:.1f} MB")

    if not args.yes:
        conn.close()
        print("\n未加 --yes，只做预览，什么都没改。")
        return

    if not args.no_backup:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = DB.with_name(f"okx_dca.backup-{stamp}.sqlite")
        conn.close()
        shutil.copy2(DB, backup)
        print(f"\n已备份到 {backup.name}（{backup.stat().st_size / 1024 / 1024:.1f} MB）")
        conn = sqlite3.connect(DB)
        conn.row_factory = sqlite3.Row

    print("\n=== 清空 ===")
    for table in WIPE:
        try:
            cur = conn.execute(f"delete from {table}")
        except sqlite3.OperationalError as exc:
            print(f"  {table}: 跳过（{exc}）")
            continue
        if cur.rowcount:
            print(f"  {table:<22}删除 {cur.rowcount:,} 行")

    conn.execute(
        """
        update strategy_ledgers set
            current_equity = initial_equity,
            available_equity = initial_equity,
            peak_equity = initial_equity,
            used_margin = 0,
            position_notional = 0,
            realized_pnl = 0,
            unrealized_pnl = 0,
            total_fee = 0,
            total_funding = 0,
            max_drawdown = 0,
            total_liquidation_fee = 0,
            liquidated_inst_ids = '[]'
        """
    )
    conn.commit()
    print("\n=== 账本已重置 ===")
    for row in conn.execute("select name, initial_equity, current_equity from strategy_ledgers"):
        print(f"  {row['name']:<10} 初始={row['initial_equity']} 当前={row['current_equity']}")

    try:
        conn.execute("vacuum")
        print("\n已 VACUUM 回收空间")
    except sqlite3.OperationalError as exc:
        print(f"\nVACUUM 跳过（{exc}）：有别的进程连着库，空间稍后回收即可")
    conn.close()
    print(f"库大小 {DB.stat().st_size / 1024 / 1024:.1f} MB")


if __name__ == "__main__":
    main()
