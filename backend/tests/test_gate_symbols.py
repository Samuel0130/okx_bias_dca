from types import SimpleNamespace

from app.core.decimal_utils import D
from app.exchange.errors import OkxApiError
from app.exchange.gate import GateFuturesClient, _candles_to_okx, _order_to_okx, _positive_s
from app.exchange.gate_sign import rest_sign
from app.exchange.symbols import from_gate_contract, from_gate_text, gate_client_text, to_gate_contract
from app.strategy.engine import _spec_from_instrument


def _gate() -> GateFuturesClient:
    return GateFuturesClient(SimpleNamespace(gate_rest_base_url="https://api.gateio.ws", gate_api_key="", gate_api_secret=""))


def test_inst_id_roundtrip():
    assert to_gate_contract("SOL-USDT-SWAP") == "SOL_USDT"
    assert from_gate_contract("SOL_USDT") == "SOL-USDT-SWAP"
    assert to_gate_contract("PEPE-USDT-SWAP") == "PEPE_USDT"


def test_client_text_prefix():
    assert gate_client_text("WDCA00B77AL01OPEN01") == "t-WDCA00B77AL01OPEN01"
    assert from_gate_text("t-WDCA00B77AL01OPEN01") == "WDCA00B77AL01OPEN01"


def test_rest_sign_stable():
    ts, sig = rest_sign("secret", "POST", "/api/v4/futures/usdt/orders", "", "{}", timestamp="1700000000")
    assert ts == "1700000000"
    assert len(sig) == 128


def test_zero_order_size_min_is_not_a_step():
    assert _positive_s(0, "1") == "1"
    assert _positive_s("0", "1") == "1"
    assert _positive_s("0.01", "1") == "0.01"


def test_spec_coerces_zero_lot_and_tick():
    spec = _spec_from_instrument(
        {
            "instId": "SOL-USDT-SWAP",
            "ctVal": "1",
            "lotSz": "0",
            "minSz": "0",
            "tickSz": "0",
            "ctType": "linear",
        }
    )
    assert spec.lot_sz == D("1")
    assert spec.min_sz == D("1")
    assert spec.tick_sz == D("0.0001")


def test_close_order_payload_has_reduce_only_without_auto_size():
    payload = _gate()._place_payload(
        {
            "instId": "SOL-USDT-SWAP",
            "side": "sell",
            "posSide": "long",
            "ordType": "market",
            "sz": "2",
            "clOrdId": "WDCA1AF322TPCLOSE01",
        }
    )
    assert payload["size"] == -2
    assert payload["reduce_only"] is True
    assert "auto_size" not in payload
    assert payload["text"] == "t-WDCA1AF322TPCLOSE01"


def test_open_order_payload_omits_reduce_only():
    payload = _gate()._place_payload(
        {
            "instId": "SOL-USDT-SWAP",
            "side": "buy",
            "posSide": "long",
            "ordType": "market",
            "sz": "1",
            "clOrdId": "WDCA1AF322L01OPEN01",
        }
    )
    assert payload["size"] == 1
    assert "reduce_only" not in payload
    assert "auto_size" not in payload


def test_gate_candles_newest_first_and_unclosed_unconfirmed():
    rows = [
        {"t": 1000, "o": "1", "h": "1", "l": "1", "c": "1", "v": "1", "sum": "1"},
        {"t": 2000, "o": "2", "h": "2", "l": "2", "c": "2", "v": "1", "sum": "1"},
        {"t": 3000, "o": "3", "h": "3", "l": "3", "c": "3", "v": "1", "sum": "1"},
    ]
    out = _candles_to_okx(rows, "1m", now_ms=3000 * 1000 + 10_000)
    assert [int(row[0]) for row in out] == [3_000_000, 2_000_000, 1_000_000]
    assert out[0][8] == "0"
    assert out[1][8] == "1"
    assert out[2][8] == "1"


def test_reduce_only_short_close_maps_acc_fill_and_pos_side():
    mapped = _order_to_okx(
        {
            "id": "1",
            "text": "t-WDCAC3613CTPCLOSE01",
            "contract": "ZEC_USDT",
            "size": 6,
            "left": 0,
            "status": "finished",
            "finish_as": "ioc",
            "fill_price": "866.6",
            "is_reduce_only": True,
            "leverage": "0",
        },
        "ZEC-USDT-SWAP",
    )
    assert mapped["state"] == "filled"
    assert mapped["accFillSz"] == "6"
    assert mapped["avgPx"] == "866.6"
    assert mapped["side"] == "buy"
    assert mapped["posSide"] == "short"


def test_invalid_argument_auto_size_is_not_retryable():
    exc = OkxApiError(
        code="INVALID_ARGUMENT",
        msg="auto_size must come with size=0&reduce_only=true&close=false",
        payload={"label": "INVALID_ARGUMENT"},
    )
    assert exc.retryable is False
