from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from app.exchange.errors import OkxApiError, RATE_LIMIT_CODES

T = TypeVar("T")


async def with_backoff(
    fn: Callable[[], Awaitable[T]],
    *,
    max_attempts: int = 5,
    initial_delay_ms: int = 250,
    max_delay_ms: int = 5000,
    jitter: bool = True,
) -> T:
    delay = initial_delay_ms / 1000
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return await fn()
        except OkxApiError as exc:
            last_exc = exc
            if not exc.retryable or attempt >= max_attempts:
                raise
            sleep_for = delay
            if exc.code in RATE_LIMIT_CODES:
                sleep_for = min(max_delay_ms / 1000, delay * 2)
            if jitter:
                sleep_for *= 0.5 + random.random()
            await asyncio.sleep(min(sleep_for, max_delay_ms / 1000))
            delay = min(delay * 2, max_delay_ms / 1000)
        except TimeoutError as exc:
            last_exc = exc
            if attempt >= max_attempts:
                raise
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_delay_ms / 1000)
    assert last_exc is not None
    raise last_exc
