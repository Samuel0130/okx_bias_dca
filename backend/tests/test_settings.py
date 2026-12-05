import pytest
from pydantic import ValidationError

from app.core.settings import Settings


def test_settings_accept_live(monkeypatch):
    monkeypatch.setenv("TRADING_ENV", "live")
    monkeypatch.setenv("ENABLE_LIVE_TRADING", "true")
    monkeypatch.setenv("GATE_REST_BASE_URL", "https://api.gateio.ws")
    monkeypatch.setenv("GATE_WS_URL", "wss://fx-ws.gateio.ws/v4/ws/usdt")
    settings = Settings()
    assert settings.trading_env == "live"
    assert settings.enable_live_trading is True
    assert settings.venue_label == "Gate 实盘"


def test_settings_reject_live_without_flag(monkeypatch):
    monkeypatch.setenv("TRADING_ENV", "live")
    monkeypatch.setenv("ENABLE_LIVE_TRADING", "false")
    monkeypatch.setenv("GATE_REST_BASE_URL", "https://api.gateio.ws")
    monkeypatch.setenv("GATE_WS_URL", "wss://fx-ws.gateio.ws/v4/ws/usdt")
    with pytest.raises((RuntimeError, ValidationError)):
        Settings()


def test_settings_reject_live_with_testnet_ws(monkeypatch):
    monkeypatch.setenv("TRADING_ENV", "live")
    monkeypatch.setenv("ENABLE_LIVE_TRADING", "true")
    monkeypatch.setenv("GATE_REST_BASE_URL", "https://api.gateio.ws")
    monkeypatch.setenv("GATE_WS_URL", "wss://ws-testnet.gateapi.io/v4/ws/usdt")
    with pytest.raises((RuntimeError, ValidationError)):
        Settings()


def test_settings_reject_demo_with_live_flag(monkeypatch):
    monkeypatch.setenv("TRADING_ENV", "demo")
    monkeypatch.setenv("ENABLE_LIVE_TRADING", "true")
    monkeypatch.setenv("GATE_REST_BASE_URL", "https://api-testnet.gateapi.io")
    monkeypatch.setenv("GATE_WS_URL", "wss://ws-testnet.gateapi.io/v4/ws/usdt")
    with pytest.raises((RuntimeError, ValidationError)):
        Settings()
