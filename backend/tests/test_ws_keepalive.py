from app.websocket.gate_protocol import is_pong, is_server_ping, subscribe_error


def test_ping_pong_channels():
    assert is_server_ping({"channel": "futures.ping"})
    assert is_pong({"channel": "futures.pong"})
    assert not is_server_ping({"channel": "futures.tickers"})
    assert not is_pong({"channel": "futures.orders"})


def test_subscribe_error_detects_gate_error_object():
    msg = {"event": "subscribe", "error": {"code": 1, "message": "bad"}}
    assert subscribe_error(msg)
    assert subscribe_error({"event": "subscribe", "result": {"status": "success"}}) is None
