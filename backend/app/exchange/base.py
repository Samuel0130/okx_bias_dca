from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class ExchangeClient(ABC):
    """交易所接口。策略层禁止直接发 HTTP。"""

    @abstractmethod
    async def get_instruments(self, inst_type: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    async def get_tickers(self, inst_type: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    async def get_candles(self, inst_id: str, bar: str, limit: int = 2) -> list[list[str]]:
        raise NotImplementedError

    async def get_mark_prices(self, inst_type: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def get_account_config(self) -> dict[str, Any]:
        raise NotImplementedError

    async def set_position_mode(self, pos_mode: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def set_leverage(
        self,
        inst_id: str,
        lever: str,
        mgn_mode: str,
        pos_side: str | None,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def get_leverage_info(self, inst_id: str, mgn_mode: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def place_order(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def cancel_order(
        self,
        inst_id: str,
        *,
        ord_id: str | None = None,
        cl_ord_id: str | None = None,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def get_order(
        self,
        inst_id: str,
        *,
        ord_id: str | None = None,
        cl_ord_id: str | None = None,
    ) -> dict[str, Any] | None:
        raise NotImplementedError

    async def close_position(
        self,
        inst_id: str,
        mgn_mode: str,
        pos_side: str | None = None,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError
        raise NotImplementedError

    async def get_positions(self, inst_type: str = "SWAP") -> list[dict[str, Any]]:
        raise NotImplementedError

    async def get_fills(self, inst_type: str = "SWAP") -> list[dict[str, Any]]:
        raise NotImplementedError

    async def get_fills_history(
        self,
        inst_type: str = "SWAP",
        *,
        inst_id: str | None = None,
        after: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return []

    async def get_bills(
        self,
        inst_type: str = "SWAP",
        bill_type: str | None = None,
        after: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return []

    async def close(self) -> None:
        return None
