from dataclasses import dataclass
from decimal import Decimal

from app.core.decimal_utils import ZERO, quantize_to_step


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    inst_id: str
    ct_val: Decimal
    ct_mult: Decimal
    ct_type: str
    lot_sz: Decimal
    min_sz: Decimal
    tick_sz: Decimal
    max_mkt_sz: Decimal | None = None
    max_lmt_sz: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ContractSizeResult:
    contracts: Decimal
    actual_notional: Decimal
    actual_margin: Decimal
    rejected: bool
    reason: str | None = None


class UnsupportedContractTypeError(ValueError):
    pass


def _require_linear(spec: InstrumentSpec) -> None:
    # Gate USDT 永续没有 OKX 的 ctType；空值按线性合约处理。
    ct_type = (spec.ct_type or "linear").strip().lower()
    if ct_type != "linear":
        raise UnsupportedContractTypeError(
            f"{spec.inst_id} ctType={spec.ct_type}，第一阶段仅支持 USDT 线性永续"
        )


def notional_of(contracts: Decimal, price: Decimal, spec: InstrumentSpec) -> Decimal:
    _require_linear(spec)
    return contracts * spec.ct_val * spec.ct_mult * price


def contracts_from_notional(
    target_notional: Decimal,
    price: Decimal,
    spec: InstrumentSpec,
    leverage: Decimal,
) -> ContractSizeResult:
    if price <= ZERO or target_notional <= ZERO:
        return ContractSizeResult(
            contracts=ZERO,
            actual_notional=ZERO,
            actual_margin=ZERO,
            rejected=True,
            reason="价格或名义金额非正",
        )
    _require_linear(spec)
    unit_notional = spec.ct_val * spec.ct_mult * price
    if unit_notional <= ZERO:
        return ContractSizeResult(
            contracts=ZERO,
            actual_notional=ZERO,
            actual_margin=ZERO,
            rejected=True,
            reason="合约单位名义金额非正",
        )
    raw = target_notional / unit_notional
    size = quantize_to_step(raw, spec.lot_sz, "floor")
    if spec.max_mkt_sz is not None and size > spec.max_mkt_sz:
        size = quantize_to_step(spec.max_mkt_sz, spec.lot_sz, "floor")
    if size < spec.min_sz:
        return ContractSizeResult(
            contracts=ZERO,
            actual_notional=ZERO,
            actual_margin=ZERO,
            rejected=True,
            reason=f"取整后 {size} < minSz {spec.min_sz}",
        )
    actual_notional = notional_of(size, price, spec)
    actual_margin = actual_notional / leverage if leverage > ZERO else actual_notional
    return ContractSizeResult(
        contracts=size,
        actual_notional=actual_notional,
        actual_margin=actual_margin,
        rejected=False,
    )
