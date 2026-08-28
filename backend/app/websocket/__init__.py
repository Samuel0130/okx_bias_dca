"""WebSocket 连接管理。模拟盘地址必须使用 wspap.okx.com。

- private：成交/订单/仓位（登录闸门）
- public：tickers + mark-price（浮动盈亏与止盈止损盯价）
"""

from app.websocket.private import OkxPrivateWS
from app.websocket.public import MarketPriceBook, OkxPublicWS

__all__ = ["OkxPrivateWS", "OkxPublicWS", "MarketPriceBook"]
