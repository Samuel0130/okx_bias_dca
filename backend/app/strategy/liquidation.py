from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tables import StrategyCycle, StrategyLedger

FORCED_CLOSE = "exchange_forced_close"


def banned_set(ledger: StrategyLedger | None) -> set[str]:
    if ledger is None:
        return set()
    raw: Any = ledger.liquidated_inst_ids or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = []
    if not isinstance(raw, list):
        return set()
    return {str(item) for item in raw if item}


def remember_forced_close(ledger: StrategyLedger | None, inst_id: str) -> None:
    if ledger is None or not inst_id:
        return
    current = banned_set(ledger)
    if inst_id in current:
        return
    current.add(str(inst_id))
    ledger.liquidated_inst_ids = sorted(current)


# 策略已明确的平仓原因；对账 trim 不得覆盖成 reconcile_qty。
_PROTECTED_CLOSE_REASONS = frozenset(
    {
        FORCED_CLOSE,
        "stop_loss",
        "take_profit",
        "trail_stop",
        "time_stop",
        "max_hold",
        "manual_flatten",
        "dropped_from_ranking",
        "signal_reverse",
    }
)


def keep_forced_close(current: str | None, incoming: str) -> str:
    if current == FORCED_CLOSE:
        return FORCED_CLOSE
    if incoming == "reconcile_qty" and current in _PROTECTED_CLOSE_REASONS:
        return str(current)
    # 无主仓成交默认 manual_flatten，不能盖掉已经确认的止盈/止损。
    if incoming == "manual_flatten" and current in _PROTECTED_CLOSE_REASONS and current != "manual_flatten":
        return str(current)
    return incoming


async def load_banned_inst_ids(
    session: AsyncSession,
    ledger: StrategyLedger,
    enabled: bool = True,
) -> set[str]:
    if not enabled:
        return set()
    rows = (
        await session.scalars(
            select(StrategyCycle.inst_id).where(
                StrategyCycle.ledger_id == ledger.id,
                StrategyCycle.close_reason == FORCED_CLOSE,
            )
        )
    ).all()
    from_cycles = {str(inst_id) for inst_id in rows}
    stored = banned_set(ledger)
    missing = from_cycles - stored
    if missing:
        stored |= missing
        ledger.liquidated_inst_ids = sorted(stored)
    return stored | from_cycles
