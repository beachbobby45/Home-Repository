"""Path-order counterfactuals stay off the live paper books."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.counterfactual_near_miss import (
    run_near_miss_counterfactuals,
    select_counterfactual_bars,
    simulate_path_order,
)
from investment_agent.db import init_db
from investment_agent.execution.paper_ledger import (
    ACCOUNT_ALL,
    ACCOUNT_GATE,
    ensure_paper_accounts,
    get_paper_balance,
)


def _bar(clock: str, open_: float, high: float, low: float, close: float) -> dict:
    return {
        "ts": f"2026-12-17T{clock}:00-05:00",
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": 1000,
    }


def _sim(bars):
    return simulate_path_order(
        bars,
        buy=100.0,
        target=101.50,
        stop=99.25,
        session_date="2026-12-17",
        notional=15_000.0,
    )


def test_valid_path_is_a_target_after_the_fill():
    result = _sim(
        [
            _bar("10:12", 100.40, 100.50, 99.80, 100.10),
            _bar("10:48", 100.20, 101.80, 100.10, 101.60),
        ]
    )
    assert result["status"] == "target"
    assert result["path_verified"] is True
    assert result["filled"] is True
    assert result["entry_ts"].startswith("2026-12-17T10:12")
    assert result["stop_risk_dollars"] <= 50.0


def test_gap_past_target_has_no_promotion_weight():
    result = _sim(
        [
            _bar("09:30", 102.00, 103.00, 101.70, 102.40),
            _bar("10:15", 102.20, 103.20, 101.80, 102.80),
        ]
    )
    assert result["status"] == "no_fill_gapped_past_entry"
    assert result["path_verified"] is False
    assert result["net_pnl"] == 0.0


def test_peak_before_the_buy_is_not_a_target():
    result = _sim(
        [
            _bar("10:05", 101.80, 102.40, 101.40, 101.90),
            _bar("11:10", 100.40, 100.70, 99.90, 100.20),
            _bar("11:20", 100.10, 100.30, 99.00, 99.20),
            _bar("13:00", 99.40, 102.00, 99.30, 101.70),
        ]
    )
    assert result["status"] == "stop"
    assert result["exit_reason"] == "stop"
    assert result["entry_ts"].startswith("2026-12-17T11:10")


def test_buy_then_stop_ignores_the_later_target():
    result = _sim(
        [
            _bar("10:20", 100.30, 100.40, 99.90, 100.05),
            _bar("10:35", 100.00, 100.10, 99.00, 99.10),
            _bar("13:00", 99.20, 102.00, 99.10, 101.80),
        ]
    )
    assert result["status"] == "stop"


def test_same_bar_stop_and_target_is_stop_first():
    result = _sim(
        [
            _bar("10:20", 100.40, 100.50, 99.90, 100.10),
            _bar("10:36", 100.10, 102.00, 99.00, 101.00),
        ]
    )
    assert result["status"] == "stop"


def test_touch_after_the_deadline_expires():
    result = _sim(
        [
            _bar("10:15", 101.00, 101.20, 100.80, 101.00),
            _bar("12:31", 100.40, 100.50, 99.80, 100.00),
        ]
    )
    assert result["status"] == "no_fill_expired"


def test_open_at_or_below_the_limit_does_not_fill():
    result = _sim(
        [
            _bar("10:10", 99.50, 100.20, 99.00, 99.80),
            _bar("15:55", 99.80, 100.00, 99.70, 99.90),
        ]
    )
    assert result["filled"] is False


def test_minute_bars_fall_back_to_five_minute():
    assert select_counterfactual_bars([{"ts": "1m"}], [{"ts": "5m"}])[1] == "1m"
    chosen, interval = select_counterfactual_bars([], [{"ts": "5m"}])
    assert interval == "5m"
    assert chosen[0]["ts"] == "5m"


def test_counterfactuals_do_not_touch_the_paper_books(tmp_path):
    conn = sqlite3.connect(init_db(tmp_path / "agent.db"))
    conn.row_factory = sqlite3.Row
    ensure_paper_accounts(conn, starting_cash=15_000)
    conn.execute(
        "UPDATE paper_balances SET settled_cash = 12345, equity = 12345 WHERE account_name = ?",
        (ACCOUNT_GATE,),
    )
    before_all = get_paper_balance(conn, ACCOUNT_ALL)["equity"]
    result = run_near_miss_counterfactuals(
        conn,
        "2026-12-17",
        [{"ticker": "NEAR", "cohort": "near_miss", "rank": 11, "buy": 100, "target": 101.5, "stop": 99.25}],
        {"NEAR": [_bar("10:12", 100.4, 100.5, 99.8, 100.1), _bar("10:48", 100.2, 101.8, 100.1, 101.6)]},
        bar_interval_by_ticker={"NEAR": "1m"},
    )
    assert result["isolated_from_paper_books"] is True
    assert get_paper_balance(conn, ACCOUNT_GATE)["equity"] == 12345
    assert get_paper_balance(conn, ACCOUNT_ALL)["equity"] == before_all
    gate_fills = conn.execute(
        "SELECT COUNT(*) AS n FROM paper_fills WHERE account_name = ?",
        (ACCOUNT_GATE,),
    ).fetchone()["n"]
    assert gate_fills == 0
    stored = conn.execute(
        "SELECT status, bar_interval FROM near_miss_counterfactuals WHERE ticker = 'NEAR'"
    ).fetchone()
    assert stored["status"] == "target"
    assert stored["bar_interval"] == "1m"
    conn.close()
