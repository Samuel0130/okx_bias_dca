"""一次性扫描涨幅榜（公共行情，不提交订单）。"""

import asyncio

from app.scripts_scan_once import main

if __name__ == "__main__":
    asyncio.run(main())
