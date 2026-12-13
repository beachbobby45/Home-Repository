"""Trading strategy constants (Product Spec v3)."""

from __future__ import annotations

TARGET_PCT = 1.50
STOP_PCT = 0.75
# Hard dollar stop-risk cap per paper fill (0.75% stop → share/deploy ceiling).
MAX_STOP_RISK_DOLLARS = 50.0
MAX_TRADES_PER_DAY = 2
ENTRY_DELAY_MINUTES = 30
STOP_DAY_AFTER_STOP = True
ENTRY_WINDOW_ET = "10:00–14:30"


def stop_price_from_entry(entry: float, stop_pct: float = STOP_PCT) -> float:
    """Strategy stop under entry (matches paper sizing / max-risk doc)."""
    return round(float(entry) * (1.0 - float(stop_pct) / 100.0), 2)


def max_shares_for_stop_risk(
    entry: float,
    *,
    stop: float | None = None,
    max_risk_dollars: float = MAX_STOP_RISK_DOLLARS,
    stop_pct: float = STOP_PCT,
) -> int:
    """Largest whole-share size so shares × (entry − stop) ≤ max_risk_dollars."""
    entry_px = float(entry)
    if entry_px <= 0 or max_risk_dollars <= 0:
        return 0
    stop_px = float(stop) if stop is not None else stop_price_from_entry(entry_px, stop_pct)
    per_share = entry_px - stop_px
    if per_share <= 0:
        return 0
    return int(max_risk_dollars / per_share)


def size_position_at_entry(entry_price: float, tradable_cash: float) -> dict:
    """Whole shares on min(cash, tier lot), with a fixed 1.50% target and 0.75% stop.

    The dollar target is shares × entry × 1.50% after the $50 stop-risk cap.
    It does not set the sell price. Returns {} when no whole share fits.
    """
    from investment_agent.finance import position_notional

    entry = float(entry_price)
    notional = position_notional(tradable_cash)
    if entry <= 0 or notional <= 0:
        return {}
    raw_shares = int(notional / entry)
    if raw_shares <= 0:
        return {}
    stop_px = stop_price_from_entry(entry, STOP_PCT)
    target_px = round(entry * (1.0 + TARGET_PCT / 100.0), 2)
    cap = max_shares_for_stop_risk(entry, stop=stop_px)
    shares = min(raw_shares, cap)
    if shares <= 0:
        return {}
    reward = round(target_px - entry, 4)
    risk = round(entry - stop_px, 4)
    dollar = round(shares * entry * (TARGET_PCT / 100.0), 2)
    return {
        "entry_price": round(entry, 2),
        "shares": shares,
        "recommended_shares": shares,
        "uncapped_shares": raw_shares,
        "sizing_notional": round(notional, 2),
        "notional": round(shares * entry, 2),
        "target_price": target_px,
        "limit_sell_price": target_px,
        "stop_price": stop_px,
        "target_pct": round((reward / entry) * 100.0, 2) if entry else 0.0,
        "stop_pct": STOP_PCT,
        "net_target": dollar,
        "net_at_target": dollar,
        "net_at_stop": round(shares * (stop_px - entry), 2),
        "reward_per_share": reward,
        "risk_per_share": risk,
        "stop_risk_dollars": round(shares * risk, 2),
    }

QUEUE_STATES = (
    "watching",
    "approved",
    "armed",
    "alert",
    "in_trade",
    "eod",
    "closed",
    "runner",
)

ACTIVE_QUEUE_STATES = ("watching", "approved", "armed", "alert", "in_trade", "eod", "runner")

# Queue states polled by intraday monitor (Phase 4)
MONITORED_STATES = ("armed", "alert", "in_trade", "eod")

ALERT_TYPES = (
    "TARGET_HIT",
    "STOP_HIT",
    "EOD_FLATTEN",
    "NEAR_TARGET",
    "NEAR_STOP",
)

# Indices used for regime — not primary trade candidates
REGIME_ONLY_TICKERS = frozenset({"SPY", "DIA", "QQQ"})

NEXT_STATE: dict[str, str | None] = {
    "watching": "approved",
    "approved": "armed",
    "armed": "alert",
    "alert": "in_trade",
    "in_trade": "eod",
    "eod": "closed",
    "closed": "runner",
    "runner": None,
}
