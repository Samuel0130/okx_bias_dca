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
