from __future__ import annotations

from app.core.decimal_utils import D, ZERO


def unknown_exchange_positions(
    positions: list[dict],
    known_keys: set[tuple[str, str]],
) -> list[dict]:
    unknown: list[dict] = []
    for pos in positions:
        qty = D(pos.get("pos") or "0")
        if qty == ZERO:
            continue
        inst_id = str(pos.get("instId") or "")
        pos_side = str(pos.get("posSide") or "long")
        if inst_id and (inst_id, pos_side) not in known_keys:
            unknown.append(pos)
    return unknown
