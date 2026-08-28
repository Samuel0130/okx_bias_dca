"""OKX 模拟盘公开行情 WebSocket：tickers + mark-price。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import websockets

from app.core.decimal_utils import D, ZERO
from app.core.settings import Settings

OnStatus = Callable[[bool, str], Awaitable[None]]
OnPrice = Callable[[str, Decimal | None, Decimal | None], Awaitable[None]]


class MarketPriceBook:
    """内存行情簿：last / mark，供策略与浮动盈亏读取。"""

    def __init__(self) -> None:
        self._last: dict[str, Decimal] = {}
        self._mark: dict[str, Decimal] = {}
        self._ts: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def update(
        self,
        inst_id: str,
        *,
        last: Decimal | None = None,
        mark: Decimal | None = None,
    ) -> None:
        if not inst_id:
            return
        async with self._lock:
            if last is not None and last > ZERO:
                self._last[inst_id] = last
            if mark is not None and mark > ZERO:
                self._mark[inst_id] = mark
            self._ts[inst_id] = time.monotonic()

    async def snapshot(
        self, wanted: set[str]
    ) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
        async with self._lock:
            prices: dict[str, Decimal] = {}
            marks: dict[str, Decimal] = {}
            for inst in wanted:
                last = self._last.get(inst)
                mark = self._mark.get(inst)
                if last is not None and last > ZERO:
                    prices[inst] = last
                    marks[inst] = mark if mark is not None and mark > ZERO else last
                elif mark is not None and mark > ZERO:
                    prices[inst] = mark
                    marks[inst] = mark
            return prices, marks

    async def age_seconds(self, inst_id: str) -> float | None:
        async with self._lock:
            ts = self._ts.get(inst_id)
            if ts is None:
                return None
            return time.monotonic() - ts


class OkxPublicWS:
    """订阅持仓/观察币的 tickers 与 mark-price，推送写入行情簿。"""

    def __init__(
        self,
        settings: Settings,
        book: MarketPriceBook,
        on_price: OnPrice | None = None,
        on_status: OnStatus | None = None,
    ) -> None:
        if settings.trading_env != "demo":
            raise RuntimeError("第一阶段禁止连接真实交易环境")
        if "wspap.okx.com" not in settings.okx_ws_public_url:
            raise RuntimeError("公开 WebSocket 必须使用模拟盘 wspap.okx.com")
        self._settings = settings
        self._book = book
        self._on_price = on_price
        self._on_status = on_status
        self._stop = asyncio.Event()
        self._wanted: set[str] = set()
        self._wanted_lock = asyncio.Lock()
        self._subscribed: set[str] = set()
        self._ws: Any = None
        self._wake = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    async def set_instruments(self, inst_ids: set[str]) -> None:
        async with self._wanted_lock:
            nxt = {i for i in inst_ids if i}
            if nxt == self._wanted:
                return
            self._wanted = nxt
            self._wake.set()

    async def wanted(self) -> set[str]:
        async with self._wanted_lock:
            return set(self._wanted)

    async def run_forever(self) -> None:
        delay = 1.0
        while not self._stop.is_set():
            try:
                await self._run_once()
                delay = 1.0
            except Exception as exc:
                self._ws = None
                self._subscribed.clear()
                if self._on_status:
                    await self._on_status(False, f"公开行情 WebSocket 断线: {exc}")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def _run_once(self) -> None:
        url = self._settings.okx_ws_public_url
        async with websockets.connect(url, ping_interval=20) as ws:
            self._ws = ws
            self._subscribed.clear()
            if self._on_status:
                await self._on_status(True, "public ws connected")
            await self._sync_subscriptions()
            while not self._stop.is_set():
                recv_task = asyncio.create_task(ws.recv())
                wake_task = asyncio.create_task(self._wake.wait())
                done, pending = await asyncio.wait(
                    {recv_task, wake_task},
                    return_when=asyncio.FIRST_COMPLETED,
                    timeout=25,
                )
                if not done:
                    recv_task.cancel()
                    wake_task.cancel()
                    # 超时发 ping 保活（OKX 文本 ping）
                    try:
                        await ws.send("ping")
                    except Exception:
                        raise
                    continue
                for task in pending:
                    task.cancel()
                if wake_task in done:
                    self._wake.clear()
                    await self._sync_subscriptions()
                if recv_task in done:
                    try:
                        raw = recv_task.result()
                    except Exception:
                        raise
                    await self._handle_raw(raw)

    async def _sync_subscriptions(self) -> None:
        ws = self._ws
        if ws is None:
            return
        wanted = await self.wanted()
        to_add = wanted - self._subscribed
        to_drop = self._subscribed - wanted
        if to_drop:
            args = []
            for inst in sorted(to_drop):
                args.append({"channel": "tickers", "instId": inst})
                args.append({"channel": "mark-price", "instId": inst})
            await ws.send(json.dumps({"op": "unsubscribe", "args": args}))
            self._subscribed -= to_drop
        if to_add:
            args = []
            for inst in sorted(to_add):
                args.append({"channel": "tickers", "instId": inst})
                args.append({"channel": "mark-price", "instId": inst})
            await ws.send(json.dumps({"op": "subscribe", "args": args}))
            self._subscribed |= to_add

    async def _handle_raw(self, raw: str | bytes) -> None:
        if isinstance(raw, bytes):
            raw = raw.decode()
        if raw == "pong":
            return
        if raw == "ping":
            if self._ws is not None:
                await self._ws.send("pong")
            return
        msg = json.loads(raw)
        if msg.get("event") in {"subscribe", "unsubscribe", "error"}:
            if msg.get("event") == "error":
                raise RuntimeError(f"公开行情 WS 错误: {msg.get('code')} {msg.get('msg')}")
            return
        arg = msg.get("arg") or {}
        channel = str(arg.get("channel") or "")
        inst_id = str(arg.get("instId") or "")
        data = msg.get("data") or []
        if not channel or not data:
            return
        row = data[0] if isinstance(data, list) else data
        if not isinstance(row, dict):
            return
        last: Decimal | None = None
        mark: Decimal | None = None
        if channel == "tickers":
            inst_id = str(row.get("instId") or inst_id)
            raw_last = row.get("last")
            if raw_last:
                last = D(str(raw_last))
        elif channel == "mark-price":
            inst_id = str(row.get("instId") or inst_id)
            raw_mark = row.get("markPx")
            if raw_mark:
                mark = D(str(raw_mark))
        else:
            return
        if not inst_id:
            return
        await self._book.update(inst_id, last=last, mark=mark)
        if self._on_price:
            await self._on_price(inst_id, last, mark)
