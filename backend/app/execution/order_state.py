from __future__ import annotations

from dataclasses import dataclass, field

TERMINAL_OK = {"FILLED", "CANCELED"}
DO_NOT_REPLACE = {"FILLED", "SUBMITTED", "PARTIALLY_FILLED", "SUBMITTING"}


def map_okx_state(state: str) -> str:
    mapping = {
        "live": "SUBMITTED",
        "partially_filled": "PARTIALLY_FILLED",
        "filled": "FILLED",
        "canceled": "CANCELED",
        "mmp_canceled": "CANCELED",
        "rejected": "REJECTED",
    }
    return mapping.get(state, "UNKNOWN")


def decide_place(local_status: str | None, remote_exists: bool) -> str:
    if local_status in DO_NOT_REPLACE:
        return "skip_local"
    if remote_exists:
        return "sync_remote"
    return "place"


def after_place_timeout(remote_exists: bool) -> str:
    if remote_exists:
        return "sync_remote"
    return "UNKNOWN"


@dataclass
class PlaceDecision:
    action: str
    reason: str
    cl_ord_id: str
    payload: dict = field(default_factory=dict)
