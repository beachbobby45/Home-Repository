"""Tests for trade plan and planned trade validation."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.finance import sell_price_for_net_target
from investment_agent.trading_day import compute_trade_plan


def test_compute_trade_plan_growth_plan_150_net_at_10k():
    plan = compute_trade_plan(entry_price=100.0, deploy_dollar=10_000, net_target=150)
    # $50 / $0.75 stop = 66 shares. The 1.50% price is not the old $150 / 100 shares.
    assert plan["shares"] == 66
    assert plan["stop_price"] == 99.25
    assert plan["target_price"] == 101.50
    assert plan["target_pct"] == 1.5
    assert plan["net_target"] == 99.0
    assert plan["net_at_target"] == 99.0
    assert plan["fees_round_trip"] == 0.0
    assert plan["stop_risk_dollars"] <= 50
    assert plan["net_at_stop"] == -49.5


def test_compute_trade_plan_scales_pct_at_15k_150_bps():
    plan_10 = compute_trade_plan(entry_price=100.0, deploy_dollar=10_000, net_target=150)
    plan_15 = compute_trade_plan(entry_price=100.0, deploy_dollar=15_000, net_target=225)
    # Same 1.50% move at both tiers. At $100 the $50 cap binds both to 66 shares.
    assert plan_15["target_pct"] == plan_10["target_pct"] == 1.5
    assert plan_15["target_price"] == 101.50
    assert plan_15["stop_price"] == 99.25
    assert plan_15["shares"] == plan_10["shares"] == 66


def test_compute_trade_plan_updates_with_price():
    low = compute_trade_plan(entry_price=50.0, deploy_dollar=10_000, net_target=150)
    high = compute_trade_plan(entry_price=55.0, deploy_dollar=10_000, net_target=150)
    assert high["target_price"] > low["target_price"]
    assert high["shares"] < low["shares"]


def test_sell_price_for_net_target():
    px = sell_price_for_net_target(entry_price=72.79, shares=137, net_target=150)
    net = 137 * (px - 72.79)  # RH $0 round-trip fees
    assert abs(net - 150) < 0.05
