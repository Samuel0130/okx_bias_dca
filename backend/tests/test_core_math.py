from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.core.decimal_utils import D, format_contract_sz, quantize_to_step
from app.core.scheduler_time import next_scan_at
from app.execution.client_order_id import make_cl_ord_id
from app.metrics.calculator import (
    daily_sharpe,
    drawdown,
    max_drawdown,
    payoff_ratio,
    profit_factor,
    trade_expectancy,
    win_rate,
)
from app.ranking.engine import RankingCandidate, change_24h_pct, rank_candidates, take_open_slots, is_tradeable_instrument
from app.strategy.contract_size import InstrumentSpec, contracts_from_notional
from app.strategy.level_calculator import (
    build_wave_levels,
    calculate_level_price,
    crossed_unfilled_levels,
)
from app.strategy.position_sizer import quote_position_size
from app.strategy.take_profit import (
    PositionLot,
    calculate_take_profit,
    effective_stop_price,
    estimated_liq_price,
    stop_price_from_last_fill,
    trailing_stop_price,
    weighted_average_price,
)


def test_float_rejected():
    with pytest.raises(TypeError):
        D(1.23)


def test_decimal_from_str():
    assert D("33.3") == Decimal("33.3")


def test_change_24h():
    assert change_24h_pct(D("110"), D("100")) == D("10")


def test_ranking_top10_and_filters():
    items = []
    for i in range(15):
        items.append(
            RankingCandidate(
                inst_id=f"C{i}-USDT-SWAP",
                last=D("10"),
                open_24h=D("10"),
                change_24h=D(str(i)),
                vol_24h=D("1"),
                vol_ccy_24h=D("1"),
                quote_volume_est=D("10"),
                ts_ms=1,
                state="live",
                settle_ccy="USDT",
                inst_type="SWAP",
            )
        )
    items.append(
        RankingCandidate(
            inst_id="BAD-USD-SWAP",
            last=D("10"),
            open_24h=D("10"),
            change_24h=D("99"),
            vol_24h=D("1"),
            vol_ccy_24h=D("1"),
            quote_volume_est=D("10"),
            ts_ms=1,
            state="live",
            settle_ccy="USD",
            inst_type="SWAP",
        )
    )
    ranked = rank_candidates(items, 10)
    assert len(ranked) == 10
    assert ranked[0].inst_id == "C14-USDT-SWAP"
    assert all(x.settle_ccy == "USDT" for x in ranked)


def test_rank_skips_absurd_change_24h():
    crazy = RankingCandidate(
        inst_id="ZBCN-USDT-SWAP",
        last=D("1"),
        open_24h=D("1"),
        change_24h=D("3000000"),
        vol_24h=D("1"),
        vol_ccy_24h=D("1"),
        quote_volume_est=D("50000000"),
        ts_ms=1,
        state="live",
        settle_ccy="USDT",
        inst_type="SWAP",
    )
    normal = RankingCandidate(
        inst_id="BCH-USDT-SWAP",
        last=D("1"),
        open_24h=D("1"),
        change_24h=D("12"),
        vol_24h=D("1"),
        vol_ccy_24h=D("1"),
        quote_volume_est=D("5000000"),
        ts_ms=1,
        state="live",
        settle_ccy="USDT",
        inst_type="SWAP",
    )
    ranked = rank_candidates([crazy, normal], 10, min_quote_volume=D("1000000"))
    assert [x.inst_id for x in ranked] == ["BCH-USDT-SWAP"]


def test_collect_skips_pre_quote_instruments():
    instruments = [
        {
            "instId": "LIT-USDT-SWAP",
            "instType": "SWAP",
            "settleCcy": "USDT",
            "state": "live",
            "openType": "pre_quote",
        },
        {
            "instId": "BTC-USDT-SWAP",
            "instType": "SWAP",
            "settleCcy": "USDT",
            "state": "live",
            "openType": "",
        },
    ]
    tradeable = {item["instId"] for item in instruments if is_tradeable_instrument(item)}
    assert tradeable == {"BTC-USDT-SWAP"}


def test_rank_skips_thin_quote_volume():
    thin = RankingCandidate(
        inst_id="CHZ-USDT-SWAP",
        last=D("1"),
        open_24h=D("1"),
        change_24h=D("90"),
        vol_24h=D("1"),
        vol_ccy_24h=D("1"),
        quote_volume_est=D("900000"),
        ts_ms=1,
        state="live",
        settle_ccy="USDT",
        inst_type="SWAP",
    )
    thick = RankingCandidate(
        inst_id="BCH-USDT-SWAP",
        last=D("1"),
        open_24h=D("1"),
        change_24h=D("10"),
        vol_24h=D("1"),
        vol_ccy_24h=D("1"),
        quote_volume_est=D("1000000"),
        ts_ms=1,
        state="live",
        settle_ccy="USDT",
        inst_type="SWAP",
    )
    ranked = rank_candidates([thin, thick], 10, min_quote_volume=D("1000000"))
    assert [x.inst_id for x in ranked] == ["BCH-USDT-SWAP"]


def test_take_open_slots_skips_liquidated_and_fills_next():
    names = ["DOGE-USDT-SWAP", "ENA-USDT-SWAP", "BCH-USDT-SWAP", "ARB-USDT-SWAP"]
    items = [
        RankingCandidate(
            inst_id=name,
            last=D("1"),
            open_24h=D("1"),
            change_24h=D(str(10 - i)),
            vol_24h=D("1"),
            vol_ccy_24h=D("1"),
            quote_volume_est=D("2000000"),
            ts_ms=1,
            state="live",
            settle_ccy="USDT",
            inst_type="SWAP",
        )
        for i, name in enumerate(names)
    ]
    slots = take_open_slots(items, 3, {"DOGE-USDT-SWAP"})
    assert [x.inst_id for x in slots] == [
        "ENA-USDT-SWAP",
        "BCH-USDT-SWAP",
        "ARB-USDT-SWAP",
    ]


def test_take_entry_slots_skips_hottest_inside_top_n():
    from app.ranking.engine import take_entry_slots

    names = [f"C{i}-USDT-SWAP" for i in range(1, 12)]
    items = [
        RankingCandidate(
            inst_id=name,
            last=D("1"),
            open_24h=D("1"),
            change_24h=D(str(20 - i)),
            vol_24h=D("1"),
            vol_ccy_24h=D("1"),
            quote_volume_est=D("2000000"),
            ts_ms=1,
            state="live",
            settle_ccy="USDT",
            inst_type="SWAP",
        )
        for i, name in enumerate(names)
    ]
    slots = take_entry_slots(items, limit=10, skip=3)
    assert [x.inst_id for x in slots] == [f"C{i}-USDT-SWAP" for i in range(4, 11)]
    banned = take_entry_slots(items, limit=10, skip=3, banned={"C4-USDT-SWAP"})
    assert "C4-USDT-SWAP" not in [x.inst_id for x in banned]
    assert "C11-USDT-SWAP" not in [x.inst_id for x in banned]


def test_rank_skips_okx_test_instruments():
    items = [
        RankingCandidate(
            inst_id="TEST01-USDT-SWAP",
            last=D("1"),
            open_24h=D("1"),
            change_24h=D("999"),
            vol_24h=D("1"),
            vol_ccy_24h=D("1"),
            quote_volume_est=D("10"),
            ts_ms=1,
            state="live",
            settle_ccy="USDT",
            inst_type="SWAP",
        ),
        RankingCandidate(
            inst_id="AAA-USDT-SWAP",
            last=D("1"),
            open_24h=D("1"),
            change_24h=D("10"),
            vol_24h=D("1"),
            vol_ccy_24h=D("1"),
            quote_volume_est=D("10"),
            ts_ms=1,
            state="live",
            settle_ccy="USDT",
            inst_type="SWAP",
        ),
    ]
    ranked = rank_candidates(items, 10)
    assert [x.inst_id for x in ranked] == ["AAA-USDT-SWAP"]


def test_rank_skips_okx_test_instruments():
    items = [
        RankingCandidate(
            inst_id="TEST01-USDT-SWAP",
            last=D("1"),
            open_24h=D("1"),
            change_24h=D("999"),
            vol_24h=D("1"),
            vol_ccy_24h=D("1"),
            quote_volume_est=D("10"),
            ts_ms=1,
            state="live",
            settle_ccy="USDT",
            inst_type="SWAP",
        ),
        RankingCandidate(
            inst_id="AAA-USDT-SWAP",
            last=D("1"),
            open_24h=D("1"),
            change_24h=D("10"),
            vol_24h=D("1"),
            vol_ccy_24h=D("1"),
            quote_volume_est=D("10"),
            ts_ms=1,
            state="live",
            settle_ccy="USDT",
            inst_type="SWAP",
        ),
    ]
    ranked = rank_candidates(items, 10)
    assert [x.inst_id for x in ranked] == ["AAA-USDT-SWAP"]


def test_linear_levels():
    p2 = calculate_level_price(D("100"), D("3.33"), 2, "linear")
    assert p2 == D("96.67")
    p3 = calculate_level_price(D("100"), D("3.33"), 3, "linear")
    assert p3 == D("93.34")


def test_geometric_levels():
    p2 = calculate_level_price(D("100"), D("3.33"), 2, "geometric")
    assert p2 == D("96.67")
    p3 = calculate_level_price(D("100"), D("3.33"), 3, "geometric")
    assert p3.quantize(Decimal("0.01")) == Decimal("93.45")
    p4 = calculate_level_price(D("100"), D("3.33"), 4, "geometric")
    assert p4.quantize(Decimal("0.01")) == Decimal("90.34")


def test_tick_and_lot_rounding():
    assert quantize_to_step(D("1.23456"), D("0.001"), "floor") == D("1.234")
    assert quantize_to_step(D("1.7"), D("1"), "floor") == D("1")
    assert quantize_to_step(D("1.23456"), D("0.001"), "nearest") == D("1.235")


def test_format_contract_sz_avoids_float_tail():
    qty, text = format_contract_sz(D("292.899999999999977"), D("0.1"))
    assert qty == D("292.9")
    assert text == "292.9"
    qty2, text2 = format_contract_sz(D("292.9"), D("0.1"))
    assert qty2 == D("292.9")
    assert text2 == "292.9"
    qty3, text3 = format_contract_sz(D("292.84"), D("0.1"))
    assert qty3 == D("292.8")
    assert text3 == "292.8"


def test_min_size_reject():
    spec = InstrumentSpec(
        inst_id="FOO-USDT-SWAP",
        ct_val=D("0.1"),
        ct_mult=D("1"),
        ct_type="linear",
        lot_sz=D("1"),
        min_sz=D("1"),
        tick_sz=D("0.01"),
    )
    result = contracts_from_notional(D("1"), D("100"), spec, D("10"))
    assert result.rejected is True


def test_contract_size_linear():
    spec = InstrumentSpec(
        inst_id="ETH-USDT-SWAP",
        ct_val=D("0.1"),
        ct_mult=D("1"),
        ct_type="linear",
        lot_sz=D("0.01"),
        min_sz=D("0.01"),
        tick_sz=D("0.01"),
    )
    # 333 notional at price 2000 => contracts = 333 / (0.1*1*2000) = 1.665 -> floor 1.66
    result = contracts_from_notional(D("333"), D("2000"), spec, D("10"))
    assert result.rejected is False
    assert result.contracts == D("1.66")


def test_contract_size_empty_ct_type_is_linear():
    spec = InstrumentSpec(
        inst_id="NEAR-USDT-SWAP",
        ct_val=D("1"),
        ct_mult=D("1"),
        ct_type="",
        lot_sz=D("1"),
        min_sz=D("1"),
        tick_sz=D("0.001"),
    )
    result = contracts_from_notional(D("100"), D("2"), spec, D("10"))
    assert result.rejected is False
    assert result.contracts == D("50")


def test_contract_size_inverse_rejected():
    from app.strategy.contract_size import UnsupportedContractTypeError

    spec = InstrumentSpec(
        inst_id="BTC-USD-SWAP",
        ct_val=D("100"),
        ct_mult=D("1"),
        ct_type="inverse",
        lot_sz=D("1"),
        min_sz=D("1"),
        tick_sz=D("0.1"),
    )
    with pytest.raises(UnsupportedContractTypeError):
        contracts_from_notional(D("100"), D("50000"), spec, D("10"))


def test_effective_stop_price_from_avg_drawdown():
    px = effective_stop_price(
        snapshot={"stop_loss_enabled": True, "stop_loss_max_avg_drawdown_pct": "3.00", "stop_loss_after_last_level_pct": "0"},
        average_price=D("100"),
        max_levels=5,
        filled_levels=[(1, D("100"))],
        short=False,
    )
    assert px == D("97")


def test_estimated_liq_price_7x():
    from app.core.decimal_utils import ONE

    long_px = estimated_liq_price(D("100"), D("7"), short=False)
    short_px = estimated_liq_price(D("100"), D("7"), short=True)
    assert long_px == D("100") * (ONE - ONE / D("7") + D("0.005"))
    assert short_px == D("100") * (ONE + ONE / D("7") - D("0.005"))


def test_effective_stop_price_zero_pct_is_none():
    px = effective_stop_price(
        snapshot={"stop_loss_enabled": True, "stop_loss_max_avg_drawdown_pct": "0", "stop_loss_after_last_level_pct": "0"},
        average_price=D("100"),
        max_levels=5,
        filled_levels=[(1, D("100"))],
        short=False,
    )
    assert px is None


def test_equity_margin_pct_sizing():
    quote = quote_position_size(
        mode="equity_margin_pct",
        equity=D("1000"),
        leverage=D("10"),
        margin_pct_per_level=D("3.33"),
        fixed_margin_usdt=D("1"),
        fixed_notional_usdt=D("10"),
        total_margin_pct=D("3.33"),
        ranking_limit=10,
    )
    assert quote.margin == D("33.3")
    assert quote.notional == D("333.0")


def test_split_budget_sizing():
    quote = quote_position_size(
        mode="split_total_budget",
        equity=D("1000"),
        leverage=D("10"),
        margin_pct_per_level=D("3.33"),
        fixed_margin_usdt=D("1"),
        fixed_notional_usdt=D("10"),
        total_margin_pct=D("3.33"),
        ranking_limit=10,
    )
    assert quote.margin == D("3.33")
    assert quote.notional == D("33.3")


def test_weighted_avg_and_tp_pct():
    lots = [
        PositionLot(price=D("100"), contracts=D("2"), fee=D("0.1"), notional=D("200")),
        PositionLot(price=D("90"), contracts=D("2"), fee=D("0.1"), notional=D("180")),
    ]
    avg = weighted_average_price(lots)
    assert avg == D("95")
    tp = calculate_take_profit(
        mode="average_price_pct",
        lots=lots,
        target_pct=D("0.50"),
        target_net_pct=D("0.50"),
        taker_fee_pct=D("0.05"),
    )
    assert tp.price == D("95.475")


def test_net_profit_tp_covers_fees():
    lots = [PositionLot(price=D("100"), contracts=D("1"), fee=D("0.05"), notional=D("100"))]
    tp = calculate_take_profit(
        mode="net_profit_pct",
        lots=lots,
        target_pct=D("0.50"),
        target_net_pct=D("0.50"),
        taker_fee_pct=D("0.05"),
    )
    # 必须高于简单均价 * 1.005
    assert tp.price > D("100.5")


def test_win_rate_is_by_closed_cycle():
    assert win_rate(3, 4) == Decimal("0.75")
    assert win_rate(0, 0) is None


def test_profit_factor_infinite():
    assert profit_factor(D("10"), D("0")) is None
    assert profit_factor(D("10"), D("5")) == D("2")


def test_payoff_and_expectancy():
    assert payoff_ratio(D("2"), D("1")) == D("2")
    assert payoff_ratio(D("2"), D("0")) is None
    wr = win_rate(2, 3)
    assert wr == Decimal("2") / Decimal("3")
    assert trade_expectancy(wr, D("3"), D("3")) == Decimal("1")


def test_daily_sharpe_needs_variance():
    assert daily_sharpe([1000, 1000, 1000, 1000]) is None
    up = [1000.0]
    eq = 1000.0
    for i in range(20):
        eq *= 1.004 if i % 2 == 0 else 1.001
        up.append(eq)
    value = daily_sharpe(up)
    assert value is not None and value > 0


def test_max_drawdown():
    curve = [D("1000"), D("1100"), D("990"), D("1000")]
    dd = max_drawdown(curve)
    assert dd == (D("990") - D("1100")) / D("1100")
    assert drawdown(D("990"), D("1100")) == dd


def test_cl_ord_id_no_hyphen_and_len():
    value = make_cl_ord_id("A8F21", "L03", "OPEN", 1)
    assert "-" not in value
    assert len(value) <= 32
    assert value.startswith("WDCA")


def test_crossed_nearest_only():
    levels = build_wave_levels(D("100"), D("3.33"), 4, "linear")
    crossed = crossed_unfilled_levels(levels, {1}, D("90"), "nearest_only")
    assert len(crossed) == 1
    all_crossed = crossed_unfilled_levels(levels, {1}, D("90"), "all_crossed")
    assert len(all_crossed) >= 2


def test_previous_level_tp():
    lots = [PositionLot(price=D("96.67"), contracts=D("1"), fee=D("0"), notional=D("96.67"))]
    tp = calculate_take_profit(
        mode="previous_level",
        lots=lots,
        target_pct=D("0.50"),
        target_net_pct=D("0.50"),
        taker_fee_pct=D("0.05"),
        level_prices=[D("100"), D("96.67"), D("93.45")],
        current_filled_level=2,
    )
    assert tp.price == D("100")


def test_stop_price_is_one_gap_below_last_fill():
    assert stop_price_from_last_fill(D("100"), D("3.33")) == D("96.67")


def test_trailing_stop_locks_floor_then_follows_high():
    floor = D("100.5")
    assert trailing_stop_price(D("100.5"), D("0.50"), floor) == floor
    assert trailing_stop_price(D("110"), D("0.50"), floor) == D("109.45")


def test_next_scan_aligns_utc():
    now = datetime(2026, 8, 21, 0, 7, 0, tzinfo=timezone.utc)
    nxt = next_scan_at(now, 3)
    assert nxt.minute == 15
    assert nxt.second == 3
    now2 = datetime(2026, 8, 21, 0, 15, 4, tzinfo=timezone.utc)
    nxt2 = next_scan_at(now2, 3)
    assert nxt2.minute == 30
