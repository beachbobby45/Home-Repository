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
