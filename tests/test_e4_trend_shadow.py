"""E4 Higher-Low Trend paper shadow, isolated from the other books."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from investment_agent.dashboard.app import app
from investment_agent.db import init_db
from investment_agent.e4_trend_shadow import (
    ACCOUNT_E4,
    E4_MAX_STOP_RISK,
    E4_MIN_REWARD_RISK,
    find_e4_signals,
    load_e4_session_universe,
    run_e4_trend_shadow_for_session,
    save_e4_universe,
    simulate_e4_session,
)
from investment_agent.execution.paper_ledger import (
    ACCOUNT_ALL,
    ACCOUNT_GATE,
    ensure_paper_accounts,
    get_paper_balance,
)
from investment_agent.execution.paper_runner import run_paper_tick
from investment_agent.mtf_screener import attach_mtf_to_handoff, run_mtf_shadow_cycle
from investment_agent.rolling_watchlist import (
    list_suggestions,
    update_rolling_watchlist_state,
)
from investment_agent.strategy import MAX_STOP_RISK_DOLLARS, STOP_PCT, TARGET_PCT


def _bar(
    clock: str,
    open_: float,
    high: float,
    low: float,
    close: float,
    *,
    volume: float = 1000,
    day: str = "2026-12-17",
) -> dict:
    return {
        "ts": f"{day}T{clock}:00-05:00",
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


def _session(*, entry_open: float = 100.0, entry_high: float = 100.2, day: str = "2026-12-17") -> list[dict]:
    bars = [
        _bar("09:30", 100.0, 100.4, 99.9, 100.3, day=day),
        _bar("09:35", 100.3, 100.8, 100.2, 100.7, day=day),
        _bar("09:40", 100.7, 101.2, 100.6, 101.1, day=day),
        _bar("09:45", 101.1, 101.6, 101.0, 101.5, day=day),
        _bar("09:50", 101.5, 102.0, 101.4, 101.9, day=day),
        _bar("09:55", 101.9, 102.4, 101.8, 102.3, day=day),
        _bar("10:00", 102.3, 102.8, 102.2, 102.7, day=day),
        _bar("10:05", 102.7, 103.1, 102.6, 103.0, day=day),
        _bar("10:10", 103.0, 103.05, 102.4, 102.5, day=day),
        _bar("10:15", 102.5, 103.4, 102.45, 103.2, day=day),
        _bar("10:20", entry_open, entry_high, entry_open - 0.1, entry_open + 0.05, day=day),
        _bar("11:00", entry_open, entry_open * 1.02, entry_open * 0.998, entry_open * 1.01, day=day),
        _bar("15:55", entry_open, entry_open + 0.2, entry_open - 0.1, entry_open, day=day),
    ]
    return bars


def test_signal_uses_the_next_bar_open_and_the_risk_cap():
    bars = _session(entry_open=100.0, entry_high=999.0)
    trades = simulate_e4_session({"AAA": bars}, ["AAA"], session_date="2026-12-17", settled_cash=15_000)
    assert trades
    trade = trades[0]
    assert trade["entry_ts"].endswith("10:20:00-05:00")
    assert trade["entry_price"] > 100.0
    assert trade["entry_price"] < 101.0
    assert trade["shares"] * (trade["planned_entry"] - trade["stop_price"]) <= E4_MAX_STOP_RISK + 1e-6
    assert trade["planned_risk_dollars"] <= 50.0
    assert trade["reward_risk"] >= E4_MIN_REWARD_RISK
    assert trade["shares"] == min(int(15_000 / 100.0), int(50.0 / (100.0 - 99.0)))
    assert trade["exit_reason"] in {"target", "stop", "eod_flatten"}
    assert trade["signal_json"]["confirmation_ts"].endswith("10:15:00-05:00")


def test_three_red_bars_or_a_red_day_do_not_signal():
    red_day = _session()
    red_day[9] = _bar("10:15", 102.5, 103.4, 102.45, 99.0)
    assert find_e4_signals(_prepared(red_day)) == []
    three_red = _session()
    three_red[7] = _bar("10:05", 103.2, 103.3, 102.7, 102.8)
    three_red[8] = _bar("10:10", 102.8, 102.9, 102.3, 102.4)
    three_red.insert(9, _bar("10:15", 102.4, 102.45, 102.0, 102.1))
    # The old confirmation is now later; the inserted bar makes three reds before it.
    prepared = _prepared(three_red)
    signals = find_e4_signals(prepared)
    assert all(signal["red_bars"] <= 2 for signal in signals)
    for signal in signals:
        assert signal["confirmation_index"] != 10 or prepared[9]["close"] >= prepared[9]["open"]


def test_max_two_trades_and_books_stay_isolated(tmp_path):
    conn = sqlite3.connect(init_db(tmp_path / "agent.db"))
    conn.row_factory = sqlite3.Row
    ensure_paper_accounts(conn, starting_cash=15_000)
    conn.execute(
        "UPDATE paper_balances SET equity = 11111, settled_cash = 11111 WHERE account_name = ?",
        (ACCOUNT_GATE,),
    )
    conn.execute(
        "UPDATE paper_balances SET equity = 22222, settled_cash = 22222 WHERE account_name = ?",
        (ACCOUNT_ALL,),
    )
    save_e4_universe(conn, ["AAA", "BBB", "CCC", "DDD", "EEE"], session_date="2026-12-17")
    bars = _session(entry_open=100.0)
    result = run_e4_trend_shadow_for_session(
        conn,
        session_date_et="2026-12-17",
        bars_by_ticker={"AAA": bars, "BBB": bars, "CCC": bars},
        force_complete=True,
        fetch_bars=lambda *_args: [],
    )
    assert result["paper_only"] is True
    assert len(result["trades"]) == 2
    assert get_paper_balance(conn, ACCOUNT_GATE)["equity"] == 11111
    assert get_paper_balance(conn, ACCOUNT_ALL)["equity"] == 22222
    e4 = get_paper_balance(conn, ACCOUNT_E4)
    assert e4["equity"] != 11111
    report = result["report"]
    assert report["starting_equity"] == 15_000
    assert report["curve"][0]["equity"] == 15_000
    assert "win_rate" in report and "profit_factor" in report and "max_drawdown_pct" in report
    text = (ROOT / "src/investment_agent/e4_trend_shadow.py").read_text(encoding="utf-8")
    assert "place_equity_order" not in text
    assert "place_option_order" not in text
    conn.close()


def test_guardrails_and_dashboard_routes(tmp_path):
    assert TARGET_PCT == 1.50
    assert STOP_PCT == 0.75
    assert MAX_STOP_RISK_DOLLARS == 50.0
    conn = sqlite3.connect(init_db(tmp_path / "agent.db"))
    conn.row_factory = sqlite3.Row
    update_rolling_watchlist_state(
        conn,
        [
            {
                "ticker": "AAA",
                "desired_state": "active_top10",
                "rank": 1,
                "mtf_score": 80,
                "passed": True,
                "timeframes_failed": 0,
                "stage0_pass": True,
            },
            {
                "ticker": "NEAR",
                "desired_state": "near_miss",
                "rank": 11,
                "mtf_score": 70,
                "passed": True,
                "timeframes_failed": 0,
                "stage0_pass": True,
            },
        ],
        session_date="2026-12-01",
    )
    for day in ("2026-12-02", "2026-12-03"):
        update_rolling_watchlist_state(
            conn,
            [
                {
                    "ticker": "AAA",
                    "desired_state": "active_top10",
                    "rank": 1,
                    "mtf_score": 80,
                    "passed": True,
                    "timeframes_failed": 0,
                    "stage0_pass": True,
                },
                {
                    "ticker": "NEAR",
                    "desired_state": "near_miss",
                    "rank": 11,
                    "mtf_score": 70,
                    "passed": True,
                    "timeframes_failed": 0,
                    "stage0_pass": True,
                },
            ],
            session_date=day,
        )
    conn.execute(
        """
        INSERT INTO near_miss_counterfactuals (
          session_date_et, ticker, cohort, status, path_verified, filled, net_pnl, created_at
        ) VALUES (?, ?, 'near_miss', 'target', 1, 1, ?, '2026-12-01T00:00:00-05:00')
        """,
        ("2026-11-01", "AAA", -1),
    )
    # Ten sessions are required. Seed them, then one more update emits the suggestion.
    for offset in range(12):
        conn.execute(
            """
            INSERT INTO near_miss_counterfactuals (
              session_date_et, ticker, cohort, status, path_verified, filled, net_pnl, created_at
            ) VALUES (?, 'NEAR', 'near_miss', 'target', 1, 1, 12, '2026-12-01T00:00:00-05:00')
            """,
            (f"2026-10-{offset + 1:02d}",),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO near_miss_counterfactuals (
              session_date_et, ticker, cohort, status, path_verified, filled, net_pnl, created_at
            ) VALUES (?, 'AAA', 'active_top10', 'stop', 1, 1, -4, '2026-12-01T00:00:00-05:00')
            """,
            (f"2026-10-{offset + 1:02d}",),
        )
    update_rolling_watchlist_state(
        conn,
        [
            {
                "ticker": "AAA",
                "desired_state": "active_top10",
                "rank": 1,
                "mtf_score": 10,
                "passed": True,
                "timeframes_failed": 0,
                "stage0_pass": True,
            },
            {
                "ticker": "NEAR",
                "desired_state": "near_miss",
                "rank": 11,
                "mtf_score": 70,
                "passed": True,
                "timeframes_failed": 0,
                "stage0_pass": True,
            },
        ],
        session_date="2026-12-04",
    )
    cycle_conn = conn
    suggestion = list_suggestions(cycle_conn)[0]
    conn.commit()
    attach_mtf_to_handoff(
        conn,
        {
            "screener_mode": "mtf_shadow",
            "session_date_et": "2026-12-17",
            "tiers": {
                "deep_tier_top10": ["AAA"],
                "light_tier_20": ["NEAR"],
                "near_miss_tickers": ["NEAR"],
                "pinned_special_watch": ["NVDA"],
            },
            "mtf_scores": [
                {
                    "ticker": "AAA",
                    "rank": 1,
                    "mtf_score": 80,
                    "timeframes": {"5m": {"passed": True, "hit_rate": 1}},
                }
            ],
            "pending_suggestions_count": 1,
            "e4_universe": ["AAA"],
        },
        db_path=tmp_path / "agent.db",
    )
    conn.commit()

    def fake_connect():
        opened = sqlite3.connect(tmp_path / "agent.db")
        opened.row_factory = sqlite3.Row
        return opened

    with patch("investment_agent.dashboard.app.connect", fake_connect):
        with patch("investment_agent.dashboard.app.init_db", lambda: tmp_path / "agent.db"):
            client = TestClient(app)
            screen = client.get("/api/screener/mtf")
            assert screen.status_code == 200
            body = screen.json()
            assert body["screener_mode"] == "mtf_shadow"
            assert body["deep_tier_top10"] == ["AAA"]
            assert body["light_tier_20"] == ["NEAR"]
            assert "NVDA" in body["pinned_special_watch"]
            suggestions = client.get("/api/watchlist/suggestions")
            assert suggestions.status_code == 200
            assert suggestions.json()["suggestions"]
            suggestion_id = suggestions.json()["suggestions"][0]["id"]
            dismissed = client.post(f"/api/watchlist/suggestions/{suggestion_id}/dismiss")
            assert dismissed.status_code == 200
            assert dismissed.json()["membership_unchanged"] is True
            assert client.get("/api/watchlist/suggestions").json()["suggestions"] == []
            e4 = client.get("/api/paper/e4")
            assert e4.status_code == 200
            assert e4.json()["account"] == "e4_trend_shadow"
            assert e4.json()["paper_only"] is True
            page = client.get("/")
            assert page.status_code == 200
            assert "E4 Higher-Low Trend shadow" in page.text
            assert "Pending watchlist suggestions" in page.text
            assert "Multi-timeframe 3%–5% screen" in page.text
    # The dismissed suggestion is gone. Approve path is covered on a fresh pending row.
    assert suggestion["ticker"] == "NEAR"
    conn.close()


def _e4_book_snapshot(conn: sqlite3.Connection) -> dict:
    trades = [
        dict(row)
        for row in conn.execute(
            """
            SELECT session_date_et, ticker, entry_ts, exit_ts, entry_price, exit_price,
                   shares, exit_reason, net_pnl
            FROM e4_shadow_trades
            ORDER BY id
            """
        ).fetchall()
    ]
    fills = [
        dict(row)
        for row in conn.execute(
            """
            SELECT session_date_et, ticker, side, qty, price, fee, filled_at
            FROM paper_fills
            WHERE account_name = ?
            ORDER BY id
            """,
            (ACCOUNT_E4,),
        ).fetchall()
    ]
    balance = dict(
        conn.execute(
            """
            SELECT settled_cash, unsettled_cash, equity
            FROM paper_balances WHERE account_name = ?
            """,
            (ACCOUNT_E4,),
        ).fetchone()
    )
    return {"trades": trades, "fills": fills, "balance": balance}


def test_completed_session_stays_frozen_after_universe_rotation(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    day = "2026-12-21"
    monday = ["GNRC", "GLW", "CEG", "NVT", "KMX"]
    tuesday = ["VST", "DRAM", "IESC", "GNRC", "GLW"]
    conn = sqlite3.connect(init_db(tmp_path / "agent.db"))
    conn.row_factory = sqlite3.Row
    ensure_paper_accounts(conn, starting_cash=15_000)
    save_e4_universe(conn, monday, session_date=day)
    bars = _session(entry_open=100.0, day=day)
    closed = run_e4_trend_shadow_for_session(
        conn,
        session_date_et=day,
        bars_by_ticker={ticker: bars for ticker in monday},
        as_of_et=datetime(2026, 12, 21, 16, 6, tzinfo=et),
        force_complete=True,
        fetch_bars=lambda *_args: [],
    )
    assert closed["frozen"] is False
    assert closed["universe"] == monday
    assert any(trade["ticker"] == "CEG" or trade["ticker"] == "GNRC" for trade in closed["trades"])
    before = _e4_book_snapshot(conn)
    assert before["trades"]
    assert before["fills"]
    save_e4_universe(conn, tuesday, session_date="2026-12-22")
    evening = run_e4_trend_shadow_for_session(
        conn,
        session_date_et=day,
        bars_by_ticker={ticker: bars for ticker in tuesday},
        as_of_et=datetime(2026, 12, 21, 20, 0, tzinfo=et),
        force_complete=True,
        fetch_bars=lambda *_args: [],
    )
    assert evening["frozen"] is True
    assert evening["reason"] == "session_frozen"
    assert evening["universe"] == monday
    assert _e4_book_snapshot(conn) == before
    tick = run_paper_tick(conn, session_date_et=day, force_complete=True)
    assert tick["e4_trend_shadow"]["frozen"] is True
    assert _e4_book_snapshot(conn) == before
    conn.close()


def test_intraday_ticks_reuse_the_locked_morning_universe(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    day = "2026-12-21"
    morning = ["GNRC", "GLW", "CEG", "NVT", "KMX"]
    rotated = ["VST", "DRAM", "IESC", "GNRC", "GLW"]
    conn = sqlite3.connect(init_db(tmp_path / "agent.db"))
    conn.row_factory = sqlite3.Row
    ensure_paper_accounts(conn, starting_cash=15_000)
    save_e4_universe(conn, morning, session_date=day)
    bars = _session(entry_open=100.0, day=day)
    first = run_e4_trend_shadow_for_session(
        conn,
        session_date_et=day,
        bars_by_ticker={ticker: bars for ticker in morning},
        as_of_et=datetime(2026, 12, 21, 11, 0, tzinfo=et),
        fetch_bars=lambda *_args: [],
    )
    assert first["universe"] == morning
    assert load_e4_session_universe(conn, day) == morning
    save_e4_universe(conn, rotated, session_date=day)
    later = run_e4_trend_shadow_for_session(
        conn,
        session_date_et=day,
        bars_by_ticker={ticker: bars for ticker in morning + rotated},
        as_of_et=datetime(2026, 12, 21, 13, 0, tzinfo=et),
        fetch_bars=lambda *_args: [],
    )
    assert later["frozen"] is False
    assert later["universe"] == morning
    assert load_e4_session_universe(conn, day) == morning
    tickers = {trade["ticker"] for trade in later["trades"]}
    assert tickers <= set(morning)
    assert "VST" not in tickers and "DRAM" not in tickers and "IESC" not in tickers
    conn.close()


def test_force_recomputes_a_frozen_session(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    day = "2026-12-21"
    monday = ["GNRC", "GLW", "CEG", "NVT", "KMX"]
    conn = sqlite3.connect(init_db(tmp_path / "agent.db"))
    conn.row_factory = sqlite3.Row
    ensure_paper_accounts(conn, starting_cash=15_000)
    save_e4_universe(conn, monday, session_date=day)
    bars = _session(entry_open=100.0, day=day)
    closed = run_e4_trend_shadow_for_session(
        conn,
        session_date_et=day,
        bars_by_ticker={ticker: bars for ticker in monday},
        as_of_et=datetime(2026, 12, 21, 16, 6, tzinfo=et),
        force_complete=True,
        fetch_bars=lambda *_args: [],
    )
    original = _e4_book_snapshot(conn)
    conn.execute("UPDATE e4_shadow_trades SET net_pnl = -999.0 WHERE session_date_et = ?", (day,))
    frozen = run_e4_trend_shadow_for_session(
        conn,
        session_date_et=day,
        bars_by_ticker={ticker: bars for ticker in monday},
        as_of_et=datetime(2026, 12, 21, 21, 0, tzinfo=et),
        force_complete=True,
        fetch_bars=lambda *_args: [],
    )
    assert frozen["frozen"] is True
    mutated = conn.execute(
        "SELECT net_pnl FROM e4_shadow_trades WHERE session_date_et = ?",
        (day,),
    ).fetchone()
    assert float(mutated["net_pnl"]) == -999.0
    recomputed = run_e4_trend_shadow_for_session(
        conn,
        session_date_et=day,
        bars_by_ticker={ticker: bars for ticker in monday},
        as_of_et=datetime(2026, 12, 21, 21, 0, tzinfo=et),
        force_complete=True,
        force=True,
        fetch_bars=lambda *_args: [],
    )
    assert recomputed["frozen"] is False
    assert recomputed["universe"] == monday
    restored = _e4_book_snapshot(conn)
    assert restored["trades"][0]["net_pnl"] == original["trades"][0]["net_pnl"]
    assert restored["fills"] == original["fills"]
    assert restored["balance"]["equity"] == original["balance"]["equity"]
    assert closed["persist"]["net_pnl"] == recomputed["persist"]["net_pnl"]
    conn.close()


def test_paper_tick_keeps_the_gate_book(tmp_path):
    conn = sqlite3.connect(init_db(tmp_path / "agent.db"))
    conn.row_factory = sqlite3.Row
    out = run_paper_tick(conn, session_date_et="2026-12-17", force_complete=True)
    assert "gate_approved" in out["balances"]
    assert "all_signals" in out["balances"]
    assert out["e4_trend_shadow"]["skipped"] is True
    assert out["e4_trend_shadow"]["reason"] == "no_universe"
    conn.close()


def test_cycle_records_tiers_without_auto_swap(tmp_path):
    from tests.test_mtf_screener import _candidate

    conn = sqlite3.connect(init_db(tmp_path / "agent.db"))
    conn.row_factory = sqlite3.Row
    ensure_paper_accounts(conn, starting_cash=15_000)
    names = [_candidate(f"T{i:02d}") for i in range(12)]
    cycle = run_mtf_shadow_cycle(
        conn,
        names,
        session_date="2026-12-17",
        special_watch=["NVDA"],
        counterfactual_bars={},
    )
    assert cycle["auto_swap"] is False
    assert len(cycle["tiers"]["deep_tier_top10"]) == 10
    assert len(cycle["tiers"]["light_tier_20"]) == 2
    assert cycle["e4_universe"] == cycle["tiers"]["deep_tier_top10"][:5]
    assert "NVDA" in cycle["tiers"]["pinned_special_watch"]
    assert get_paper_balance(conn, ACCOUNT_GATE)["equity"] == 15_000
    again = run_mtf_shadow_cycle(
        conn,
        list(reversed(names)),
        session_date="2026-12-18",
        special_watch=["NVDA"],
        counterfactual_bars={},
    )
    assert again["watchlist"]["active_top10"] == cycle["watchlist"]["active_top10"]
    conn.close()


def _prepared(bars: list[dict]):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    prepared = []
    cum_pv = 0.0
    cum_v = 0.0
    for bar in bars:
        dt = datetime.fromisoformat(bar["ts"]).astimezone(et)
        typical = (bar["high"] + bar["low"] + bar["close"]) / 3.0
        vol = float(bar.get("volume") or 1)
        cum_pv += typical * vol
        cum_v += vol
        prepared.append({**bar, "_dt": dt, "vwap": cum_pv / cum_v})
    return prepared


def test_approve_endpoint_changes_membership_only_when_asked(tmp_path):
    conn = sqlite3.connect(init_db(tmp_path / "agent.db"))
    conn.row_factory = sqlite3.Row
    rows = []
    for index in range(1, 11):
        rows.append(
            {
                "ticker": f"A{index}",
                "desired_state": "active_top10",
                "rank": index,
                "mtf_score": 50 - index,
                "passed": True,
                "timeframes_failed": 0,
                "stage0_pass": True,
            }
        )
    rows.append(
        {
            "ticker": "NEAR",
            "desired_state": "near_miss",
            "rank": 11,
            "mtf_score": 40,
            "passed": True,
            "timeframes_failed": 0,
            "stage0_pass": True,
        }
    )
    for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
        if day == "2026-12-03":
            for offset in range(12):
                conn.execute(
                    """
                    INSERT INTO near_miss_counterfactuals (
                      session_date_et, ticker, cohort, status, path_verified, filled, net_pnl, created_at
                    ) VALUES (?, 'NEAR', 'near_miss', 'target', 1, 1, 20, 't')
                    """,
                    (f"2026-10-{offset + 1:02d}",),
                )
                conn.execute(
                    """
                    INSERT INTO near_miss_counterfactuals (
                      session_date_et, ticker, cohort, status, path_verified, filled, net_pnl, created_at
                    ) VALUES (?, 'A10', 'active_top10', 'stop', 1, 1, -3, 't')
                    """,
                    (f"2026-10-{offset + 1:02d}",),
                )
        update_rolling_watchlist_state(conn, rows, session_date=day)
    suggestion_id = list_suggestions(conn)[0]["id"]
    conn.commit()

    def fake_connect():
        opened = sqlite3.connect(tmp_path / "agent.db")
        opened.row_factory = sqlite3.Row
        return opened

    with patch("investment_agent.dashboard.app.connect", fake_connect):
        with patch("investment_agent.dashboard.app.init_db", lambda: tmp_path / "agent.db"):
            client = TestClient(app)
            before = client.get("/api/watchlist/rolling").json()
            active_before = [row["ticker"] for row in before["rows"] if row["state"] == "active_top10"]
            approved = client.post(f"/api/watchlist/suggestions/{suggestion_id}/approve")
            assert approved.status_code == 200
            assert approved.json()["auto_swap"] is False
            assert "NEAR" in approved.json()["active_top10"]
            assert active_before != approved.json()["active_top10"]
            missing = client.post("/api/watchlist/suggestions/99999/approve")
            assert missing.status_code == 404
    conn.close()
