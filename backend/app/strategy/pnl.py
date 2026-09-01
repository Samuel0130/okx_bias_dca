from decimal import Decimal

from app.core.decimal_utils import ZERO
from app.strategy.contract_size import InstrumentSpec, notional_of


def unrealized_usdt(
    *,
    average: Decimal,
    mark: Decimal,
    contracts: Decimal,
    spec: InstrumentSpec | None,
    short: bool,
) -> Decimal | None:
    """持仓浮动盈亏（USDT）。做空=开仓名义-现价名义。"""
    if average <= ZERO or mark <= ZERO or contracts <= ZERO:
        return None
    if spec is not None:
        opened = notional_of(contracts, average, spec)
        current = notional_of(contracts, mark, spec)
    else:
        opened = contracts * average
        current = contracts * mark
    return opened - current if short else current - opened
