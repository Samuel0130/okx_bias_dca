"""Flatten exchange positions for deploy gate, then sync close fills into ledger."""
from __future__ import annotations

import base64
from pathlib import Path

import paramiko

ROOT = Path(__file__).resolve().parents[2]

PY = r"""
import asyncio
import json
from decimal import Decimal

from app.core.db import get_session_factory
from app.core.settings import get_settings
from app.exchange.okx_demo import OkxDemoClient
from app.execution.fill_sync import ingest_fill


async def main() -> None:
    client = OkxDemoClient(get_settings())
    pending = await client.get_pending_orders("SWAP")
    print("pending_before", len(pending))
    closed_insts: list[str] = []
    for row in pending:
        inst = row.get("instId")
        await client.cancel_order(inst, ord_id=row.get("ordId"), cl_ord_id=row.get("clOrdId"))
        print("canceled", inst, row.get("clOrdId"))

    positions = await client.get_positions("SWAP")
    for row in positions:
        pos = Decimal(str(row.get("pos") or "0"))
        if abs(pos) <= 0:
            continue
        inst = row.get("instId")
        mgn = row.get("mgnMode") or "isolated"
        side = row.get("posSide")
        print("closing", inst, side, pos, row.get("avgPx"))
        await client.close_position(inst, mgn, side)
        if inst:
            closed_insts.append(str(inst))

    # 等待撮合落账后把平仓成交写入本地账本
    await asyncio.sleep(1.5)
    factory = get_session_factory()
    booked = 0
    async with factory() as session:
        fills = await client.get_fills("SWAP")
        wanted = set(closed_insts)
        for item in fills:
            if wanted and str(item.get("instId") or "") not in wanted:
                continue
            before = await ingest_fill(session, item)
            if before is not None and before.order_id is not None:
                booked += 1
        await session.commit()
    print("fills_booked", booked)

    pending = await client.get_pending_orders("SWAP")
    positions = await client.get_positions("SWAP")
    active = [r for r in positions if abs(Decimal(str(r.get("pos") or "0"))) > 0]
    print(json.dumps({"pendingOrders": len(pending), "activePositions": len(active), "fillsBooked": booked}))


asyncio.run(main())
"""


def main() -> None:
    env = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    password = env["SSH_PASSWORD"]
    b64 = base64.b64encode(PY.encode()).decode()
    remote = (
        f"PASS={password!r}; "
        f"echo \"$PASS\" | sudo -S -p '' bash -lc "
        f"'docker exec public-backend-1 sh -c \"echo {b64} | base64 -d > /tmp/flat.py && python /tmp/flat.py\"'"
    )
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        hostname=env.get("SSH_HOST") or "129.80.68.121",
        username=env.get("SSH_USER") or "samuel",
        password=password,
        timeout=20,
    )
    _i, out, err = client.exec_command(remote, timeout=120)
    print(out.read().decode("utf-8", "replace").replace(password, "***"))
    et = err.read().decode("utf-8", "replace").replace(password, "***")
    if et.strip():
        print("STDERR:", et[-2000:])
    client.close()


if __name__ == "__main__":
    main()
