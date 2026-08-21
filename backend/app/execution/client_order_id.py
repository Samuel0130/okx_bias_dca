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
