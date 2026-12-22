"""Deployable cash for a Robinhood cash account.

deployable = settled cash − cash reserved for pending buys.
Broker buying power is never deployable. Unsettled sale proceeds stay
unsettled until the next NYSE session (T+1).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from investment_agent.execution.paper_ledger import get_paper_balance

ET = ZoneInfo("America/New_York")

RESERVATION_SQL = """
CREATE TABLE IF NOT EXISTS paper_cash_reservations (
  id INTEGER PRIMARY KEY,
  account_name TEXT NOT NULL,
  session_date_et TEXT NOT NULL,
  amount REAL NOT NULL,
  reason TEXT NOT NULL,
  created_at TEXT NOT NULL,
  released_at TEXT,
  UNIQUE(account_name, session_date_et, reason)
);
"""


def _now() -> str:
    return datetime.now(ET).replace(microsecond=0).isoformat()


def ensure_reservation_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(RESERVATION_SQL)


def reserved_cash(conn: sqlite3.Connection, account_name: str) -> float:
    ensure_reservation_schema(conn)
    row = conn.execute(
        """
        SELECT COALESCE(SUM(amount), 0) AS n
        FROM paper_cash_reservations
        WHERE account_name = ? AND released_at IS NULL
        """,
        (account_name,),
    ).fetchone()
    return float(row["n"] if row else 0.0)


def deployable_cash(
    conn: sqlite3.Connection,
    account_name: str,
    *,
    buying_power: float | None = None,
) -> float:
    """Settled minus reserved. ``buying_power`` is accepted and ignored."""
    _ = buying_power
    settled = float(get_paper_balance(conn, account_name)["settled_cash"])
    return round(max(settled - reserved_cash(conn, account_name), 0.0), 2)


def reserve_pending_buy(
    conn: sqlite3.Connection,
    *,
    account_name: str,
    session_date_et: str,
    amount: float,
    reason: str = "pending_buy",
) -> None:
    ensure_reservation_schema(conn)
    now = _now()
    conn.execute(
        """
        INSERT INTO paper_cash_reservations
          (account_name, session_date_et, amount, reason, created_at, released_at)
        VALUES (?, ?, ?, ?, ?, NULL)
        ON CONFLICT(account_name, session_date_et, reason) DO UPDATE SET
          amount = excluded.amount,
          released_at = NULL
        """,
        (account_name, session_date_et[:10], round(float(amount), 2), reason, now),
    )


def release_reservation(
    conn: sqlite3.Connection,
    *,
    account_name: str,
    session_date_et: str,
    reason: str = "pending_buy",
) -> None:
    ensure_reservation_schema(conn)
    conn.execute(
        """
        UPDATE paper_cash_reservations
        SET released_at = ?
        WHERE account_name = ? AND session_date_et = ? AND reason = ? AND released_at IS NULL
        """,
        (_now(), account_name, session_date_et[:10], reason),
    )


def settled_buy_allowed(
    *,
    settled: float,
    reserved: float,
    order_cost: float,
    buying_power: float | None = None,
) -> dict[str, Any]:
    """Regulatory cash-account check. Buying power is not an input to the decision."""
    _ = buying_power
    deployable = round(float(settled) - float(reserved), 2)
    cost = round(float(order_cost), 2)
    allowed = cost > 0 and deployable + 1e-9 >= cost
    return {
        "allowed": allowed,
        "deployable": max(deployable, 0.0),
        "order_cost": cost,
        "reason": None if allowed else "insufficient_settled_cash",
        "regulatory_note": (
            "Cash account: deployable = settled cash − reserved pending buys. "
            "Broker buying power is not deployable. "
            "FINRA Notice 26-10 replaced the pattern day trader rule effective "
            "2026-06-04; that rule did not apply to cash accounts."
        ),
    }


def require_whole_shares(shares: float) -> int:
    """Reject a fractional share count. Whole shares only."""
    qty = float(shares)
    if qty < 0 or abs(qty - round(qty)) > 1e-9:
        raise ValueError(f"Whole shares only, got {shares}")
    return int(round(qty))
