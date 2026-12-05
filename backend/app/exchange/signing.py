from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

ALLOWED_REST_HOSTS = ("https://openapi.okx.com", "https://www.okx.com")

_TIME_OFFSET = timedelta(0)


def set_server_time_offset(offset: timedelta) -> None:
    global _TIME_OFFSET
    _TIME_OFFSET = offset


def okx_now() -> datetime:
    return datetime.now(timezone.utc) + _TIME_OFFSET


def compact_json(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def rest_timestamp(now: datetime | None = None) -> str:
    moment = now or okx_now()
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def ws_login_timestamp(now: datetime | None = None) -> str:
    moment = now or okx_now()
    return str(int(moment.timestamp()))


def sign(secret: str, timestamp: str, method: str, request_path: str, body: str = "") -> str:
    prehash = f"{timestamp}{method.upper()}{request_path}{body}"
    digest = hmac.new(secret.encode(), prehash.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def ws_login_sign(secret: str, timestamp: str) -> str:
    return sign(secret, timestamp, "GET", "/users/self/verify", "")


def assert_demo_rest_base(url: str) -> None:
    if not any(url.startswith(host) for host in ALLOWED_REST_HOSTS):
        raise RuntimeError(f"禁止使用未批准的 REST 地址: {url}")
