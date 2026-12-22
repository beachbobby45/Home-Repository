"""Pullback limit entry — buy in lower half of expected daily swing, sell at Growth Plan target."""

from __future__ import annotations

from datetime import time

from investment_agent.finance import (
    DEFAULT_BUY_FEE,
    DEFAULT_SELL_FEE,
    position_notional,
    round_trip_fees,
)
from investment_agent.strategy import STOP_PCT, size_position_at_entry

# Limit buy ≈ open minus this fraction of the 20d avg daily range (2–4% band).
PULLBACK_RANGE_FRACTION = 0.35
PULLBACK_MIN_PCT = 0.25
PULLBACK_MAX_PCT = 1.20
# v1 paper calibration (Oct 2026): extend past 11:30 — ~60% of #1 days never
# filled the pullback by 11:30 in the gated 30d study; keep same pullback math.
LIMIT_FILL_DEADLINE = time(12, 30)
LIMIT_FILL_DEADLINE_LABEL = "12:30 ET"


def pullback_pct_from_open(avg_range_pct: float) -> float:
    """Percent below session open for the limit buy."""
    if avg_range_pct <= 0:
        return PULLBACK_MIN_PCT
    raw = avg_range_pct * PULLBACK_RANGE_FRACTION
    return max(PULLBACK_MIN_PCT, min(raw, PULLBACK_MAX_PCT))


def limit_buy_price(session_open: float, avg_range_pct: float) -> float:
    if session_open <= 0:
        return 0.0
    pct = pullback_pct_from_open(avg_range_pct)
    return round(session_open * (1 - pct / 100), 2)


def dollar_confidence(dollar_hit_rate_pct: float) -> str:
    if dollar_hit_rate_pct >= 50.0:
        return "high"
    if dollar_hit_rate_pct >= 40.0:
        return "medium"
    return "low"


def compute_pullback_trade_plan(
    *,
    session_open: float,
    avg_range_pct: float,
    deploy_dollar: float,
    net_target: float | None = None,
    buy_fee: float = DEFAULT_BUY_FEE,
    sell_fee: float = DEFAULT_SELL_FEE,
    stop_pct: float = STOP_PCT,
) -> dict:
    """Limit buy in the lower part of the swing. Sell is 1.50% above that buy, stop 0.75% below.

    Shares use min(cash, tier lot), then the $50 stop-risk cap. The dollar
    result follows those shares. ``net_target`` does not set the sell price.
    """
    _ = (net_target, stop_pct)
    if session_open <= 0 or deploy_dollar <= 0:
        return {}
    pullback_pct = pullback_pct_from_open(avg_range_pct)
    entry = limit_buy_price(session_open, avg_range_pct)
    if entry <= 0:
        return {}
    sized = size_position_at_entry(entry, position_notional(deploy_dollar))
    if not sized:
        return {}
    shares = int(sized["shares"])
    est_high = session_open * (1 + (avg_range_pct / 2) / 100) if avg_range_pct > 0 else session_open * 1.015
    net_at_est_high = round(shares * (est_high - entry) - buy_fee - sell_fee, 2)
    return {
        "entry_mode": "pullback_limit",
        "session_open": round(session_open, 2),
        "pullback_pct": round(pullback_pct, 2),
        "limit_buy_price": entry,
        "entry_price": entry,
        "recommended_entry": entry,
        "limit_sell_price": sized["target_price"],
        "target_price": sized["target_price"],
        "stop_price": sized["stop_price"],
        "shares": shares,
        "recommended_shares": shares,
        "notional": sized["notional"],
        "sizing_notional": sized["sizing_notional"],
        "total_cost": round(float(sized["notional"]) + buy_fee, 2),
        "target_pct": sized["target_pct"],
        "stop_pct": sized["stop_pct"],
        "net_target": sized["net_target"],
        "net_at_target": round(float(sized["net_at_target"]) - buy_fee - sell_fee, 2),
        "net_at_stop": round(float(sized["net_at_stop"]) - buy_fee - sell_fee, 2),
        "estimated_net_at_typical_high": net_at_est_high,
        "fees_round_trip": round_trip_fees(buy_fee, sell_fee),
        "limit_fill_deadline_et": LIMIT_FILL_DEADLINE_LABEL,
        "skip_if_not_filled_by": LIMIT_FILL_DEADLINE_LABEL,
        "avg_range_pct": round(avg_range_pct, 2),
        "uncapped_shares": sized["uncapped_shares"],
        "stop_risk_dollars": sized["stop_risk_dollars"],
    }


def simulate_pullback_dollar_outcome(
    open_px: float,
    high: float,
    low: float,
    *,
    deploy_dollar: float,
    avg_range_pct: float,
    net_target: float | None = None,
    stop_pct: float = STOP_PCT,
    buy_fee: float = DEFAULT_BUY_FEE,
    sell_fee: float = DEFAULT_SELL_FEE,
) -> str:
    """Daily-bar sim: limit buy in pullback zone, then target/stop from fill price."""
    if open_px <= 0:
        return "invalid"
    entry = limit_buy_price(open_px, avg_range_pct)
    if entry <= 0:
        return "invalid"
    if low > entry:
        return "no_fill"
    _ = (net_target, buy_fee, sell_fee, stop_pct)
    sized = size_position_at_entry(entry, deploy_dollar)
    if not sized:
        return "invalid"
    target_px = float(sized["target_price"])
    stop_px = float(sized["stop_price"])
    if high >= target_px:
        return "target"
    if low <= stop_px:
        return "stop"
    return "neither"


def net_at_high_after_pullback_fill(
    open_px: float,
    high: float,
    low: float,
    *,
    deploy_dollar: float,
    avg_range_pct: float,
    buy_fee: float = DEFAULT_BUY_FEE,
    sell_fee: float = DEFAULT_SELL_FEE,
) -> float:
    """Net at day high if limit filled; else 0."""
    if open_px <= 0 or low <= 0:
        return 0.0
    entry = limit_buy_price(open_px, avg_range_pct)
    if low > entry:
        return 0.0
    sized = size_position_at_entry(entry, deploy_dollar)
    if not sized:
        return 0.0
    shares = int(sized["shares"])
    return round(shares * (high - entry) - buy_fee - sell_fee, 2)


def limit_fill_missed(
    *,
    limit_buy_price: float,
    session_low: float | None,
    as_of_time: time,
) -> bool:
    """True after the fill deadline if the session low never reached the limit buy."""
    if as_of_time <= LIMIT_FILL_DEADLINE:
        return False
    if limit_buy_price <= 0 or session_low is None:
        return False
    return session_low > limit_buy_price
