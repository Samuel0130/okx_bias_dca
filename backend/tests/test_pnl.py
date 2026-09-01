from app.core.decimal_utils import D
from app.strategy.contract_size import InstrumentSpec
from app.strategy.pnl import unrealized_usdt


def _spec() -> InstrumentSpec:
    return InstrumentSpec(
        inst_id="AAA-USDT-SWAP",
        ct_val=D("0.01"),
        ct_mult=D("1"),
        ct_type="linear",
        lot_sz=D("1"),
        min_sz=D("1"),
        tick_sz=D("0.01"),
    )


def test_unrealized_long_matches_notional_diff():
    spec = _spec()
    # 100 张 * 0.01 * 100 = 100 名义；现价 110 → +10
    assert unrealized_usdt(
        average=D("100"), mark=D("110"), contracts=D("100"), spec=spec, short=False
    ) == D("10")


def test_unrealized_short_flips_sign():
    spec = _spec()
    assert unrealized_usdt(
        average=D("100"), mark=D("110"), contracts=D("100"), spec=spec, short=True
    ) == D("-10")


def test_unrealized_missing_qty_is_none():
    assert (
        unrealized_usdt(
            average=D("100"), mark=D("110"), contracts=D("0"), spec=_spec(), short=False
        )
        is None
    )
