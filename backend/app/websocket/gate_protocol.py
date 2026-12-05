from __future__ import annotations

import json
import time
from typing import Any

PING_INTERVAL_SECONDS = 15


def ping_payload() -> str:
    return json.dumps({"time": int(time.time()), "channel": "futures.ping"})


def pong_payload() -> str:
    return json.dumps({"time": int(time.time()), "channel": "futures.pong"})


def channel_name(msg: dict[str, Any]) -> str:
    return str(msg.get("channel") or "")


def is_server_ping(msg: dict[str, Any]) -> bool:
    channel = channel_name(msg)
    return channel == "futures.ping" or channel.endswith(".ping")


def is_pong(msg: dict[str, Any]) -> bool:
    channel = channel_name(msg)
    return channel == "futures.pong" or channel.endswith(".pong")


def subscribe_error(msg: dict[str, Any]) -> str | None:
    event = str(msg.get("event") or "")
    err = msg.get("error")
    if event == "error" or err:
        return str(err or msg)
    if event in {"subscribe", "unsubscribe"} and isinstance(err, dict):
        return str(err)
    return None
