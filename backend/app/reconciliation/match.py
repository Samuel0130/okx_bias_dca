from __future__ import annotations

from app.core.decimal_utils import D, ZERO


def unknown_exchange_positions(positions: list[dict], known_inst_ids: set[str]) -> list[dict]:
    unknown: list[dict] = []
    for pos in positions:
        qty = D(pos.get("pos") or "0")
        if qty == ZERO:
            continue
        inst_id = str(pos.get("instId") or "")
        if inst_id and inst_id not in known_inst_ids:
            unknown.append(pos)
    return unknown
