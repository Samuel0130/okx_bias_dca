from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


class CycleStatus(StrEnum):
    IDLE = "IDLE"
    WATCHING = "WATCHING"
    ENTRY_PENDING = "ENTRY_PENDING"
    OPEN = "OPEN"
    DCA_PENDING = "DCA_PENDING"
    TAKE_PROFIT_PENDING = "TAKE_PROFIT_PENDING"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"
    PAUSED = "PAUSED"
    ERROR = "ERROR"


ALLOWED_TRANSITIONS: dict[CycleStatus, set[CycleStatus]] = {
    CycleStatus.IDLE: {CycleStatus.WATCHING, CycleStatus.PAUSED, CycleStatus.ERROR},
    CycleStatus.WATCHING: {
        CycleStatus.ENTRY_PENDING,
        CycleStatus.IDLE,
        CycleStatus.PAUSED,
        CycleStatus.ERROR,
        CycleStatus.CLOSED,
    },
    CycleStatus.ENTRY_PENDING: {
        CycleStatus.OPEN,
        CycleStatus.WATCHING,
        CycleStatus.PAUSED,
        CycleStatus.ERROR,
        CycleStatus.CLOSED,
    },
    CycleStatus.OPEN: {
        CycleStatus.DCA_PENDING,
        CycleStatus.TAKE_PROFIT_PENDING,
        CycleStatus.CLOSING,
        CycleStatus.PAUSED,
        CycleStatus.ERROR,
        CycleStatus.CLOSED,
    },
    CycleStatus.DCA_PENDING: {
        CycleStatus.OPEN,
        CycleStatus.PAUSED,
        CycleStatus.ERROR,
        CycleStatus.CLOSING,
    },
    CycleStatus.TAKE_PROFIT_PENDING: {
        CycleStatus.CLOSING,
        CycleStatus.OPEN,
        CycleStatus.PAUSED,
        CycleStatus.ERROR,
        CycleStatus.CLOSED,
    },
    CycleStatus.CLOSING: {CycleStatus.CLOSED, CycleStatus.ERROR, CycleStatus.PAUSED},
    CycleStatus.CLOSED: set(),
    CycleStatus.PAUSED: {
        CycleStatus.WATCHING,
        CycleStatus.OPEN,
        CycleStatus.ERROR,
        CycleStatus.CLOSED,
    },
    CycleStatus.ERROR: {CycleStatus.PAUSED, CycleStatus.CLOSED},
}


@dataclass(frozen=True, slots=True)
class Transition:
    old_status: CycleStatus
    new_status: CycleStatus
    reason: str


class InvalidTransitionError(ValueError):
    pass


def transition(old: CycleStatus, new: CycleStatus, reason: str) -> Transition:
    if new not in ALLOWED_TRANSITIONS.get(old, set()):
        raise InvalidTransitionError(f"非法状态转移 {old} -> {new}")
    return Transition(old_status=old, new_status=new, reason=reason)
