"""市价全平模拟盘仓位并撤销挂单。只打 x-simulated-trading。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.settings import get_settings
from app.exchange.factory import make_exchange_client


async def main() -> None:
    settings = get_settings()
    client = make_exchange_client(settings)
    try:
        pending = await client.get_pending_orders("SWAP")
        print(f"挂单 {len(pending)} 笔")
        for row in pending:
            inst = row.get("instId") or ""
            ord_id = row.get("ordId")
            print(f"  撤 {inst} {ord_id} {row.get('side')} {row.get('sz')}")
            try:
                await client.cancel_order(inst, ord_id=ord_id)
            except Exception as exc:
                print(f"    撤单失败 {exc}")

        positions = await client.get_positions("SWAP")
        live = [p for p in positions if abs(float(p.get("pos") or 0)) > 0]
        print(f"持仓 {len(live)} 个")
        for pos in live:
            inst = pos.get("instId") or ""
            side = pos.get("posSide") or "long"
            mgn = pos.get("mgnMode") or "isolated"
            qty = pos.get("pos")
            print(f"  平 {inst} {side} {qty}")
            try:
                await client._request(
                    "POST",
                    "/api/v5/trade/close-position",
                    json_body={"instId": inst, "mgnMode": mgn, "posSide": side},
                    private=True,
                )
            except Exception as exc:
                print(f"    平仓失败 {exc}")

        leftover = [
            p
            for p in await client.get_positions("SWAP")
            if abs(float(p.get("pos") or 0)) > 0
        ]
        still_pending = await client.get_pending_orders("SWAP")
        if leftover:
            print("仍有仓位:")
            for p in leftover:
                print(f"  {p.get('instId')} {p.get('posSide')} {p.get('pos')}")
            raise SystemExit(1)
        print(f"仓位已清空，剩余挂单 {len(still_pending)}")
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
