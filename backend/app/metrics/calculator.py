from decimal import Decimal
from statistics import mean, stdev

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


def payoff_ratio(avg_win: Decimal, avg_loss_abs: Decimal) -> Decimal | None:
    """平均盈利 / 平均亏损绝对值。无亏损时与利润因子相同约定。"""
    if avg_loss_abs == ZERO:
        if avg_win > ZERO:
            return None
        return ZERO
    return avg_win / avg_loss_abs


def trade_expectancy(win_rate_value: Decimal | None, avg_win: Decimal, avg_loss_abs: Decimal) -> Decimal | None:
    if win_rate_value is None:
        return None
    return win_rate_value * avg_win - (Decimal("1") - win_rate_value) * avg_loss_abs


def daily_sharpe(day_equity: list[float], periods: float = 365.25) -> float | None:
    """Last-equity-per-day Sharpe, sample std, rf=0."""
    if len(day_equity) < 4:
        return None
    rets = []
    for prev, cur in zip(day_equity, day_equity[1:]):
        if prev > 0 and cur > 0:
            rets.append(cur / prev - 1.0)
    if len(rets) < 3:
        return None
    vol = stdev(rets)
    if vol <= 0:
        return None
    return float(mean(rets) / vol * (periods ** 0.5))


def daily_sortino(day_equity: list[float], periods: float = 365.25) -> float | None:
    if len(day_equity) < 4:
        return None
    rets = []
    for prev, cur in zip(day_equity, day_equity[1:]):
        if prev > 0 and cur > 0:
            rets.append(cur / prev - 1.0)
    down = [r for r in rets if r < 0]
    if len(rets) < 3 or len(down) < 2:
        return None
    vol = stdev(down)
    if vol <= 0:
        return None
    return float(mean(rets) / vol * (periods ** 0.5))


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
