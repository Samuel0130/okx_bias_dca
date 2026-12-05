from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

import websockets

from app.core.settings import Settings
from app.exchange.gate import _order_to_okx, _position_to_okx, _trade_to_okx
from app.exchange.gate_sign import assert_allowed_ws, ws_sign
from app.exchange.symbols import from_gate_contract
from app.websocket.gate_protocol import (
    PING_INTERVAL_SECONDS,
    is_pong,
    is_server_ping,
    ping_payload,
    pong_payload,
    subscribe_error,
)

OnMessage = Callable[[str, list[dict[str, Any]]], Awaitable[None]]
OnStatus = Callable[[bool, str], Awaitable[None]]

_PRIVATE_CHANNELS = ("futures.orders", "futures.usertrades", "futures.positions")


class OkxPrivateWS:
    def __init__(self, settings: Settings, on_message: OnMessage, on_status: OnStatus) -> None:
        assert_allowed_ws(settings.gate_ws_url)
        self._settings = settings
        self._on_message = on_message
        self._on_status = on_status
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        delay = 1.0
        while not self._stop.is_set():
            try:
                await self._run_once()
                delay = 1.0
            except Exception as exc:
                reason = str(exc).strip() or type(exc).__name__
                await self._on_status(False, f"WebSocket 断线: {reason}")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    def _auth(self, channel: str, event: str, ts: int) -> dict[str, str]:
        return {
            "method": "api_key",
            "KEY": self._settings.gate_api_key,
            "SIGN": ws_sign(self._settings.gate_api_secret, channel, event, ts),
        }

    async def _run_once(self) -> None:
        url = self._settings.gate_ws_url
        # Gate 用应用层 futures.ping，不回 RFC6455 ping；库自带 ping 会误判超时断线。
        async with websockets.connect(url, ping_interval=None, ping_timeout=None) as ws:
            if not self._settings.gate_api_key:
                raise RuntimeError("demo_order 需要 Gate API Key")
            ts = int(time.time())
            for channel in _PRIVATE_CHANNELS:
                await ws.send(
                    json.dumps(
                        {
                            "time": ts,
                            "channel": channel,
                            "event": "subscribe",
                            "payload": ["!all"],
                            "auth": self._auth(channel, "subscribe", ts),
                        }
                    )
                )
            await self._on_status(True, "private ws connected")
            while not self._stop.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=PING_INTERVAL_SECONDS)
                except TimeoutError:
                    await ws.send(ping_payload())
                    continue
                msg = json.loads(raw)
                err = subscribe_error(msg)
                if err:
                    raise RuntimeError(f"私有 WS 错误: {err}")
                if is_server_ping(msg):
                    await ws.send(pong_payload())
                    continue
                if is_pong(msg):
                    continue
                channel = str(msg.get("channel") or "")
                event = str(msg.get("event") or "")
                if event in {"subscribe", "unsubscribe"}:
                    continue
                result = msg.get("result")
                rows = result if isinstance(result, list) else [result] if isinstance(result, dict) else []
                mapped: list[dict[str, Any]] = []
                out_channel = ""
                if channel == "futures.orders":
                    out_channel = "orders"
                    for row in rows:
                        if isinstance(row, dict):
                            mapped.append(_order_to_okx(row, from_gate_contract(str(row.get("contract") or ""))))
                elif channel == "futures.usertrades":
                    out_channel = "fills"
                    for row in rows:
                        if isinstance(row, dict):
                            mapped.append(_trade_to_okx(row))
                elif channel == "futures.positions":
                    out_channel = "positions"
                    for row in rows:
                        if isinstance(row, dict):
                            pos = _position_to_okx(row)
                            if pos:
                                mapped.append(pos)
                if out_channel and mapped:
                    await self._on_message(out_channel, mapped)
