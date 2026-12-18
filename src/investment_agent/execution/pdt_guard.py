"""Cash-account entry guard.

The regulatory gate is settled cash (see ``settled_cash.settled_buy_allowed``).
FINRA Notice 26-10 replaced the pattern day trader rule effective 2026-06-04,
and that rule never applied to cash accounts.

A weekly filled-trade count remains only as an operator policy. It is off
unless ``OPERATOR_WEEKLY_DAY_TRADE_CAP`` is set to a positive integer
(the historical value was 5). A no-fill does not consume a slot.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# Legacy name kept for import compatibility; threshold no longer changes the cap.
PDT_EQUITY_THRESHOLD = 25_000.0
MAX_DAY_TRADES_PER_WEEK = 5
# Back-compat aliases
MAX_DAY_TRADES_BELOW_25K = MAX_DAY_TRADES_PER_WEEK
MAX_DAY_TRADES_AT_OR_ABOVE_25K = MAX_DAY_TRADES_PER_WEEK


def operator_weekly_cap() -> int | None:
    """Weekly filled-trade cap when the operator policy is on. Default off."""
    raw = os.getenv("OPERATOR_WEEKLY_DAY_TRADE_CAP", "off").strip().lower()
    if raw in {"", "off", "0", "none"}:
        return None
    try:
        cap = int(raw)
    except ValueError:
        return None
    return cap if cap > 0 else None


def max_day_trades_per_week(equity: float | None = None) -> int:
    """Labelled operator-policy cap. Equity does not change it. Default value is 5 when enabled."""
    _ = equity
    cap = operator_weekly_cap()
    return MAX_DAY_TRADES_PER_WEEK if cap is None else cap


def week_monday_et(session_date: date | str) -> date:
    """ISO-style week key: Monday of the calendar week containing ``session_date`` (ET)."""
    if isinstance(session_date, str):
        d = date.fromisoformat(session_date[:10])
    else:
        d = session_date
    return d - timedelta(days=d.weekday())


def _today_et() -> date:
    return datetime.now(ET).date()


def count_day_trades_in_week(
    conn: sqlite3.Connection,
    session_date: date | str,
    *,
    week_start: date | None = None,
) -> int:
    """Count recorded day trades in the calendar week of ``session_date``."""
    start = week_start or week_monday_et(session_date)
    end = start + timedelta(days=6)
    row = conn.execute(
        """
        SELECT COUNT(*) AS n FROM pdt_day_trades
        WHERE session_date_et >= ? AND session_date_et <= ?
        """,
        (start.isoformat(), end.isoformat()),
    ).fetchone()
    return int(row["n"] if row else 0)


def can_open_day_trade(
    conn: sqlite3.Connection,
    *,
    equity: float,
    session_date: date | str | None = None,
    settled_cash: float | None = None,
    reserved_cash: float = 0.0,
    order_cost: float | None = None,
    buying_power: float | None = None,
) -> dict:
    """Whether a new cash-account entry is allowed.

    Settled cash is the regulatory check when ``order_cost`` is provided.
    The weekly trade count applies only when the operator policy is enabled.
    """
    day = session_date or _today_et()
    if isinstance(day, str):
        day_s = day[:10]
        day_d = date.fromisoformat(day_s)
    else:
        day_s = day.isoformat()
        day_d = day

    cap = operator_weekly_cap()
    week_start = week_monday_et(day_d)
    used = count_day_trades_in_week(conn, day_d, week_start=week_start)
    policy_on = cap is not None
    remaining = None if cap is None else max(cap - used, 0)
    count_allowed = (not policy_on) or used < cap

    existing = conn.execute(
        "SELECT id FROM pdt_day_trades WHERE session_date_et = ?",
        (day_s,),
    ).fetchone()

    cash_block = None
    deployable = None
    if order_cost is not None and settled_cash is not None:
        from investment_agent.execution.settled_cash import settled_buy_allowed

        cash = settled_buy_allowed(
            settled=settled_cash,
            reserved=reserved_cash,
            order_cost=order_cost,
            buying_power=buying_power,
        )
        deployable = cash["deployable"]
        if not cash["allowed"]:
            cash_block = cash["reason"]

    count_block = None
    if policy_on and existing is not None:
        count_block = "day_trade_already_recorded_for_session"
    elif policy_on and not count_allowed:
        count_block = f"weekly_cap_reached_{cap}"

    reason = cash_block or count_block
    return {
        "allowed": reason is None,
        "reason": reason,
        "equity": float(equity),
        "cap": cap if cap is not None else MAX_DAY_TRADES_PER_WEEK,
        "operator_policy_enabled": policy_on,
        "used": used,
        "remaining": remaining,
        "deployable": deployable,
        "week_start_et": week_start.isoformat(),
        "session_date_et": day_s,
        "already_recorded_today": existing is not None,
        "regulatory_note": (
            "Regulatory gate is settled cash, not a day-trade count. "
            "FINRA Notice 26-10 replaced PDT effective 2026-06-04; PDT did not "
            "apply to cash accounts. OPERATOR_WEEKLY_DAY_TRADE_CAP is an "
            "operator policy and defaults to off."
        ),
    }


def record_day_trade(
    conn: sqlite3.Connection,
    *,
    session_date: date | str,
    ticker: str,
    equity_at_trade: float,
    broker_fill_id: str | None = None,
    notes: str | None = None,
) -> int:
    """Persist a completed day trade (call only after buy+sell same session)."""
    if isinstance(session_date, str):
        day_s = session_date[:10]
        day_d = date.fromisoformat(day_s)
    else:
        day_s = session_date.isoformat()
        day_d = session_date

    gate = can_open_day_trade(conn, equity=equity_at_trade, session_date=day_d)
    if gate["already_recorded_today"]:
        raise ValueError(f"Day trade already recorded for {day_s}")
    if gate["operator_policy_enabled"] and gate["used"] >= gate["cap"]:
        raise ValueError(
            f"Weekly day-trade cap {gate['cap']} already reached "
            f"(week {gate['week_start_et']})"
        )

    now = datetime.now(ET).replace(microsecond=0).isoformat()
    cur = conn.execute(
        """
        INSERT INTO pdt_day_trades
          (session_date_et, week_start_et, ticker, equity_at_trade, cap_at_trade,
           broker_fill_id, notes, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            day_s,
            week_monday_et(day_d).isoformat(),
            ticker.upper(),
            float(equity_at_trade),
            int(gate["cap"]),
            broker_fill_id,
            notes,
            now,
        ),
    )
    return int(cur.lastrowid)
