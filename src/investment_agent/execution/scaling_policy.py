"""How many positions the cash book may open, from settled cash.

Bob delegated this choice. It is configuration, not a change to the Risk
Engine thresholds or the $50 stop-risk cap.

- Settled cash under $25,000: one position, sized from the full settled pool
  by the existing risk rules.
- Settled cash at or above $25,000: up to two positions, 60% to rank #1 and
  40% to rank #2. Each is still capped by the $50 stop and the Risk Engine.
- The second buy may spend only settled cash that is left after the first
  buy. It cannot spend the first trade's same-day sale proceeds.
- If the book is already in the two-position regime and settled cash falls
  below $22,500, it returns to one position. Between $22,500 and $25,000 it
  stays at whichever side it was already on.
"""

from __future__ import annotations

import sqlite3

from investment_agent.account import get_setting, set_setting
from investment_agent.strategy import MAX_STOP_RISK_DOLLARS

SCALE_UP_SETTLED = 25_000.0
SCALE_DOWN_SETTLED = 22_500.0
RANK1_WEIGHT = 0.60
RANK2_WEIGHT = 0.40
SLOTS_SETTING = "scale_position_slots"


def decide_slots(settled_cash: float, previous_slots: int = 1) -> int:
    """Return 1 or 2. ``previous_slots`` supplies the hysteresis state."""
    settled = float(settled_cash)
    was_two = int(previous_slots) >= 2
    if was_two:
        return 2 if settled >= SCALE_DOWN_SETTLED else 1
    return 2 if settled >= SCALE_UP_SETTLED else 1


def slot_budgets(settled_cash: float, slots: int) -> list[float]:
    """Cash the book may plan to deploy, before the per-trade risk cap."""
    settled = max(float(settled_cash), 0.0)
    if int(slots) <= 1:
        return [round(settled, 2)]
    return [round(settled * RANK1_WEIGHT, 2), round(settled * RANK2_WEIGHT, 2)]


def second_buy_cash(settled_before: float, first_buy_cost: float) -> float:
    """Settled cash left for the second buy. Sale proceeds are not included."""
    return round(max(float(settled_before) - float(first_buy_cost), 0.0), 2)


def load_previous_slots(conn: sqlite3.Connection) -> int:
    raw = get_setting(conn, SLOTS_SETTING, "1").strip() or "1"
    try:
        return 2 if int(raw) >= 2 else 1
    except ValueError:
        return 1


def store_slots(conn: sqlite3.Connection, slots: int) -> None:
    set_setting(conn, SLOTS_SETTING, "2" if int(slots) >= 2 else "1")


def maybe_second_leg(
    conn: sqlite3.Connection,
    *,
    session_date: str,
    account_name: str,
    candidate: dict,
    bars: list,
    settled_before: float,
    first_buy_cost: float,
) -> dict:
    """Simulate rank #2 only from settled cash left after the first buy."""
    from investment_agent.execution.paper_ledger import apply_round_trip
    from investment_agent.execution.paper_runner import _resize_shares_for_cash
    from investment_agent.execution.paper_sim import simulate_round_trip_5m

    cash = second_buy_cash(settled_before, first_buy_cost)
    budget = min(slot_budgets(settled_before, 2)[1], cash)
    buy = float(candidate["limit_buy"])
    stop = float(candidate["stop"])
    shares, deploy = _resize_shares_for_cash(budget, buy, budget, stop=stop)
    if shares < 1 or not bars:
        return {"taken": False, "reason": "no_size_or_bars", "cash": cash, "budget": budget}
    sim = simulate_round_trip_5m(
        bars,
        buy=buy,
        sell=float(candidate["limit_sell"]),
        stop=stop,
        shares=shares,
        buy_fee=0.0,
        sell_fee=0.0,
        session_date=session_date,
    )
    if not (sim.get("filled") and sim.get("complete")):
        return {"taken": False, "reason": sim.get("scenario"), "cash": cash, "sim": sim}
    applied = apply_round_trip(
        conn,
        account_name=account_name,
        session_date_et=session_date,
        ticker=str(candidate["ticker"]),
        shares=shares,
        entry_price=float(sim["entry_price"]),
        exit_price=float(sim["exit_price"]),
        buy_fee=float(sim.get("buy_fee") or 0),
        sell_fee=float(sim.get("sell_fee") or 0),
        fill_ts=sim.get("fill_ts"),
        exit_ts=sim.get("exit_ts"),
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS paper_scale_legs (
          id INTEGER PRIMARY KEY,
          session_date_et TEXT NOT NULL,
          account_name TEXT NOT NULL,
          rank INTEGER NOT NULL,
          ticker TEXT,
          shares INTEGER,
          entry_price REAL,
          exit_price REAL,
          net_pnl REAL,
          UNIQUE(session_date_et, account_name, rank)
        )
        """
    )
    conn.execute(
        """
        INSERT INTO paper_scale_legs
          (session_date_et, account_name, rank, ticker, shares, entry_price, exit_price, net_pnl)
        VALUES (?, ?, 2, ?, ?, ?, ?, ?)
        ON CONFLICT(session_date_et, account_name, rank) DO UPDATE SET
          ticker = excluded.ticker,
          shares = excluded.shares,
          net_pnl = excluded.net_pnl
        """,
        (
            session_date[:10],
            account_name,
            str(candidate["ticker"]).upper(),
            shares,
            sim.get("entry_price"),
            sim.get("exit_price"),
            applied["net_pnl"],
        ),
    )
    return {
        "taken": True,
        "cash": cash,
        "budget": budget,
        "buy_cost": applied["buy_notional"],
        "net_pnl": applied["net_pnl"],
        "ticker": candidate["ticker"],
    }


def resolve_slots(conn: sqlite3.Connection, settled_cash: float) -> dict:
    previous = load_previous_slots(conn)
    slots = decide_slots(settled_cash, previous)
    store_slots(conn, slots)
    budgets = slot_budgets(settled_cash, slots)
    return {
        "previous_slots": previous,
        "slots": slots,
        "budgets": budgets,
        "max_stop_risk_dollars": MAX_STOP_RISK_DOLLARS,
        "scale_up_settled": SCALE_UP_SETTLED,
        "scale_down_settled": SCALE_DOWN_SETTLED,
        "weights": [RANK1_WEIGHT, RANK2_WEIGHT],
    }
