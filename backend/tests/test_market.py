from app.core.decimal_utils import D
from app.market.service import parse_ticker


def test_parse_ticker_uses_open24h():
    ticker = {
        "instId": "BTC-USDT-SWAP",
        "last": "110",
        "open24h": "100",
        "vol24h": "10",
        "volCcy24h": "1",
        "ts": "1",
        "instType": "SWAP",
    }
    inst = {"state": "live", "settleCcy": "USDT", "instType": "SWAP"}
    parsed = parse_ticker(ticker, inst)
    assert parsed is not None
    assert parsed.change_24h == D("10")


def test_parse_ticker_skips_invalid():
    assert parse_ticker({"instId": "X", "last": "0", "open24h": "1"}, {"state": "live"}) is None
