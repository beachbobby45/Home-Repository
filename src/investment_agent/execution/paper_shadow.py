"""Zero-capital shadow ledger for prep ranks #1, #2, and #3.

``paper_session_logs`` keeps one name per book per day. This table records a
simulated round-trip for each of the top three ranks without moving settled
cash. Fills use the honest paper rules and the gate book's share cap.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from investment_agent.execution.paper_ledger import PAPER_STARTING_CASH, get_paper_balance
from investment_agent.execution.paper_sim import (
    ENTRY_TYPE_STANDARD,
    simulate_round_trip_5m,
)

ET = ZoneInfo("America/New_York")
SHADOW_RANKS = (1, 2, 3)

SHADOW_SQL = """
CREATE TABLE IF NOT EXISTS paper_shadow_ranks (
  id INTEGER PRIMARY KEY,
  session_date_et TEXT NOT NULL,
  rank INTEGER NOT NULL,
  ticker TEXT,
  status TEXT NOT NULL,
  scenario TEXT,
  filled INTEGER NOT NULL DEFAULT 0,
  fill_ts TEXT,
  exit_ts TEXT,
  exit_reason TEXT,
  entry_price REAL,
  exit_price REAL,
  shares INTEGER,
  deploy REAL,
  net_pnl REAL,
  detail TEXT,
  payload_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(session_date_et, rank)
);
"""


def _now() -> str:
    return datetime.now(ET).replace(microsecond=0).isoformat()


def ensure_shadow_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SHADOW_SQL)


def candidates_from_selection(selection: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Prep ranks #1–#3 from a propose selection audit. Missing levels are skipped."""
    if not isinstance(selection, dict):
        return []
    rows = selection.get("scored") or []
    chosen: list[dict[str, Any]] = []
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            rank = int(row.get("rank") or 0)
        except (TypeError, ValueError):
            continue
        if rank not in SHADOW_RANKS or rank in seen:
            continue
        if not row.get("ticker") or row.get("limit_buy") is None:
            continue
        if row.get("limit_sell") is None or row.get("stop") is None:
            continue
        seen.add(rank)
        chosen.append(row)
    chosen.sort(key=lambda item: int(item["rank"]))
    return chosen


def _shares(entry: float, stop: float) -> tuple[int, float]:
    from investment_agent.execution.random_control import shares_for_gate_book

    return shares_for_gate_book(entry, stop, deploy=PAPER_STARTING_CASH)


def record_shadow_session(
    conn: sqlite3.Connection,
    *,
    session_date_et: str,
    names: list[dict[str, Any]],
    bars_for: Callable[[str], list[dict]],
    minute_bars_for: Callable[[str], list[dict] | None] | None = None,
    as_of_et: datetime | None = None,
    entry_type: str = ENTRY_TYPE_STANDARD,
) -> dict[str, Any]:
    """Simulate ranks #1–#3 and store the outcome. Does not touch cash balances."""
    ensure_shadow_schema(conn)
    day = session_date_et[:10]
    before = {
        name: (
            float(get_paper_balance(conn, name)["equity"]),
            float(get_paper_balance(conn, name)["settled_cash"]),
        )
        for name in ("gate_approved", "all_signals")
    }
    written: list[dict[str, Any]] = []
    now = _now()
    for name in candidates_from_selection({"scored": names}):
        rank = int(name["rank"])
        ticker = str(name["ticker"]).upper()
        buy = float(name["limit_buy"])
        sell = float(name["limit_sell"])
        stop = float(name["stop"])
        shares, deploy = _shares(buy, stop)
        if shares < 1:
            row = {
                "status": "skipped_size",
                "scenario": "zero_shares",
                "filled": 0,
                "net_pnl": None,
                "detail": "Stop-risk cap left zero shares",
            }
            sim: dict[str, Any] = {}
        else:
            minutes = minute_bars_for(ticker) if minute_bars_for else None
            sim = simulate_round_trip_5m(
                bars_for(ticker),
                buy=buy,
                sell=sell,
                stop=stop,
                shares=shares,
                buy_fee=0.0,
                sell_fee=0.0,
                as_of_et=as_of_et,
                entry_type=str(name.get("entry_type") or entry_type),
                minute_bars=minutes,
                session_date=day,
            )
            row = {
                "status": "complete" if sim.get("complete") else "in_progress",
                "scenario": sim.get("scenario"),
                "filled": 1 if sim.get("filled") else 0,
                "net_pnl": sim.get("net_pnl"),
                "detail": sim.get("detail"),
            }
        payload = {"sim": sim, "name": {k: name.get(k) for k in ("rank", "ticker", "limit_buy", "limit_sell", "stop")}}
        conn.execute(
            """
            INSERT INTO paper_shadow_ranks (
              session_date_et, rank, ticker, status, scenario, filled, fill_ts, exit_ts,
              exit_reason, entry_price, exit_price, shares, deploy, net_pnl, detail,
              payload_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_date_et, rank) DO UPDATE SET
              ticker = excluded.ticker,
              status = excluded.status,
              scenario = excluded.scenario,
              filled = excluded.filled,
              fill_ts = excluded.fill_ts,
              exit_ts = excluded.exit_ts,
              exit_reason = excluded.exit_reason,
              entry_price = excluded.entry_price,
              exit_price = excluded.exit_price,
              shares = excluded.shares,
              deploy = excluded.deploy,
              net_pnl = excluded.net_pnl,
              detail = excluded.detail,
              payload_json = excluded.payload_json,
              updated_at = excluded.updated_at
            """,
            (
                day,
                rank,
                ticker,
                row["status"],
                row.get("scenario"),
                row["filled"],
                sim.get("fill_ts"),
                sim.get("exit_ts"),
                sim.get("exit_reason"),
                sim.get("entry_price"),
                sim.get("exit_price"),
                shares,
                deploy,
                row.get("net_pnl"),
                row.get("detail"),
                json.dumps(payload),
                now,
                now,
            ),
        )
        written.append({"rank": rank, "ticker": ticker, **row})
    after = {
        name: (
            float(get_paper_balance(conn, name)["equity"]),
            float(get_paper_balance(conn, name)["settled_cash"]),
        )
        for name in before
    }
    return {
        "ok": True,
        "session_date_et": day,
        "recorded": len(written),
        "rows": written,
        "capital_unchanged": before == after,
    }


def list_shadow_rows(
    conn: sqlite3.Connection,
    *,
    since: str | None = None,
    limit: int = 300,
) -> list[dict[str, Any]]:
    ensure_shadow_schema(conn)
    sql = "SELECT * FROM paper_shadow_ranks WHERE 1=1"
    params: list[Any] = []
    if since:
        sql += " AND session_date_et >= ?"
        params.append(since[:10])
    sql += " ORDER BY session_date_et DESC, rank LIMIT ?"
    params.append(int(limit))
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def shadow_rank_report(
    conn: sqlite3.Connection,
    *,
    since: str = "2026-10-20",
) -> dict[str, Any]:
    """Performance by prep rank. No-fills are not treated as $0 expectancy."""
    rows = list_shadow_rows(conn, since=since, limit=500)
    by_rank: dict[str, Any] = {}
    for rank in SHADOW_RANKS:
        group = [row for row in rows if int(row["rank"]) == rank]
        fills = [row for row in group if row.get("filled") and row.get("net_pnl") is not None]
        nets = [float(row["net_pnl"]) for row in fills]
        no_fills = [
            row
            for row in group
            if not row.get("filled") and str(row.get("scenario") or "").startswith("no_fill")
        ]
        wins = sum(1 for net in nets if net > 0)
        by_rank[str(rank)] = {
            "rank": rank,
            "sessions": len(group),
            "fills": len(fills),
            "no_fills": len(no_fills),
            "wins": wins,
            "win_rate": round(wins / len(fills), 4) if fills else None,
            "expectancy_per_fill": round(sum(nets) / len(nets), 4) if nets else None,
            "total_net_pnl": round(sum(nets), 2) if nets else 0.0,
            "latest_ticker": group[0]["ticker"] if group else None,
        }
    return {
        "ok": True,
        "since": since,
        "capital": "zero — shadow rows do not change settled cash",
        "by_rank": by_rank,
        "rows": rows[:30],
    }
