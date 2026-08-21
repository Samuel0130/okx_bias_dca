import pytest
from pydantic import ValidationError

from app.core.settings import Settings


def test_settings_reject_live_env(monkeypatch):
    monkeypatch.setenv("TRADING_ENV", "live")
    with pytest.raises((RuntimeError, ValidationError)):
        Settings()


def test_settings_reject_live_ws(monkeypatch):
    monkeypatch.setenv("TRADING_ENV", "demo")
    monkeypatch.setenv("OKX_SIMULATED_TRADING", "1")
    monkeypatch.setenv("ENABLE_LIVE_TRADING", "false")
    monkeypatch.setenv("OKX_WS_PUBLIC_URL", "wss://ws.okx.com:8443/ws/v5/public")
    with pytest.raises((RuntimeError, ValidationError)):
        Settings()
