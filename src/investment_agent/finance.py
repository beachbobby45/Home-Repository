"""Financial model: fees, goal progress, month-end sweeps (v3)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

# Defaults from approved product spec v3 (Phase 1 operating model)
ORIGINAL_BASIS = 15_000.0
GOAL_ACCOUNT_VALUE = 5_000_000.0
# Robinhood US-listed stocks: $0 commission; regulatory sell fees are pennies.
# Legacy E*TRADE-style $7+$7 inflated targets/sims — do not use for RH paper/live.
DEFAULT_BUY_FEE = 0.0
DEFAULT_SELL_FEE = 0.0

# Robinhood regulatory sell-side fees (configurable; not commissions).
# SEC Section 31: $20.60 per $1,000,000 of sell notional. Not charged when the
# sale is $500 or less. Source: SEC fee rate used for this model's paper book.
SEC_FEE_PER_MILLION = 20.60
SEC_FEE_WAIVER_MAX_SALE = 500.0
# FINRA Trading Activity Fee: $0.000195 per share, capped at $9.79 per trade.
# Waived when the sell is 50 shares or fewer. Applies on sessions on/after
# 2027-01-01 (not on the 2026 paper window).
FINRA_TAF_PER_SHARE = 0.000195
FINRA_TAF_MAX = 9.79
FINRA_TAF_WAIVER_MAX_SHARES = 50
FINRA_TAF_EFFECTIVE = date(2027, 1, 1)
# Consolidated Audit Trail fee, per share, on sells.
CAT_FEE_PER_SHARE = 0.000003
DEFAULT_TAX_RESERVE_RATE = 0.25
DEFAULT_MGMT_SWEEP_RATE = 0.10
DEFAULT_TOTAL_SWEEP_RATE = DEFAULT_MGMT_SWEEP_RATE + DEFAULT_TAX_RESERVE_RATE

SWEEP_SCHEDULE_MONTHLY = "monthly"
SWEEP_SCHEDULE_ANNUAL = "annual"
DEFAULT_SWEEP_SCHEDULE = SWEEP_SCHEDULE_ANNUAL
VALID_SWEEP_SCHEDULES = frozenset({SWEEP_SCHEDULE_MONTHLY, SWEEP_SCHEDULE_ANNUAL})

# Scalable daily net profit target (v3.1 operating plan — superseded by split-lot model Inc 10)
DAILY_TARGET_BASE = 150.0  # at $10K basis
DAILY_TARGET_STEP = 50.0  # added per tier (legacy linear model)
DAILY_TARGET_EVERY = 5_000.0  # balance step between tiers (legacy)
DAILY_TARGET_MILESTONE_GOAL = 350.0  # legacy reference
DAILY_TARGET_MILESTONE_AT = 20_000.0

# Phase 1B split-lot production model
WEEKLY_PRODUCTION_OPPORTUNITIES = 3
LOT_BASE_SIZE = 10_000.0
LOT_SIZE_STEP = 5_000.0
LOT_DAILY_BASE = 150.0
LOT_DAILY_STEP = 50.0
# Empirical per-trade net target (Nov 2026 paper): ~1.50% of deploy
# ($5k→$75, $10k→$150, $15k→$225). Overrides the older $15k→$200 tier step.
TRADE_NET_TARGET_PCT = 1.50

# Tier threshold (equity) → virtual lot sizes (sum equals threshold at milestones)
# $5K first tranche matches paper / RH Deposit #1 (post-PDT plan).
TIER_LOT_STRUCTURES: dict[int, tuple[int, ...]] = {
    5_000: (5_000,),
    10_000: (10_000,),
    15_000: (15_000,),
    20_000: (10_000, 10_000),
    25_000: (10_000, 15_000),
    30_000: (15_000, 15_000),
    35_000: (15_000, 20_000),
    40_000: (20_000, 20_000),
    45_000: (20_000, 25_000),
    50_000: (25_000, 25_000),
    55_000: (25_000, 30_000),
    60_000: (30_000, 30_000),
}


@dataclass(frozen=True)
class PeriodEndSweep:
    """Sweeps applied only when period realized net profit is positive."""

    realized_net: float
    management_sweep: float
    tax_sweep: float
    total_sweep: float

    @property
    def applies(self) -> bool:
        return self.realized_net > 0


# Backward-compatible alias
MonthEndSweep = PeriodEndSweep


def round_trip_fees(
    buy_fee: float = DEFAULT_BUY_FEE,
    sell_fee: float = DEFAULT_SELL_FEE,
) -> float:
    return buy_fee + sell_fee


def _as_date(session_date: date | str | None) -> date | None:
    if session_date is None:
        return None
    if isinstance(session_date, date):
        return session_date
    try:
        return date.fromisoformat(str(session_date)[:10])
    except ValueError:
        return None


def regulatory_sell_fee(
    shares: int,
    sell_notional: float,
    *,
    session_date: date | str | None = None,
) -> float:
    """Robinhood regulatory fees on a sell. Buy commission is zero.

    SEC is skipped when ``sell_notional`` is at or below ``SEC_FEE_WAIVER_MAX_SALE``.
    FINRA TAF is skipped before ``FINRA_TAF_EFFECTIVE`` and when ``shares`` is at
    or below ``FINRA_TAF_WAIVER_MAX_SHARES``. CAT applies on every sell.
    Returned to 6 decimal places so the per-share CAT fee stays visible before
    the ledger rounds the round-trip net to cents.
    """
    qty = max(int(shares), 0)
    notional = max(float(sell_notional), 0.0)
    fee = 0.0
    if notional > SEC_FEE_WAIVER_MAX_SALE:
        fee += notional / 1_000_000.0 * SEC_FEE_PER_MILLION
    session = _as_date(session_date)
    if (
        session is not None
        and session >= FINRA_TAF_EFFECTIVE
        and qty > FINRA_TAF_WAIVER_MAX_SHARES
    ):
        fee += min(qty * FINRA_TAF_PER_SHARE, FINRA_TAF_MAX)
    fee += qty * CAT_FEE_PER_SHARE
    return round(fee, 6)


def sell_price_for_net_target(
    *,
    entry_price: float,
    shares: int,
    net_target: float,
    buy_fee: float = DEFAULT_BUY_FEE,
    sell_fee: float = DEFAULT_SELL_FEE,
) -> float:
    """Limit price where selling ``shares`` nets ``net_target`` after round-trip fees."""
    if entry_price <= 0 or shares <= 0 or net_target <= 0:
        return entry_price
    gross_needed = net_target + buy_fee + sell_fee
    return entry_price + gross_needed / shares


def target_move_pct(entry_price: float, target_price: float) -> float:
    if entry_price <= 0:
        return 0.0
    return ((target_price - entry_price) / entry_price) * 100.0


def goal_progress_pct(
    tradable_balance: float,
    goal: float = GOAL_ACCOUNT_VALUE,
) -> float:
    if goal <= 0:
        return 0.0
    return (tradable_balance / goal) * 100.0


def compute_period_end_sweep(
    realized_net: float,
    tax_rate: float = DEFAULT_TAX_RESERVE_RATE,
    mgmt_rate: float = DEFAULT_MGMT_SWEEP_RATE,
) -> PeriodEndSweep:
    """
    10% management + tax reserve on positive period realized net only.
    During the period, tradable cash is unchanged by this calculation;
    sweeps are applied at period-end on the trading account.
    """
    if realized_net <= 0:
        return PeriodEndSweep(
            realized_net=realized_net,
            management_sweep=0.0,
            tax_sweep=0.0,
            total_sweep=0.0,
        )
    mgmt = realized_net * mgmt_rate
    tax = realized_net * tax_rate
    return PeriodEndSweep(
        realized_net=realized_net,
        management_sweep=mgmt,
        tax_sweep=tax,
        total_sweep=mgmt + tax,
    )


def compute_month_end_sweep(
    monthly_realized_net: float,
    tax_rate: float = DEFAULT_TAX_RESERVE_RATE,
    mgmt_rate: float = DEFAULT_MGMT_SWEEP_RATE,
) -> PeriodEndSweep:
    """Backward-compatible wrapper for monthly sweep preview/apply."""
    return compute_period_end_sweep(monthly_realized_net, tax_rate=tax_rate, mgmt_rate=mgmt_rate)


def tradable_after_sweep(
    tradable_balance_before_sweep: float,
    sweep: PeriodEndSweep,
) -> float:
    return tradable_balance_before_sweep - sweep.total_sweep


def lot_daily_production(lot_size: float) -> float:
    """Net production for one virtual lot at TRADE_NET_TARGET_PCT of lot size.

    Keeps the validated ladder: $5K→$75, $10K→$150, $15K→$225, $20K→$300.
    (Older step model had $15K→$200; that understated the 1.50% empirical target.)
    """
    size = max(float(lot_size), 0.0)
    if size <= 0:
        return 0.0
    return round(size * (TRADE_NET_TARGET_PCT / 100.0), 2)


def position_notional(tradable_cash: float) -> float:
    """Cash used to size one position: the tier lot, never spare cash above it.

    A $14,889 account is the $10K tier. Sizing on all $14,889 spreads the $150
    tier goal into about a 1.0% price move, under the 1.5 reward-to-risk floor.
    The lot is $10,000, so the price target stays 1.50%.
    """
    cash = max(float(tradable_cash), 0.0)
    if cash <= 0:
        return 0.0
    return min(cash, float(tier_threshold_for_equity(cash)))


def tier_threshold_for_equity(
    equity: float,
    *,
    basis: float = ORIGINAL_BASIS,
) -> int:
    """Highest tier milestone at or below ``equity`` (ignores basis floor)."""
    _ = basis
    thresholds = sorted(TIER_LOT_STRUCTURES.keys())
    selected = thresholds[0]
    for threshold in thresholds:
        if equity >= threshold:
            selected = threshold
        else:
            break
    return selected


def split_lot_structure(
    equity: float,
    *,
    basis: float = ORIGINAL_BASIS,
) -> tuple[int, ...]:
    """Virtual lot breakdown for Capital Builder tier at ``equity``."""
    key = tier_threshold_for_equity(equity, basis=basis)
    return TIER_LOT_STRUCTURES[key]


def _format_lot_label(lot_size: int) -> str:
    if lot_size % 1000 == 0:
        return f"${lot_size // 1000}K"
    return f"${lot_size:,.0f}"


def capital_tier_detail(
    equity: float,
    *,
    basis: float = ORIGINAL_BASIS,
) -> dict:
    """Split-lot tier breakdown for dashboard and trade sizing."""
    lots = split_lot_structure(equity, basis=basis)
    lot_rows = [
        {"lot_size": lot, "daily_rate": lot_daily_production(lot)}
        for lot in lots
    ]
    daily = round(sum(row["daily_rate"] for row in lot_rows), 2)
    weekly = round(daily * WEEKLY_PRODUCTION_OPPORTUNITIES, 2)
    threshold = tier_threshold_for_equity(equity, basis=basis)
    return {
        "tier_threshold": threshold,
        "lot_structure": list(lots),
        "lots": lot_rows,
        "daily_production_target": daily,
        "trade_net_target": daily,
        "weekly_production_target": weekly,
        "weekly_opportunities": WEEKLY_PRODUCTION_OPPORTUNITIES,
        # One E*TRADE order at full tier deploy (virtual lots are accounting only).
        "structure_label": _format_lot_label(threshold),
        "virtual_lot_label": " + ".join(_format_lot_label(lot) for lot in lots),
        "per_opportunity_target": daily,
    }


def weekly_production_target(
    tradable_balance: float,
    *,
    basis: float = ORIGINAL_BASIS,
) -> float:
    """Weekly guidance = 3 × daily production at current tier."""
    return capital_tier_detail(tradable_balance, basis=basis)["weekly_production_target"]


def daily_profit_target(
    tradable_balance: float,
    *,
    base: float = DAILY_TARGET_BASE,
    step: float = DAILY_TARGET_STEP,
    every: float = DAILY_TARGET_EVERY,
    basis: float = ORIGINAL_BASIS,
) -> float:
    """
    Daily net production goal from split-lot tier (Phase 1B).

    Legacy linear args (base/step/every) are ignored — kept for call-site compatibility.
    """
    _ = (base, step, every)
    return capital_tier_detail(tradable_balance, basis=basis)["daily_production_target"]


def growth_plan_milestones(
    *,
    basis: float = 5_000.0,
    step_balance: float = DAILY_TARGET_EVERY,
    max_balance: float = 50_000.0,
) -> list[dict]:
    """Capital Builder tier table for dashboard growth reference ($5K → up)."""
    _ = step_balance
    rows: list[dict] = []
    for threshold in sorted(TIER_LOT_STRUCTURES.keys()):
        if threshold < basis or threshold > max_balance:
            continue
        detail = capital_tier_detail(float(threshold), basis=basis)
        rows.append(
            {
                "balance_at_least": float(threshold),
                "daily_target": detail["daily_production_target"],
                "trade_net_target": detail["trade_net_target"],
                "weekly_target": detail["weekly_production_target"],
                "lot_structure": detail["lot_structure"],
                "structure_label": detail["structure_label"],
                "virtual_lot_label": detail["virtual_lot_label"],
            }
        )
    return rows


def next_growth_tier(tradable_balance: float) -> dict:
    """Current tier production targets and the next milestone."""
    thresholds = sorted(TIER_LOT_STRUCTURES.keys())
    current_threshold = tier_threshold_for_equity(tradable_balance)
    current = capital_tier_detail(tradable_balance)
    idx = thresholds.index(current_threshold)
    if idx + 1 < len(thresholds):
        next_threshold = thresholds[idx + 1]
        nxt = capital_tier_detail(float(next_threshold))
        amount_to_next = max(round(next_threshold - tradable_balance, 2), 0.0)
    else:
        next_threshold = current_threshold
        nxt = current
        amount_to_next = 0.0
    return {
        "current_daily_target": current["daily_production_target"],
        "current_weekly_target": current["weekly_production_target"],
        "current_tier_balance": float(current_threshold),
        "current_tier_label": current["structure_label"],
        "current_lot_structure": current["lot_structure"],
        "next_balance": float(next_threshold),
        "next_daily_target": nxt["daily_production_target"],
        "next_weekly_target": nxt["weekly_production_target"],
        "amount_to_next_tier": amount_to_next,
        "weekly_opportunities": WEEKLY_PRODUCTION_OPPORTUNITIES,
        "milestone_daily_350_at": DAILY_TARGET_MILESTONE_AT,
    }
