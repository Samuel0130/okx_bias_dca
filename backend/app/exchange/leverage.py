from __future__ import annotations


def leverage_body(
    inst_id: str,
    lever: str,
    mgn_mode: str,
    position_mode: str,
    pos_side: str,
) -> dict[str, str]:
    """逐仓 + 双向持仓必须带 posSide，不能假设全账户设一次杠杆。"""
    body = {"instId": inst_id, "lever": lever, "mgnMode": mgn_mode}
    if mgn_mode == "isolated" and position_mode == "long_short":
        body["posSide"] = pos_side
    return body
