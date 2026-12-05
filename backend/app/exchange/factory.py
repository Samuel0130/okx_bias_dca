from __future__ import annotations

from app.core.settings import Settings
from app.exchange.base import ExchangeClient
from app.exchange.gate import GateFuturesClient


def make_exchange_client(settings: Settings) -> ExchangeClient:
    return GateFuturesClient(settings)
