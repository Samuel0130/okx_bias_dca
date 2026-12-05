from datetime import datetime, timezone
from pathlib import Path

from app.market.okx_monthly_universe import (
    MonthlyUniverse,
    apply_bias_universe,
    load_monthly_universe,
    month_bounds_ms,
    month_volume_from_candles,
    needs_refresh,
    previous_month,
    quote_volume_24h,
    save_monthly_universe,
    select_universe,
)
from tests.conftest import ROOT, demo_config


def test_previous_month_rolls_year():
    assert previous_month(datetime(2026, 12, 1, tzinfo=timezone.utc)) == "2026-11"
    assert previous_month(datetime(2027, 1, 1, tzinfo=timezone.utc)) == "2026-12"


def test_month_bounds_november():
    start, end = month_bounds_ms("2026-11")
    assert start == int(datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp() * 1000)
    assert end == int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp() * 1000)


def test_needs_refresh_when_missing_or_stale():
    now = datetime(2026, 12, 4, tzinfo=timezone.utc)
    assert needs_refresh(None, now) is True
    current = MonthlyUniverse("2026-11", ["ZEC-USDT-SWAP"] * 5, [], "2026-12-01T00:15:00Z")
    assert needs_refresh(current, now) is False
    stale = MonthlyUniverse("2026-10", ["SOL-USDT-SWAP"] * 5, [], "2026-11-01T00:15:00Z")
    assert needs_refresh(stale, now) is True


def test_month_volume_uses_quote_field():
    start, end = month_bounds_ms("2026-11")
    bars = [
        [str(start), "1", "1", "1", "1", "10", "10", "100", "1"],
        [str(end), "1", "1", "1", "1", "10", "10", "999", "1"],
    ]
    assert month_volume_from_candles(bars, start, end) == 100.0


def test_select_universe_skips_missing_gate_and_fills_from_previous():
    ranked = [
        ("ZEC-USDT-SWAP", 10.0),
        ("SOXL-USDT-SWAP", 9.0),
        ("SOL-USDT-SWAP", 8.0),
        ("XRP-USDT-SWAP", 7.0),
        ("HYPE-USDT-SWAP", 6.0),
        ("PEPE-USDT-SWAP", 5.0),
    ]
    gate = {
        "ZEC-USDT-SWAP",
        "SOL-USDT-SWAP",
        "XRP-USDT-SWAP",
        "HYPE-USDT-SWAP",
        "PEPE-USDT-SWAP",
        "DOGE-USDT-SWAP",
    }
    picked = select_universe(ranked, gate)
    assert picked == [
        "ZEC-USDT-SWAP",
        "SOL-USDT-SWAP",
        "XRP-USDT-SWAP",
        "HYPE-USDT-SWAP",
        "PEPE-USDT-SWAP",
    ]
    assert "SOXL-USDT-SWAP" not in picked


def test_quote_volume_24h_is_base_times_last():
    assert quote_volume_24h({"last": "2", "volCcy24h": "10"}) == 20.0


def test_overlay_roundtrip(tmp_path: Path, monkeypatch):
    from app.market import okx_monthly_universe as mod

    path = tmp_path / "okx_monthly_universe.json"
    monkeypatch.setattr(mod, "_UNIVERSE_OVERRIDE", path)
    snap = MonthlyUniverse(
        source_month="2026-11",
        universe=["ZEC-USDT-SWAP", "SOL-USDT-SWAP"],
        volumes=[{"instId": "ZEC-USDT-SWAP", "quoteVol": 1}],
        updated_at="2026-12-01T00:15:00Z",
    )
    save_monthly_universe(snap)
    loaded = load_monthly_universe()
    assert loaded is not None
    assert loaded.universe == snap.universe
    assert loaded.source_month == "2026-11"


def test_apply_bias_universe_only_touches_bias_profiles():
    bias = demo_config().model_copy(update={"entry_mode": "bias_sma", "universe": ["OLD-USDT-SWAP"]})
    other = demo_config().model_copy(update={"entry_mode": "pullback_on_rank", "universe": ["KEEP-USDT-SWAP"]})
    apply_bias_universe([bias, other], ["ZEC-USDT-SWAP", "SOL-USDT-SWAP"])
    assert bias.universe == ["ZEC-USDT-SWAP", "SOL-USDT-SWAP"]
    assert other.universe == ["KEEP-USDT-SWAP"]


def test_loader_uses_monthly_overlay(tmp_path: Path, monkeypatch):
    from app.config import loader
    from app.market import okx_monthly_universe as mod

    path = tmp_path / "okx_monthly_universe.json"
    monkeypatch.setattr(mod, "_UNIVERSE_OVERRIDE", path)
    loader._CONFIG_CACHE.clear()
    save_monthly_universe(
        MonthlyUniverse(
            source_month="2026-11",
            universe=["ZEC-USDT-SWAP", "SOL-USDT-SWAP", "XRP-USDT-SWAP", "HYPE-USDT-SWAP", "PEPE-USDT-SWAP"],
            volumes=[],
            updated_at="2026-12-01T00:15:00Z",
        )
    )
    cfg = loader.load_strategy_config(ROOT / "config" / "strategy.demo.yaml", "bias_cross")
    assert cfg.universe[0] == "ZEC-USDT-SWAP"
    assert "NEAR-USDT-SWAP" not in cfg.universe
    ribbon = loader.load_strategy_config(ROOT / "config" / "strategy.demo.yaml", "ribbon")
    assert "ZEC-USDT-SWAP" not in ribbon.universe
    loader._CONFIG_CACHE.clear()
