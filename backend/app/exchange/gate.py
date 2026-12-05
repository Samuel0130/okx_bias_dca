from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlencode

import httpx

from app.core.settings import Settings
from app.exchange.base import ExchangeClient
from app.exchange.errors import ORDER_MISSING_CODES, OkxApiError
from app.exchange.gate_sign import assert_allowed_rest_base, compact_json, rest_sign
from app.exchange.symbols import from_gate_contract, from_gate_text, gate_client_text, to_gate_contract

_BAR = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "1H": "1h",
    "1h": "1h",
    "2H": "2h",
    "2h": "2h",
    "4H": "4h",
    "4h": "4h",
    "1D": "1d",
    "1d": "1d",
}
_BAR_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}


def _s(value: Any, default: str = "0") -> str:
    if value is None or value == "":
        return default
    return str(value)


def _candles_to_okx(rows: list[dict[str, Any]] | None, interval: str, *, now_ms: int | None = None) -> list[list[str]]:
    """Gate 返回旧→新且每根都像已收盘。OKX 形状是新→旧，未走完的 K 标记 confirm=0。"""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    interval_ms = _BAR_MS.get(interval, _BAR_MS["2h"])
    candles: list[list[str]] = []
    for row in rows or []:
        ts = int(row.get("t") or 0) * 1000
        vol = _s(row.get("v") or row.get("sum"))
        confirm = "0" if ts + interval_ms > now else "1"
        candles.append(
            [
                str(ts),
                _s(row.get("o")),
                _s(row.get("h")),
                _s(row.get("l")),
                _s(row.get("c")),
                vol,
                vol,
                _s(row.get("sum"), vol),
                confirm,
            ]
        )
    candles.sort(key=lambda item: int(item[0]), reverse=True)
    return candles


def _positive_s(value: Any, default: str) -> str:
    text = _s(value, default)
    try:
        if float(text) > 0:
            return text
    except (TypeError, ValueError):
        pass
    return default


class GateFuturesClient(ExchangeClient):
    """Gate USDT 永续。对外仍返回 OKX 形状字段，策略层不用改。"""

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        assert_allowed_rest_base(settings.gate_rest_base_url)
        self._settings = settings
        self._client = client
        self._dual_mode: bool | None = None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=20.0, trust_env=False)
        return self._client

    def _headers(self, method: str, path: str, query: str = "", body: str = "", private: bool = False) -> dict[str, str]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if not private:
            return headers
        if not self._settings.gate_api_key:
            raise RuntimeError("demo_order 需要 Gate 测试网 API Key")
        ts, signature = rest_sign(self._settings.gate_api_secret, method, path, query, body)
        headers.update(
            {
                "KEY": self._settings.gate_api_key,
                "Timestamp": ts,
                "SIGN": signature,
            }
        )
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        private: bool = False,
    ) -> Any:
        query = urlencode(params or {})
        body = compact_json(json_body) if json_body is not None else ""
        url = f"{self._settings.gate_rest_base_url}{path}"
        if query:
            url = f"{url}?{query}"
        headers = self._headers(method, path, query, body, private=private)
        if private and method.upper() == "POST":
            print(f"GATE POST {path}{'?' + query if query else ''} {body}", flush=True)
        http = await self._http()
        try:
            response = await http.request(
                method,
                url,
                headers=headers,
                content=body.encode() if body else None,
            )
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"Gate 请求超时 {method} {path}") from exc
        if response.status_code >= 400:
            payload: dict[str, Any]
            try:
                payload = response.json()
            except Exception:
                payload = {"label": str(response.status_code), "message": response.text[:300]}
            label = str(payload.get("label") or response.status_code)
            msg = str(payload.get("message") or payload.get("detail") or "")
            if label in {"ORDER_NOT_FOUND", "ORDER_NOT_OWNED"}:
                raise OkxApiError(code=next(iter(ORDER_MISSING_CODES)), msg=msg, payload=payload)
            raise OkxApiError(code=label, msg=msg, payload=payload)
        if not response.content:
            return []
        return response.json()

    async def get_instruments(self, inst_type: str) -> list[dict[str, Any]]:
        rows = await self._request("GET", "/api/v4/futures/usdt/contracts")
        out = []
        for row in rows or []:
            name = str(row.get("name") or "")
            inst_id = from_gate_contract(name)
            in_delisting = bool(row.get("in_delisting"))
            out.append(
                {
                    "instId": inst_id,
                    "instType": "SWAP",
                    "settleCcy": "USDT",
                    "state": "live" if not in_delisting else "suspend",
                    # enable_decimal 合约 order_size_min 经常是 0，不能当 lot 步进。
                    "lotSz": _positive_s(row.get("order_size_min"), "1"),
                    "minSz": _positive_s(row.get("order_size_min"), "1"),
                    "tickSz": _positive_s(row.get("order_price_round"), "0.0001"),
                    "ctVal": _positive_s(row.get("quanto_multiplier"), "1"),
                    "ctMult": "1",
                    "ctType": "linear",
                    "lever": _s(row.get("leverage_max"), "10"),
                    "openType": "isolated_cross",
                }
            )
        return out

    async def get_tickers(self, inst_type: str) -> list[dict[str, Any]]:
        rows = await self._request("GET", "/api/v4/futures/usdt/tickers")
        out = []
        for row in rows or []:
            last = _s(row.get("last"))
            change_pct = float(row.get("change_percentage") or 0)
            open_24h = last
            try:
                last_n = float(last)
                if last_n and change_pct != -100:
                    open_24h = str(last_n / (1 + change_pct / 100.0))
            except (TypeError, ValueError, ZeroDivisionError):
                open_24h = last
            out.append(
                {
                    "instId": from_gate_contract(str(row.get("contract") or "")),
                    "instType": "SWAP",
                    "last": last,
                    "open24h": open_24h,
                    "high24h": _s(row.get("high_24h")),
                    "low24h": _s(row.get("low_24h")),
                    "vol24h": _s(row.get("volume_24h")),
                    "volCcy24h": _s(row.get("volume_24h_settle") or row.get("volume_24h_quote")),
                    "ts": str(int(float(row.get("time") or 0) * 1000) if row.get("time") else "0"),
                    "markPx": _s(row.get("mark_price")),
                }
            )
        return out

    async def get_candles(self, inst_id: str, bar: str, limit: int = 2) -> list[list[str]]:
        interval = _BAR.get(bar, bar.lower())
        rows = await self._request(
            "GET",
            "/api/v4/futures/usdt/candlesticks",
            params={"contract": to_gate_contract(inst_id), "interval": interval, "limit": str(limit)},
        )
        return _candles_to_okx(rows, interval)

    async def get_mark_prices(self, inst_type: str) -> list[dict[str, Any]]:
        tickers = await self.get_tickers(inst_type)
        return [{"instId": row["instId"], "markPx": row.get("markPx") or row.get("last")} for row in tickers]

    async def get_account_config(self) -> dict[str, Any]:
        try:
            acc = await self._request("GET", "/api/v4/futures/usdt/accounts", private=True)
            enabled = bool((acc or {}).get("in_dual_mode")) if isinstance(acc, dict) else False
        except OkxApiError:
            enabled = False
        self._dual_mode = enabled
        return {"posMode": "long_short_mode" if enabled else "net_mode"}

    async def set_position_mode(self, pos_mode: str) -> list[dict[str, Any]]:
        dual = pos_mode == "long_short_mode"
        acc = await self._request(
            "POST",
            "/api/v4/futures/usdt/dual_mode",
            params={"dual_mode": "true" if dual else "false"},
            private=True,
        )
        enabled = bool((acc or {}).get("in_dual_mode")) if isinstance(acc, dict) else dual
        self._dual_mode = enabled
        return [{"posMode": "long_short_mode" if enabled else "net_mode"}]

    async def set_leverage(
        self,
        inst_id: str,
        lever: str,
        mgn_mode: str,
        pos_side: str | None,
    ) -> list[dict[str, Any]]:
        contract = to_gate_contract(inst_id)
        # Gate 杠杆接口吃 query，不吃 JSON body。全仓 leverage=0，实际倍数走 cross_leverage_limit。
        if (mgn_mode or "isolated").lower() == "cross":
            params = {"leverage": "0", "cross_leverage_limit": str(lever)}
        else:
            params = {"leverage": str(lever)}
        path = f"/api/v4/futures/usdt/positions/{contract}/leverage"
        await self._request("POST", path, params=params, private=True)
        return [{"instId": inst_id, "lever": lever, "mgnMode": mgn_mode}]

    async def get_leverage_info(self, inst_id: str, mgn_mode: str) -> list[dict[str, Any]]:
        contract = to_gate_contract(inst_id)
        row = await self._request("GET", f"/api/v4/futures/usdt/positions/{contract}", private=True)
        if isinstance(row, list):
            row = row[0] if row else {}
        raw_lever = row.get("leverage")
        if str(raw_lever) in {"0", "0.0", ""} or raw_lever == 0:
            lever = _s(row.get("cross_leverage_limit"), "0")
        else:
            lever = _s(raw_lever, "0")
        return [{"instId": inst_id, "lever": lever, "mgnMode": mgn_mode, "posSide": "net"}]

    def _order_size(self, body: dict[str, Any]) -> int:
        size = abs(int(round(float(body.get("sz") or 0))))
        side = str(body.get("side") or "buy").lower()
        pos_side = str(body.get("posSide") or "long").lower()
        opening = (side == "buy" and pos_side == "long") or (side == "sell" and pos_side == "short")
        if pos_side == "long":
            return size if opening else -size
        return -size if opening else size

    def _place_payload(self, body: dict[str, Any]) -> dict[str, Any]:
        inst_id = str(body.get("instId") or "")
        pos_side = str(body.get("posSide") or "long").lower()
        side = str(body.get("side") or "buy").lower()
        opening = (side == "buy" and pos_side == "long") or (side == "sell" and pos_side == "short")
        signed = self._order_size(body)
        payload: dict[str, Any] = {
            "contract": to_gate_contract(inst_id),
            "size": signed,
            "tif": "ioc" if str(body.get("ordType") or "market") == "market" else "gtc",
            "price": "0" if str(body.get("ordType") or "market") == "market" else _s(body.get("px")),
        }
        text = gate_client_text(str(body.get("clOrdId") or ""))
        if text:
            payload["text"] = text
        if not opening:
            payload["reduce_only"] = True
            # Gate: auto_size 只能配 size=0。有明确张数就只 reduce_only。
        return payload

    async def place_order(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        inst_id = str(body.get("instId") or "")
        payload = self._place_payload(body)
        row = await self._request("POST", "/api/v4/futures/usdt/orders", json_body=payload, private=True)
        return [_order_to_okx(row, inst_id)]

    async def cancel_order(
        self,
        inst_id: str,
        *,
        ord_id: str | None = None,
        cl_ord_id: str | None = None,
    ) -> list[dict[str, Any]]:
        order_id = ord_id
        if not order_id and cl_ord_id:
            found = await self.get_order(inst_id, cl_ord_id=cl_ord_id)
            order_id = str((found or {}).get("ordId") or "")
        if not order_id:
            raise OkxApiError(code=next(iter(ORDER_MISSING_CODES)), msg="order not found", payload={})
        row = await self._request(
            "DELETE",
            f"/api/v4/futures/usdt/orders/{order_id}",
            private=True,
        )
        return [_order_to_okx(row if isinstance(row, dict) else {}, inst_id)]

    async def get_order(
        self,
        inst_id: str,
        *,
        ord_id: str | None = None,
        cl_ord_id: str | None = None,
    ) -> dict[str, Any] | None:
        if ord_id:
            try:
                row = await self._request("GET", f"/api/v4/futures/usdt/orders/{ord_id}", private=True)
            except OkxApiError as exc:
                if exc.code in ORDER_MISSING_CODES:
                    return None
                raise
            return _order_to_okx(row if isinstance(row, dict) else {}, inst_id)
        want = from_gate_text(gate_client_text(cl_ord_id) or cl_ord_id)
        for status in ("open", "finished"):
            rows = await self._request(
                "GET",
                "/api/v4/futures/usdt/orders",
                params={"status": status, "contract": to_gate_contract(inst_id), "limit": "100"},
                private=True,
            )
            for row in rows or []:
                if from_gate_text(str(row.get("text") or "")) == want:
                    return _order_to_okx(row, inst_id)
        return None

    async def close_position(
        self,
        inst_id: str,
        mgn_mode: str,
        pos_side: str | None = None,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "contract": to_gate_contract(inst_id),
            "size": 0,
            "price": "0",
            "tif": "ioc",
            "reduce_only": True,
        }
        if pos_side:
            payload["auto_size"] = "close_long" if pos_side == "long" else "close_short"
        row = await self._request("POST", "/api/v4/futures/usdt/orders", json_body=payload, private=True)
        return [_order_to_okx(row if isinstance(row, dict) else {}, inst_id)]

    async def get_pending_orders(self, inst_type: str = "SWAP") -> list[dict[str, Any]]:
        rows = await self._request(
            "GET",
            "/api/v4/futures/usdt/orders",
            params={"status": "open", "limit": "100"},
            private=True,
        )
        return [_order_to_okx(row, from_gate_contract(str(row.get("contract") or ""))) for row in rows or []]

    async def get_positions(self, inst_type: str = "SWAP") -> list[dict[str, Any]]:
        rows = await self._request("GET", "/api/v4/futures/usdt/positions", private=True)
        out = []
        for row in rows or []:
            mapped = _position_to_okx(row)
            if mapped:
                out.append(mapped)
        return out

    async def get_fills(self, inst_type: str = "SWAP") -> list[dict[str, Any]]:
        return await self.get_fills_history(inst_type=inst_type, limit=100)

    async def get_fills_history(
        self,
        inst_type: str = "SWAP",
        *,
        inst_id: str | None = None,
        after: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": str(limit)}
        if inst_id:
            params["contract"] = to_gate_contract(inst_id)
        rows = await self._request("GET", "/api/v4/futures/usdt/my_trades", params=params, private=True)
        return [_trade_to_okx(row) for row in rows or []]

    async def get_bills(
        self,
        inst_type: str = "SWAP",
        bill_type: str | None = None,
        after: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": str(limit)}
        rows = await self._request("GET", "/api/v4/futures/usdt/account_book", params=params, private=True)
        out = []
        for row in rows or []:
            out.append(
                {
                    "billId": _s(row.get("id") or row.get("time"), ""),
                    "instId": from_gate_contract(str(row.get("contract") or "")),
                    "type": _s(row.get("type"), ""),
                    "subType": _s(row.get("type"), ""),
                    "pnl": _s(row.get("change")),
                    "fee": "0",
                    "sz": "0",
                    "ts": str(int(float(row.get("time") or 0) * 1000)),
                }
            )
        return out

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def _gate_state(row: dict[str, Any]) -> str:
    status = str(row.get("status") or "")
    finish = str(row.get("finish_as") or "")
    if status == "open":
        filled = abs(float(row.get("size") or 0)) - abs(float(row.get("left") or 0))
        return "partially_filled" if filled else "live"
    if finish in {"filled", "ioc"}:
        return "filled"
    if finish in {"cancelled", "liquidated", "reduce_only", "position_closed", "auto_deleveraged"}:
        return "canceled"
    return "filled" if status == "finished" else "live"


def _order_filled_size(row: dict[str, Any], size: float) -> float:
    left = abs(float(row.get("left") or 0))
    filled = abs(size) - left
    if filled > 0:
        return filled
    if str(row.get("status") or "") == "finished" and _gate_state(row) == "filled":
        return abs(size)
    return 0.0


def _order_pos_side(row: dict[str, Any], size: float) -> str:
    auto = str(row.get("auto_size") or "")
    reduce_only = bool(row.get("is_reduce_only") or row.get("reduce_only"))
    if auto == "close_short" or (reduce_only and size > 0):
        return "short"
    if auto == "close_long" or (reduce_only and size < 0):
        return "long"
    return "short" if size < 0 else "long"


def _order_to_okx(row: dict[str, Any], inst_id: str) -> dict[str, Any]:
    size = float(row.get("size") or 0)
    filled = _order_filled_size(row, size)
    fill_px = row.get("fill_price") or row.get("fillPrice")
    return {
        "instId": inst_id or from_gate_contract(str(row.get("contract") or "")),
        "ordId": _s(row.get("id"), ""),
        "clOrdId": from_gate_text(str(row.get("text") or "")),
        "sz": str(abs(int(round(size)))),
        "px": _s(row.get("price")),
        "accFillSz": str(int(round(filled))),
        "avgPx": _s(fill_px, ""),
        "side": "sell" if size < 0 else "buy",
        "posSide": _order_pos_side(row, size),
        "tdMode": "cross" if _s(row.get("leverage")) in {"0", ""} else "isolated",
        "state": _gate_state(row),
        "sCode": "0",
        "sMsg": "",
    }


def _position_to_okx(row: dict[str, Any]) -> dict[str, Any] | None:
    size = float(row.get("size") or 0)
    mode = str(row.get("mode") or "")
    if size == 0 and mode not in {"dual_long", "dual_short"}:
        return None
    if mode == "dual_short" or size < 0:
        pos_side = "short"
    else:
        pos_side = "long"
    qty = abs(size)
    if qty == 0:
        return None
    lever = _s(row.get("leverage"), "0")
    isolated = lever not in {"0", ""}
    mark = float(row.get("mark_price") or 0)
    return {
        "instId": from_gate_contract(str(row.get("contract") or "")),
        "posSide": pos_side,
        "pos": str(int(qty)),
        "avgPx": _s(row.get("entry_price")),
        "upl": _s(row.get("unrealised_pnl")),
        "margin": _s(row.get("margin")),
        "mgnMode": "isolated" if isolated else "cross",
        "lever": lever if isolated else _s(row.get("cross_leverage_limit"), lever),
        "notionalUsd": str(abs(qty * mark)),
        "cTime": str(int(float(row.get("open_time") or row.get("update_time") or 0) * 1000)),
        "markPx": _s(row.get("mark_price")),
        "liqPx": _s(row.get("liq_price")),
    }


def _trade_to_okx(row: dict[str, Any]) -> dict[str, Any]:
    size = float(row.get("size") or 0)
    side = "buy" if size > 0 else "sell"
    pos_side = "long" if size > 0 else "short"
    create = row.get("create_time_ms") or int(float(row.get("create_time") or 0) * 1000)
    return {
        "instId": from_gate_contract(str(row.get("contract") or "")),
        "tradeId": _s(row.get("id"), ""),
        "ordId": _s(row.get("order_id"), ""),
        "clOrdId": from_gate_text(str(row.get("text") or "")),
        "fillPx": _s(row.get("price")),
        "fillSz": str(abs(size)),
        "side": side,
        "posSide": pos_side,
        "fee": _s(row.get("fee")),
        "feeCcy": "USDT",
        "ts": str(int(create)),
        "execType": "T",
        "tdMode": "",
    }
