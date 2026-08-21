from decimal import Decimal

from app.core.decimal_utils import ZERO


def win_rate(profitable_closed: int, total_closed: int) -> Decimal | None:
    if total_closed <= 0:
        return None
    return Decimal(profitable_closed) / Decimal(total_closed)


def profit_factor(gross_profit: Decimal, gross_loss_abs: Decimal) -> Decimal | None:
    """无亏损时返回 None，前端显示 ∞，禁止除零。"""
    if gross_loss_abs == ZERO:
        if gross_profit > ZERO:
            return None
        return ZERO
    return gross_profit / gross_loss_abs


def drawdown(equity: Decimal, peak_equity: Decimal) -> Decimal:
    if peak_equity <= ZERO:
        return ZERO
    return (equity - peak_equity) / peak_equity


def max_drawdown(equity_curve: list[Decimal]) -> Decimal:
    peak = ZERO
    worst = ZERO
    for equity in equity_curve:
        if equity > peak:
            peak = equity
        dd = drawdown(equity, peak)
        if dd < worst:
            worst = dd
    return worst
