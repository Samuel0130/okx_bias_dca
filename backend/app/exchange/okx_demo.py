from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from app.core.settings import Settings
from app.exchange.base import ExchangeClient
from app.exchange.errors import ORDER_MISSING_CODES, OkxApiError
from app.exchange.signing import (
    assert_demo_rest_base,
    compact_json,
    rest_timestamp,
    set_server_time_offset,
    sign,
)


class OkxDemoClient(ExchangeClient):
    """仅连接 OKX Demo Trading。所有请求强制带 x-simulated-trading: 1。"""

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        if settings.trading_env != "demo":
            raise RuntimeError("第一阶段禁止连接真实交易环境")
        if settings.enable_live_trading:
            raise RuntimeError("禁止实盘")
        if str(settings.okx_simulated_trading) != "1":
            raise RuntimeError("必须设置 OKX_SIMULATED_TRADING=1")
        assert_demo_rest_base(settings.okx_rest_base_url)
        self._settings = settings
        self._client = client
        self._time_offset = timedelta(0)
        self._time_synced = False

    async def _sync_server_time(self) -> None:
        if self._time_synced:
            return
        data = await self._request("GET", "/api/v5/public/time", private=False)
        raw = (data[0] or {}).get("ts") if data else None
        if not raw:
            self._time_synced = True
            return
        server = datetime.fromtimestamp(int(raw) / 1000, timezone.utc)
        self._time_offset = server - datetime.now(timezone.utc)
        set_server_time_offset(self._time_offset)
        self._time_synced = True

    def _headers(self, method: str, request_path: str, body: str = "", private: bool = False) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "x-simulated-trading": "1",
        }
        if private:
            if not self._settings.okx_api_key:
                raise RuntimeError("demo_order 需要模拟盘 API Key")
            timestamp = rest_timestamp(datetime.now(timezone.utc) + self._time_offset)
            headers.update(
                {
                    "OK-ACCESS-KEY": self._settings.okx_api_key,
                    "OK-ACCESS-SIGN": sign(
                        self._settings.okx_api_secret,
                        timestamp,
                        method,
                        request_path,
                        body,
                    ),
                    "OK-ACCESS-TIMESTAMP": timestamp,
                    "OK-ACCESS-PASSPHRASE": self._settings.okx_api_passphrase,
                }
            )
        return headers

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=20.0, trust_env=False)
        return self._client

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        private: bool = False,
    ) -> Any:
        if private:
            await self._sync_server_time()
        query = f"?{urlencode(params)}" if params else ""
        request_path = f"{path}{query}"
        body = compact_json(json_body) if json_body is not None else ""
        url = f"{self._settings.okx_rest_base_url}{request_path}"
        headers = self._headers(method, request_path, body, private=private)
        if private and method.upper() == "POST":
            print(f"OKX POST {path} {body}", flush=True)
        http = await self._http()
        try:
            response = await http.request(
                method,
                url,
                headers=headers,
                content=body.encode() if body else None,
            )
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"OKX 请求超时 {method} {path}") from exc
        payload = response.json()
        code = str(payload.get("code"))
        if code != "0":
            raise OkxApiError(code=code, msg=str(payload.get("msg") or ""), payload=payload)
        return payload.get("data") or []

    async def get_instruments(self, inst_type: str) -> list[dict[str, Any]]:
        return await self._request("GET", "/api/v5/public/instruments", params={"instType": inst_type})

    async def get_tickers(self, inst_type: str) -> list[dict[str, Any]]:
        return await self._request("GET", "/api/v5/market/tickers", params={"instType": inst_type})

    async def get_candles(self, inst_id: str, bar: str, limit: int = 2) -> list[list[str]]:
        return await self._request(
            "GET",
            "/api/v5/market/candles",
            params={"instId": inst_id, "bar": bar, "limit": str(limit)},
        )

    async def get_mark_prices(self, inst_type: str) -> list[dict[str, Any]]:
        return await self._request("GET", "/api/v5/public/mark-price", params={"instType": inst_type})

    async def get_account_config(self) -> dict[str, Any]:
        data = await self._request("GET", "/api/v5/account/config", private=True)
        return data[0] if data else {}

    async def set_position_mode(self, pos_mode: str) -> list[dict[str, Any]]:
        return await self._request(
            "POST",
            "/api/v5/account/set-position-mode",
            json_body={"posMode": pos_mode},
            private=True,
        )

    async def set_leverage(
        self,
        inst_id: str,
        lever: str,
        mgn_mode: str,
        pos_side: str | None,
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {"instId": inst_id, "lever": lever, "mgnMode": mgn_mode}
        if pos_side:
            body["posSide"] = pos_side
        return await self._request("POST", "/api/v5/account/set-leverage", json_body=body, private=True)

    async def get_leverage_info(self, inst_id: str, mgn_mode: str) -> list[dict[str, Any]]:
        return await self._request(
            "GET",
            "/api/v5/account/leverage-info",
            params={"instId": inst_id, "mgnMode": mgn_mode},
            private=True,
        )

    async def place_order(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        return await self._request("POST", "/api/v5/trade/order", json_body=body, private=True)

    async def cancel_order(
        self,
        inst_id: str,
        *,
        ord_id: str | None = None,
        cl_ord_id: str | None = None,
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {"instId": inst_id}
        if ord_id:
            body["ordId"] = ord_id
        if cl_ord_id:
            body["clOrdId"] = cl_ord_id
        return await self._request("POST", "/api/v5/trade/cancel-order", json_body=body, private=True)

    async def close_position(
        self,
        inst_id: str,
        mgn_mode: str,
        pos_side: str | None = None,
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {"instId": inst_id, "mgnMode": mgn_mode}
        if pos_side:
            body["posSide"] = pos_side
        return await self._request(
            "POST",
            "/api/v5/trade/close-position",
            json_body=body,
            private=True,
        )

    async def get_order(
        self,
        inst_id: str,
        *,
        ord_id: str | None = None,
        cl_ord_id: str | None = None,
    ) -> dict[str, Any] | None:
        params: dict[str, Any] = {"instId": inst_id}
        if ord_id:
            params["ordId"] = ord_id
        if cl_ord_id:
            params["clOrdId"] = cl_ord_id
        try:
            data = await self._request("GET", "/api/v5/trade/order", params=params, private=True)
        except OkxApiError as exc:
            if exc.code in ORDER_MISSING_CODES:
                return None
            raise
        return data[0] if data else None

    async def get_pending_orders(self, inst_type: str = "SWAP") -> list[dict[str, Any]]:
        return await self._request(
            "GET",
            "/api/v5/trade/orders-pending",
            params={"instType": inst_type},
            private=True,
        )

    async def get_positions(self, inst_type: str = "SWAP") -> list[dict[str, Any]]:
        return await self._request(
            "GET",
            "/api/v5/account/positions",
            params={"instType": inst_type},
            private=True,
        )

    async def get_fills(self, inst_type: str = "SWAP") -> list[dict[str, Any]]:
        return await self._request(
            "GET",
            "/api/v5/trade/fills",
            params={"instType": inst_type},
            private=True,
        )

    async def get_fills_history(
        self,
        inst_type: str = "SWAP",
        *,
        inst_id: str | None = None,
        after: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"instType": inst_type, "limit": str(limit)}
        if inst_id:
            params["instId"] = inst_id
        if after:
            params["after"] = after
        return await self._request(
            "GET",
            "/api/v5/trade/fills-history",
            params=params,
            private=True,
        )

    async def get_bills(
        self,
        inst_type: str = "SWAP",
        bill_type: str | None = None,
        after: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"instType": inst_type, "limit": str(limit)}
        if bill_type:
            params["type"] = str(bill_type)
        if after:
            params["after"] = after
        return await self._request("GET", "/api/v5/account/bills", params=params, private=True)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
