from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")


def D(value: str | int | float | Decimal | None) -> Decimal:
    """Convert to Decimal. float is rejected to avoid silent precision loss."""
    if value is None:
        raise ValueError("Decimal 不能从 None 构造")
    if isinstance(value, float):
        raise TypeError("禁止使用 float 构造金额或价格，请传入 str / Decimal / int")
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"无法转换为 Decimal: {value!r}") from exc


def quantize_to_step(value: Decimal, step: Decimal, mode: str = "floor") -> Decimal:
    if step <= ZERO:
        raise ValueError("step 必须为正数")
    ratio = value / step
    rounding = {
        "floor": ROUND_DOWN,
        "ceil": ROUND_CEILING,
        "nearest": ROUND_HALF_UP,
    }.get(mode)
    if rounding is None:
        raise ValueError(f"未知取整模式: {mode}")
    units = ratio.to_integral_value(rounding=rounding)
    return units * step


def pct_to_ratio(pct: Decimal) -> Decimal:
    return pct / HUNDRED


def _lot_decimal_places(lot_sz: Decimal) -> int:
    text = format(lot_sz, "f")
    if "." not in text:
        return 0
    return len(text.split(".", 1)[1].rstrip("0"))


def format_contract_sz(contracts: Decimal, lot_sz: Decimal) -> tuple[Decimal, str]:
    """按 lotSz 向下取整并格式化为 OKX sz 字符串，避免浮点尾数触发 51121。"""
    if lot_sz <= ZERO:
        raise ValueError("lot_sz 必须为正数")
    qty = quantize_to_step(contracts, lot_sz, "floor")
    dust = contracts - qty
    # 本地仓位若因浮点累积差少一个 tick，仍应平掉整手。
    if dust > ZERO and dust >= lot_sz * D("0.9999"):
        qty += lot_sz
    if qty <= ZERO:
        return ZERO, "0"
    places = _lot_decimal_places(lot_sz)
    if places == 0:
        return qty, format(qty.to_integral_value(rounding=ROUND_DOWN), "f")
    return qty, format(qty, f".{places}f")
