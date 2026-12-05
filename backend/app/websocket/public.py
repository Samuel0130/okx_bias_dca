"""Gate 测试网公开行情 WebSocket：tickers（含 mark）。"""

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
from app.exchange.gate_sign import assert_allowed_ws
from app.exchange.symbols import from_gate_contract, to_gate_contract
from app.websocket.gate_protocol import (
    PING_INTERVAL_SECONDS,
    is_pong,
    is_server_ping,
    ping_payload,
    pong_payload,
    subscribe_error,
)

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
    """订阅持仓/观察币的 tickers，推送写入行情簿。"""

    def __init__(
        self,
        settings: Settings,
        book: MarketPriceBook,
        on_price: OnPrice | None = None,
        on_status: OnStatus | None = None,
    ) -> None:
        assert_allowed_ws(settings.gate_ws_url)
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
                    reason = str(exc).strip() or type(exc).__name__
                    await self._on_status(False, f"公开行情 WebSocket 断线: {reason}")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def _run_once(self) -> None:
        url = self._settings.gate_ws_url
        async with websockets.connect(url, ping_interval=None, ping_timeout=None) as ws:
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
                    timeout=PING_INTERVAL_SECONDS,
                )
                if not done:
                    recv_task.cancel()
                    wake_task.cancel()
                    await ws.send(ping_payload())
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
        now = int(time.time())
        if to_drop:
            await ws.send(
                json.dumps(
                    {
                        "time": now,
                        "channel": "futures.tickers",
                        "event": "unsubscribe",
                        "payload": [to_gate_contract(inst) for inst in sorted(to_drop)],
                    }
                )
            )
            self._subscribed -= to_drop
        if to_add:
            await ws.send(
                json.dumps(
                    {
                        "time": now,
                        "channel": "futures.tickers",
                        "event": "subscribe",
                        "payload": [to_gate_contract(inst) for inst in sorted(to_add)],
                    }
                )
            )
            self._subscribed |= to_add

    async def _handle_raw(self, raw: str | bytes) -> None:
        if isinstance(raw, bytes):
            raw = raw.decode()
        msg = json.loads(raw)
        err = subscribe_error(msg)
        if err:
            raise RuntimeError(f"公开行情 WS 错误: {err}")
        if is_server_ping(msg):
            ws = self._ws
            if ws is not None:
                await ws.send(pong_payload())
            return
        if is_pong(msg):
            return
        event = str(msg.get("event") or "")
        if event in {"subscribe", "unsubscribe"}:
            return
        result = msg.get("result")
        rows = result if isinstance(result, list) else [result] if isinstance(result, dict) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            inst_id = from_gate_contract(str(row.get("contract") or ""))
            last = D(str(row["last"])) if row.get("last") else None
            mark = D(str(row["mark_price"])) if row.get("mark_price") else None
            if not inst_id:
                continue
            await self._book.update(inst_id, last=last, mark=mark)
            if self._on_price:
                await self._on_price(inst_id, last, mark)
