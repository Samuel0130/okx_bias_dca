from __future__ import annotations

import hashlib
import hmac
import json
import time


TESTNET_REST_HOSTS = (
    "https://fx-api-testnet.gateio.ws",
    "https://api-testnet.gateapi.io",
)
LIVE_REST_HOSTS = (
    "https://api.gateio.ws",
    "https://fx-api.gateio.ws",
)
ALLOWED_REST_HOSTS = TESTNET_REST_HOSTS + LIVE_REST_HOSTS

TESTNET_WS_HOSTS = (
    "wss://fx-ws-testnet.gateio.ws",
    "wss://ws-testnet.gateio.ws",
    "wss://ws-testnet.gateapi.io",
)
LIVE_WS_HOSTS = (
    "wss://fx-ws.gateio.ws",
    "wss://api.gateio.ws",
    "wss://ws.gateio.ws",
)
ALLOWED_WS_HOSTS = TESTNET_WS_HOSTS + LIVE_WS_HOSTS


def compact_json(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def payload_hash(body: str = "") -> str:
    return hashlib.sha512((body or "").encode()).hexdigest()


def rest_sign(secret: str, method: str, path: str, query: str = "", body: str = "", timestamp: str | None = None) -> tuple[str, str]:
    ts = timestamp or str(int(time.time()))
    hashed = payload_hash(body)
    message = f"{method.upper()}\n{path}\n{query}\n{hashed}\n{ts}"
    signature = hmac.new(secret.encode(), message.encode(), hashlib.sha512).hexdigest()
    return ts, signature


def ws_sign(secret: str, channel: str, event: str, timestamp: int | str) -> str:
    message = f"channel={channel}&event={event}&time={timestamp}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha512).hexdigest()


def _starts(url: str, hosts: tuple[str, ...]) -> bool:
    return any(url.startswith(host) for host in hosts)


def is_live_rest(url: str) -> bool:
    return _starts(url, LIVE_REST_HOSTS)


def is_live_ws(url: str) -> bool:
    return _starts(url, LIVE_WS_HOSTS)


def is_testnet_rest(url: str) -> bool:
    return _starts(url, TESTNET_REST_HOSTS)


def is_testnet_ws(url: str) -> bool:
    return _starts(url, TESTNET_WS_HOSTS)


def assert_allowed_rest_base(url: str) -> None:
    if not _starts(url, ALLOWED_REST_HOSTS):
        raise RuntimeError(f"未批准的 Gate REST 地址: {url}")


def assert_allowed_ws(url: str) -> None:
    if not _starts(url, ALLOWED_WS_HOSTS):
        raise RuntimeError(f"未批准的 Gate WebSocket 地址: {url}")
