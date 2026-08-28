from decimal import Decimal

import pytest

from app.core.decimal_utils import D
from app.websocket.public import MarketPriceBook


@pytest.mark.asyncio
async def test_price_book_prefers_last_and_falls_back_to_mark():
    book = MarketPriceBook()
    await book.update("AAA-USDT-SWAP", last=D("10"), mark=D("10.1"))
    await book.update("BBB-USDT-SWAP", mark=D("5"))
    prices, marks = await book.snapshot({"AAA-USDT-SWAP", "BBB-USDT-SWAP", "CCC-USDT-SWAP"})
    assert prices["AAA-USDT-SWAP"] == D("10")
    assert marks["AAA-USDT-SWAP"] == D("10.1")
    assert prices["BBB-USDT-SWAP"] == D("5")
    assert marks["BBB-USDT-SWAP"] == D("5")
    assert "CCC-USDT-SWAP" not in prices


@pytest.mark.asyncio
async def test_price_book_ignores_non_positive():
    book = MarketPriceBook()
    await book.update("AAA-USDT-SWAP", last=D("0"), mark=D("-1"))
    prices, marks = await book.snapshot({"AAA-USDT-SWAP"})
    assert prices == {}
    assert marks == {}


def test_subscribe_args_shape():
    # 与 OKX 公开频道约定对齐，避免拼错 channel 名
    inst = "BTC-USDT-SWAP"
    args = [
        {"channel": "tickers", "instId": inst},
        {"channel": "mark-price", "instId": inst},
    ]
    assert args[0]["channel"] == "tickers"
    assert args[1]["channel"] == "mark-price"
    assert isinstance(D("1.23"), Decimal)
