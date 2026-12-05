from types import SimpleNamespace

from app.core.decimal_utils import D
from app.services.queries import _cycle_net_pnl, is_successful_closed_trade


def _cycle(**kwargs):
    base = dict(
        close_reason=None,
        average_price=None,
        total_fee="0",
        realized_pnl="0",
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_abandoned_closes_are_not_successful_trades():
    assert is_successful_closed_trade(_cycle(close_reason="pullback_timeout")) is False
    assert is_successful_closed_trade(_cycle(close_reason="dropped_from_ranking_no_position")) is False
    assert is_successful_closed_trade(_cycle(close_reason="switch_to_demo_order")) is False
    assert is_successful_closed_trade(
        _cycle(
            close_reason="manual_flatten",
            average_price=D("1666"),
            realized_pnl="-2.3",
            config_snapshot_json={"source": "unmatched_close_fill"},
        )
    ) is False


def test_filled_close_counts_as_successful_trade():
    assert is_successful_closed_trade(
        _cycle(close_reason="take_profit", average_price=D("1.2"), realized_pnl="0.5", total_fee="0.01")
    )
    assert is_successful_closed_trade(_cycle(close_reason="stop_loss", average_price=D("1.1")))
    assert is_successful_closed_trade(_cycle(close_reason="max_hold", total_fee="0.02"))


def test_cycle_net_pnl_subtracts_fee():
    assert _cycle_net_pnl(_cycle(realized_pnl="1.0", total_fee="0.2")) == D("0.8")
