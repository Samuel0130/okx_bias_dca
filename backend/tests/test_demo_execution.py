from app.core.decimal_utils import D
from app.exchange.errors import OkxApiError
from app.exchange.leverage import leverage_body
from app.exchange.signing import compact_json, sign, ws_login_sign
from app.execution.guards import (
    QuoteGuard,
    can_submit_limit,
    can_submit_market,
    request_exp_time_ms,
)
from app.execution.order_state import after_place_timeout, decide_place, map_okx_state
from app.execution.fill_sync import resolve_trim_price
from app.reconciliation.match import unknown_exchange_positions


def test_compact_json_and_sign_stable():
    body = compact_json({"instId": "BTC-USDT-SWAP", "tdMode": "isolated"})
    assert " " not in body
    sig = sign("secret", "1", "POST", "/api/v5/trade/order", body)
    assert sig == sign("secret", "1", "POST", "/api/v5/trade/order", body)


def test_ws_login_uses_verify_path():
    assert ws_login_sign("secret", "1700000000") == sign(
        "secret", "1700000000", "GET", "/users/self/verify", ""
    )


def test_isolated_long_short_leverage_requires_pos_side():
    body = leverage_body("ETH-USDT-SWAP", "10", "isolated", "long_short", "long")
    assert body == {
        "instId": "ETH-USDT-SWAP",
        "lever": "10",
        "mgnMode": "isolated",
        "posSide": "long",
    }


def test_close_allows_favorable_move_past_take_profit():
    quote = QuoteGuard(
        last=D("0.0014266"),
        bid=None,
        ask=None,
        ts_ms=10_000,
        trigger_price=D("0.00094445"),
    )
    blocked, reason = can_submit_market(
        quote, max_quote_age_ms=20_000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert blocked is False
    assert "偏离" in reason
    ok, why = can_submit_market(
        quote,
        max_quote_age_ms=20_000,
        max_slippage_pct=D("0.50"),
        now_ms=10_000,
        check_trigger_deviation=False,
    )
    assert ok is True
    assert why == "ok"


def test_quote_guard_blocks_stale_and_wide_spread():
    quote = QuoteGuard(last=D("100"), bid=D("99"), ask=D("101"), ts_ms=0, trigger_price=D("100"))
    ok, reason = can_submit_market(
        quote, max_quote_age_ms=3000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert ok is False
    assert "有效期" in reason
    fresh = QuoteGuard(last=D("100"), bid=D("90"), ask=D("110"), ts_ms=10_000, trigger_price=D("100"))
    ok2, reason2 = can_submit_market(
        fresh, max_quote_age_ms=3000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert ok2 is False
    assert "价差" in reason2


def test_limit_gate_ignores_trigger_deviation_but_keeps_spread_and_age():
    """挂单价即触发价，成交不会更差，所以深度回踩不该被当成滑点拦掉。"""
    deep_pullback = QuoteGuard(
        last=D("97"), bid=D("96.99"), ask=D("97.01"), ts_ms=10_000, trigger_price=D("100")
    )
    ok, why = can_submit_limit(
        deep_pullback, max_quote_age_ms=20_000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert ok is True and why == "ok"
    blocked, reason = can_submit_market(
        deep_pullback, max_quote_age_ms=20_000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert blocked is False and "偏离" in reason

    stale = QuoteGuard(last=D("100"), bid=None, ask=None, ts_ms=0, trigger_price=D("100"))
    ok2, reason2 = can_submit_limit(
        stale, max_quote_age_ms=3000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert ok2 is False and "有效期" in reason2

    wide = QuoteGuard(last=D("100"), bid=D("90"), ask=D("110"), ts_ms=10_000, trigger_price=D("100"))
    ok3, reason3 = can_submit_limit(
        wide, max_quote_age_ms=3000, max_slippage_pct=D("0.50"), now_ms=10_000
    )
    assert ok3 is False and "价差" in reason3


def test_idempotent_and_timeout_decisions():
    assert decide_place("SUBMITTED", False) == "skip_local"
    assert decide_place("FILLED", True) == "skip_local"
    assert decide_place(None, True) == "sync_remote"
    assert decide_place(None, False) == "place"
    assert after_place_timeout(False) == "UNKNOWN"
    assert after_place_timeout(True) == "sync_remote"


def test_map_okx_state_does_not_treat_live_as_filled():
    assert map_okx_state("live") == "SUBMITTED"
    assert map_okx_state("filled") == "FILLED"


def test_trim_price_never_uses_zero_mark():
    assert resolve_trim_price(D("0"), [None, D("2.218"), D("1")]) == D("2.218")
    assert resolve_trim_price(D("2.039"), [D("2.218")]) == D("2.039")
    assert resolve_trim_price(D("0"), [None, D("0")]) == D("0")


def test_unknown_positions_are_halted_not_taken_over():
    known = {"AAA-USDT-SWAP"}
    positions = [
        {"instId": "AAA-USDT-SWAP", "pos": "1"},
        {"instId": "BBB-USDT-SWAP", "pos": "2"},
        {"instId": "CCC-USDT-SWAP", "pos": "0"},
    ]
    unknown = unknown_exchange_positions(positions, known)
    assert [x["instId"] for x in unknown] == ["BBB-USDT-SWAP"]


def test_insufficient_balance_is_not_retryable():
    err = OkxApiError(code="51008", msg="Insufficient margin")
    assert err.retryable is False


def test_exp_time_is_in_the_future():
    value = int(request_exp_time_ms(5000, now_ms=1_000_000))
    assert value == 1_005_000
