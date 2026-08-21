from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import websockets

from app.core.settings import Settings
from app.exchange.signing import ws_login_sign, ws_login_timestamp

OnMessage = Callable[[str, list[dict[str, Any]]], Awaitable[None]]
OnStatus = Callable[[bool, str], Awaitable[None]]


class OkxPrivateWS:
    def __init__(self, settings: Settings, on_message: OnMessage, on_status: OnStatus) -> None:
        if settings.trading_env != "demo":
            raise RuntimeError("第一阶段禁止连接真实交易环境")
        if "wspap.okx.com" not in settings.okx_ws_private_url:
            raise RuntimeError("私有 WebSocket 必须使用模拟盘 wspap.okx.com")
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
                await self._on_status(False, f"WebSocket 断线: {exc}")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def _run_once(self) -> None:
        url = self._settings.okx_ws_private_url
        async with websockets.connect(url, ping_interval=20) as ws:
            ts = ws_login_timestamp()
            login = {
                "op": "login",
                "args": [
                    {
                        "apiKey": self._settings.okx_api_key,
                        "passphrase": self._settings.okx_api_passphrase,
                        "timestamp": ts,
                        "sign": ws_login_sign(self._settings.okx_api_secret, ts),
                    }
                ],
            }
            await ws.send(json.dumps(login))
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=15)
                if raw in {"ping", "pong"}:
                    if raw == "ping":
                        await ws.send("pong")
                    continue
                payload = json.loads(raw)
                if payload.get("event") == "login":
                    if str(payload.get("code")) != "0":
                        raise RuntimeError(f"模拟盘 WS 登录失败: {payload.get('code')} {payload.get('msg')}")
                    break
                if payload.get("event") == "error":
                    raise RuntimeError(f"模拟盘 WS 错误: {payload.get('code')} {payload.get('msg')}")
            await ws.send(
                json.dumps(
                    {
                        "op": "subscribe",
                        "args": [
                            {"channel": "orders", "instType": "SWAP"},
                            {"channel": "fills", "instType": "SWAP"},
                            {"channel": "positions", "instType": "SWAP"},
                            {"channel": "account"},
                        ],
                    }
                )
            )
            await self._on_status(True, "private ws connected")
            while not self._stop.is_set():
                raw = await asyncio.wait_for(ws.recv(), timeout=25)
                if raw == "pong":
                    continue
                if raw == "ping":
                    await ws.send("pong")
                    continue
                msg = json.loads(raw)
                if msg.get("event") in {"subscribe", "login", "error"}:
                    continue
                arg = msg.get("arg") or {}
                channel = str(arg.get("channel") or "")
                data = msg.get("data") or []
                if channel and data:
                    await self._on_message(channel, data)
