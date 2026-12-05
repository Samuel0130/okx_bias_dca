import re

_SAFE = re.compile(r"[^A-Za-z0-9]")


def make_cl_ord_id(cycle_short_id: str, level: str, action: str, attempt: int) -> str:
    """OKX clOrdId 仅允许 1-32 位大小写字母或数字，不能使用连字符。"""
    cycle = _SAFE.sub("", cycle_short_id)[:8].upper()
    lvl = _SAFE.sub("", str(level))[:4].upper()
    act = _SAFE.sub("", action)[:8].upper()
    att = f"{attempt:02d}"
    value = f"WDCA{cycle}{lvl}{act}{att}"
    return value[:32]


def display_cl_ord_id(cycle_short_id: str, level: str, action: str, attempt: int) -> str:
    return f"WDCA-{cycle_short_id}-{level}-{action}-{attempt:02d}"


_CLOSE_REASON_TAGS = (
    ("SLCLOSE", "stop_loss"),
    ("TRCLOSE", "trail_stop"),
    ("RKCLOSE", "dropped_from_ranking"),
    ("TSCLOSE", "time_stop"),
    ("MHCLOSE", "max_hold"),
    ("BPCLOSE", "bias_persist"),
    ("TPCLOSE", "take_profit"),
)


def close_reason_from_client_order_id(cl_ord_id: str | None) -> str | None:
    """从 WDCA…TPCLOSE01 / SLCLOSE01 读出策略出场原因。"""
    raw = (cl_ord_id or "").upper()
    if not raw:
        return None
    for tag, reason in _CLOSE_REASON_TAGS:
        if tag in raw:
            return reason
    return None
