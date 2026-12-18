"""Rolling watchlist suggestions never auto-swap the approved Top-10."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import init_db
from investment_agent.rolling_watchlist import (
    STATE_PINNED,
    active_tickers,
    approve_watchlist_suggestion,
    dismiss_watchlist_suggestion,
    list_suggestions,
    list_watchlist,
    update_rolling_watchlist_state,
)


def _conn(tmp_path):
    conn = sqlite3.connect(init_db(tmp_path / "agent.db"))
    conn.row_factory = sqlite3.Row
    return conn


def _eval(ticker: str, *, state: str, score: float, passed: bool = True, failed: int = 0, stage0: bool = True, rank: int = 1):
    return {
        "ticker": ticker,
        "desired_state": state,
        "rank": rank,
        "mtf_score": score,
        "passed": passed,
        "timeframes_failed": failed,
        "stage0_pass": stage0,
        "pinned": False,
        "avg_range_pct": 4.0,
    }


def _book():
    rows = [_eval(f"A{i}", state="active_top10", score=90 - i, rank=i) for i in range(1, 11)]
    rows.append(_eval("NEAR", state="near_miss", score=70, rank=11))
    return rows


def _seed_expectancy(conn, ticker: str, net: float, sessions: int = 12):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS near_miss_counterfactuals (
          id INTEGER PRIMARY KEY,
          session_date_et TEXT NOT NULL,
          ticker TEXT NOT NULL,
          cohort TEXT NOT NULL,
          rank INTEGER,
          status TEXT NOT NULL,
          path_verified INTEGER NOT NULL DEFAULT 0,
          filled INTEGER NOT NULL DEFAULT 0,
          entry_price REAL,
          exit_price REAL,
          exit_reason TEXT,
          shares INTEGER,
          net_pnl REAL,
          entry_ts TEXT,
          exit_ts TEXT,
          bar_interval TEXT,
          detail TEXT,
          created_at TEXT NOT NULL,
          UNIQUE(session_date_et, ticker)
        );
        """
    )
    for offset in range(sessions):
        day = f"2026-11-{offset + 1:02d}"
        conn.execute(
            """
            INSERT INTO near_miss_counterfactuals (
              session_date_et, ticker, cohort, status, path_verified, filled, net_pnl, created_at
            ) VALUES (?, ?, 'near_miss', 'target', 1, 1, ?, '2026-12-01T00:00:00-05:00')
            """,
            (day, ticker, net),
        )


def test_three_sessions_suggest_and_ten_replays_do_not_swap(tmp_path):
    conn = _conn(tmp_path)
    first = update_rolling_watchlist_state(conn, _book(), session_date="2026-12-01")
    seeded = list(first["active_top10"])
    assert seeded == [f"A{i}" for i in range(1, 11)]
    for _ in range(10):
        again = update_rolling_watchlist_state(conn, _book(), session_date="2026-12-01")
        assert again["active_top10"] == seeded
        assert again["auto_swap"] is False
    assert list_suggestions(conn) == []
    update_rolling_watchlist_state(conn, _book(), session_date="2026-12-02")
    assert list_suggestions(conn) == []
    _seed_expectancy(conn, "NEAR", 25.0)
    _seed_expectancy(conn, "A10", -5.0)
    third = update_rolling_watchlist_state(conn, _book(), session_date="2026-12-03")
    assert third["active_top10"] == seeded
    pending = list_suggestions(conn)
    assert len(pending) == 1
    assert pending[0]["action"] == "promote"
    assert pending[0]["ticker"] == "NEAR"
    assert pending[0]["status"] == "pending"
    conn.close()


def test_approve_swaps_and_dismiss_does_not(tmp_path):
    conn = _conn(tmp_path)
    update_rolling_watchlist_state(conn, _book(), session_date="2026-12-01")
    update_rolling_watchlist_state(conn, _book(), session_date="2026-12-02")
    _seed_expectancy(conn, "NEAR", 25.0)
    _seed_expectancy(conn, "A10", -5.0)
    update_rolling_watchlist_state(conn, _book(), session_date="2026-12-03")
    suggestion = list_suggestions(conn)[0]
    before = active_tickers(conn)
    dismissed = dismiss_watchlist_suggestion(conn, int(suggestion["id"]) + 999)
    assert dismissed["ok"] is False
    # Recreate a second pending by approving nothing: dismiss this one first on a copy.
    dismissed = dismiss_watchlist_suggestion(conn, int(suggestion["id"]))
    assert dismissed["membership_unchanged"] is True
    assert active_tickers(conn) == before
    assert list_suggestions(conn, status="pending") == []

    update_rolling_watchlist_state(conn, _book(), session_date="2026-12-04")
    update_rolling_watchlist_state(conn, _book(), session_date="2026-12-05")
    update_rolling_watchlist_state(conn, _book(), session_date="2026-12-06")
    pending = list_suggestions(conn, status="pending")
    assert pending
    approved = approve_watchlist_suggestion(conn, int(pending[0]["id"]))
    assert approved["ok"] is True
    assert approved["auto_swap"] is False
    assert "NEAR" in approved["active_top10"]
    assert approved["demoted"] == "A10"
    assert "A10" not in approved["active_top10"]
    conn.close()


def test_special_watch_pin_survives_retirement(tmp_path):
    conn = _conn(tmp_path)
    rows = _book()
    rows.append(_eval("PIN", state="active_top10", score=10, rank=12))
    update_rolling_watchlist_state(
        conn,
        rows,
        session_date="2026-12-01",
        special_watch=["PIN"],
    )
    assert any(row["ticker"] == "PIN" and row["pinned"] for row in list_watchlist(conn))
    failing = []
    for row in rows:
        if row["ticker"] == "PIN":
            failing.append({**row, "passed": False, "timeframes_failed": 3, "stage0_pass": False, "mtf_score": 1})
        else:
            failing.append(row)
    _seed_expectancy(conn, "PIN", -20.0)
    _seed_expectancy(conn, "NEAR", 30.0)
    for day in ("2026-12-02", "2026-12-03", "2026-12-04"):
        update_rolling_watchlist_state(conn, failing, session_date=day, special_watch=["PIN"])
    retire = [row for row in list_suggestions(conn) if row["ticker"] == "PIN" and row["action"] == "retire"]
    assert retire
    result = approve_watchlist_suggestion(conn, int(retire[0]["id"]))
    assert "PIN" not in result["active_top10"]
    pinned = next(row for row in list_watchlist(conn) if row["ticker"] == "PIN")
    assert pinned["pinned"] is True
    assert pinned["state"] == STATE_PINNED
    conn.close()
