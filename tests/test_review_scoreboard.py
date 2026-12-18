"""Review three-book scoreboard and the Ops falling-knife pill. Display only."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from investment_agent.dashboard.app import app
from investment_agent.dashboard.readouts import (
    FALLING_KNIFE_LABEL,
    FALLING_KNIFE_TOOLTIP,
    falling_knife_status,
    render_review_scoreboard_html,
    review_book_scoreboard,
    session_skipped_falling_knife,
)
from investment_agent.dashboard.today_view import build_today_view
from investment_agent.db import init_db
from investment_agent.execution.paper_ledger import (
    ACCOUNT_ALL,
    ACCOUNT_GATE,
    ensure_paper_accounts,
    upsert_session_log,
)
from investment_agent.execution.paper_sim import (
    ENTRY_TYPE_OPENING_DRIVE,
    ENTRY_TYPE_STANDARD,
    FILL_MODE_TOUCH,
    RULES_HONEST,
    RULES_LEGACY,
    simulate_round_trip_5m,
)
from investment_agent.strategy import MAX_STOP_RISK_DOLLARS, max_shares_for_stop_risk

BUY = 100.0
STOP = round(BUY * (1.0 - 0.75 / 100.0), 2)
SELL = round(BUY * (1.0 + 1.50 / 100.0), 2)
SHARES = max_shares_for_stop_risk(BUY, stop=STOP)


def _bar(ts: str, *, open_: float, high: float, low: float, close: float) -> dict:
    return {"ts": ts, "open": open_, "high": high, "low": low, "close": close}


def _sim(bars: list[dict], **kwargs: object) -> dict:
    params = dict(
        buy=BUY,
        sell=SELL,
        stop=STOP,
        shares=SHARES,
        buy_fee=0.0,
        sell_fee=0.0,
        fill_mode=FILL_MODE_TOUCH,
        rules=RULES_HONEST,
        entry_type=ENTRY_TYPE_STANDARD,
        session_date="2026-10-16",
    )
    params.update(kwargs)
    return simulate_round_trip_5m(bars, **params)


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


class ScoreboardPayloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "agent.db"
        init_db(self.path)
        self.conn = _connect(self.path)
        ensure_paper_accounts(self.conn, starting_cash=15_000)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _book(self, payload: dict, account: str) -> dict:
        return next(book for book in payload["books"] if book["account"] == account)

    def test_empty_books_start_at_15000_and_dash_rates(self) -> None:
        payload = review_book_scoreboard(self.conn)
        self.assertEqual([book["account"] for book in payload["books"]], [
            "gate_approved",
            "all_signals",
            "e4_trend_shadow",
        ])
        self.assertEqual(payload["fill_target"], 50)
        self.assertEqual(payload["execution_live"], 0)
        self.assertTrue(payload["paper_only"])
        for book in payload["books"]:
            self.assertEqual(book["starting_cash"], 15_000)
            self.assertEqual(book["equity"], 15_000)
            self.assertEqual(book["net_pnl"], 0)
            self.assertEqual(book["fills"], 0)
            self.assertEqual(book["fills_text"], "0 / 50 fills")
            self.assertIsNone(book["win_rate"])
            self.assertEqual(book["win_rate_text"], "—")
            self.assertIsNone(book["max_drawdown_pct"])
            self.assertEqual(book["drawdown_text"], "—")
            self.assertEqual(book["balance_text"], "$15,000.00")
            self.assertEqual(book["net_pnl_text"], "$0.00")

    def test_gate_fills_show_win_rate_and_worst_drawdown(self) -> None:
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-12-15",
                "account_name": ACCOUNT_GATE,
                "ticker": "AAA",
                "status": "complete",
                "scenario": "exit_target",
                "filled": True,
                "net_pnl": 200.0,
            },
        )
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-12-16",
                "account_name": ACCOUNT_GATE,
                "ticker": "BBB",
                "status": "complete",
                "scenario": "exit_stop",
                "filled": True,
                "net_pnl": -500.0,
            },
        )
        self.conn.execute(
            """
            UPDATE paper_balances
            SET equity = 14700, settled_cash = 14700
            WHERE account_name = ?
            """,
            (ACCOUNT_GATE,),
        )
        payload = review_book_scoreboard(self.conn)
        gate = self._book(payload, "gate_approved")
        untouched = self._book(payload, "all_signals")
        e4 = self._book(payload, "e4_trend_shadow")
        self.assertEqual(gate["fills"], 2)
        self.assertEqual(gate["fills_text"], "2 / 50 fills")
        self.assertEqual(gate["win_rate"], 0.5)
        self.assertEqual(gate["win_rate_text"], "50.0%")
        self.assertEqual(gate["equity"], 14700)
        self.assertEqual(gate["net_pnl"], -300)
        self.assertEqual(gate["net_pnl_text"], "−$300.00")
        self.assertEqual(gate["balance_text"], "$14,700.00")
        self.assertEqual(gate["max_drawdown_dollars"], 500)
        self.assertEqual(gate["max_drawdown_pct"], 3.29)
        self.assertEqual(gate["drawdown_text"], "3.29% · −$500.00")
        self.assertEqual(untouched["fills"], 0)
        self.assertEqual(untouched["win_rate_text"], "—")
        self.assertEqual(e4["fills"], 0)
        self.assertEqual(e4["drawdown_text"], "—")
        self.assertEqual(e4["title"], "Green Breather (E4)")

    def test_html_renders_three_cards(self) -> None:
        payload = review_book_scoreboard(self.conn)
        html = render_review_scoreboard_html(payload)
        for account, title in (
            ("gate_approved", "Gate Approved"),
            ("all_signals", "All Signals"),
            ("e4_trend_shadow", "Green Breather (E4)"),
        ):
            self.assertIn(f'data-book="{account}"', html)
            self.assertIn(title, html)
        self.assertEqual(html.count("0 / 50 fills"), 3)
        self.assertIn("Win rate", html)
        self.assertIn("Worst drawdown", html)
        self.assertIn("—", html)
        self.assertIn("$15,000.00", html)
        self.assertIn("scoreboard-card", html)


class FallingKnifeFlagTests(unittest.TestCase):
    def test_gap_below_buy_skips_the_fill_and_sets_the_flag(self) -> None:
        crashed = _bar(
            "2026-10-16T10:00:00-04:00",
            open_=96.10,
            high=96.80,
            low=95.70,
            close=96.30,
        )
        sim = _sim([crashed])
        self.assertFalse(sim["filled"])
        self.assertEqual(sim["net_pnl"], 0.0)
        self.assertEqual(sim["scenario"], "no_fill_by_1130")
        self.assertNotEqual(sim.get("exit_reason"), "stop")
        self.assertTrue(sim["skipped_falling_knife"])
        self.assertIn("opened at or below the limit", sim["detail"])
        self.assertLess(96.10, STOP)
        self.assertGreater(SHARES * (BUY - 96.10), MAX_STOP_RISK_DOLLARS)

    def test_pullback_from_above_still_fills_without_the_flag(self) -> None:
        bars = [
            _bar("2026-10-16T10:00:00-04:00", open_=100.40, high=100.55, low=99.90, close=100.05),
            _bar("2026-10-16T10:15:00-04:00", open_=100.10, high=101.70, low=100.05, close=101.55),
        ]
        sim = _sim(bars)
        self.assertTrue(sim["filled"])
        self.assertEqual(sim["exit_reason"], "target")
        self.assertGreater(sim["net_pnl"], 0)
        self.assertFalse(sim["skipped_falling_knife"])

    def test_later_pullback_still_fills_after_a_skipped_bar(self) -> None:
        bars = [
            _bar("2026-10-16T10:00:00-04:00", open_=96.80, high=97.20, low=96.20, close=96.90),
            _bar("2026-10-16T11:20:00-04:00", open_=100.70, high=100.85, low=99.60, close=99.80),
            _bar("2026-10-16T11:25:00-04:00", open_=99.80, high=101.70, low=99.75, close=101.55),
        ]
        sim = _sim(bars)
        self.assertTrue(sim["filled"])
        self.assertIn("11:20:00", sim["fill_ts"])
        self.assertEqual(sim["exit_reason"], "target")
        self.assertGreater(sim["net_pnl"], 0)
        self.assertTrue(sim["skipped_falling_knife"])

    def test_opening_drive_gap_sets_the_flag_and_does_not_fill(self) -> None:
        bar = _bar(
            "2026-10-16T09:35:00-04:00",
            open_=96.20,
            high=96.60,
            low=95.80,
            close=96.00,
        )
        sim = _sim([bar], entry_type=ENTRY_TYPE_OPENING_DRIVE)
        self.assertFalse(sim["filled"])
        self.assertEqual(sim["net_pnl"], 0.0)
        self.assertEqual(sim["scenario"], "no_fill_opening_drive")
        self.assertTrue(sim["skipped_falling_knife"])

    def test_legacy_rules_do_not_gain_the_flag(self) -> None:
        bar = _bar(
            "2026-10-16T10:00:00-04:00",
            open_=96.10,
            high=101.70,
            low=95.70,
            close=101.40,
        )
        sim = _sim([bar], rules=RULES_LEGACY)
        self.assertNotIn("skipped_falling_knife", sim)


class FallingKnifePillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "agent.db"
        init_db(self.path)
        self.conn = _connect(self.path)
        ensure_paper_accounts(self.conn, starting_cash=15_000)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_detail_phrase_and_payload_flag_both_count(self) -> None:
        self.assertTrue(
            session_skipped_falling_knife(
                {"detail": "Limit $100.00 not touched; skipped a bar that opened at or below the limit"}
            )
        )
        self.assertTrue(
            session_skipped_falling_knife(
                {"detail": "Filled", "payload_json": {"skipped_falling_knife": True}}
            )
        )
        self.assertFalse(
            session_skipped_falling_knife({"detail": "Limit $100.00 not touched yet"})
        )

    def test_latest_session_lights_the_ops_pill(self) -> None:
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-12-16",
                "account_name": ACCOUNT_GATE,
                "ticker": "OLD",
                "status": "complete",
                "filled": False,
                "net_pnl": 0.0,
                "detail": "skipped a bar that opened at or below the limit",
            },
        )
        quiet = falling_knife_status(self.conn)
        self.assertTrue(quiet["active"])
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-12-17",
                "account_name": ACCOUNT_ALL,
                "ticker": "NEW",
                "status": "complete",
                "filled": False,
                "net_pnl": 0.0,
                "detail": "Limit $100.00 not touched during the window",
            },
        )
        cleared = falling_knife_status(self.conn)
        self.assertFalse(cleared["active"])
        self.assertEqual(cleared["session_date_et"], "2026-12-17")
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-12-17",
                "account_name": ACCOUNT_GATE,
                "ticker": "CRSH",
                "status": "complete",
                "filled": False,
                "net_pnl": 0.0,
                "detail": "waiting",
                "payload_json": {"skipped_falling_knife": True},
            },
        )
        lit = falling_knife_status(self.conn)
        self.assertTrue(lit["active"])
        self.assertEqual(lit["label"], FALLING_KNIFE_LABEL)
        self.assertEqual(lit["tooltip"], FALLING_KNIFE_TOOLTIP)
        self.assertIn("protected the $50 stop-risk cap", lit["detail"])
        self.assertIn("CRSH", lit["detail"])
        self.assertEqual(lit["accounts"], [ACCOUNT_GATE])
        self.assertIn("skipping a fill that opened below the limit buy", lit["tooltip"])

    def test_today_and_paper_status_carry_the_pill(self) -> None:
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-12-18",
                "account_name": ACCOUNT_GATE,
                "ticker": "GAP",
                "status": "complete",
                "filled": False,
                "net_pnl": 0.0,
                "detail": "skipped a bar that opened at or below the limit",
            },
        )
        today = build_today_view(self.conn)
        self.assertIn("skipped_falling_knife", today)
        self.assertTrue(today["skipped_falling_knife"]["active"])

        def fake_connect():
            conn = sqlite3.connect(self.path)
            conn.row_factory = sqlite3.Row
            return conn

        with patch("investment_agent.dashboard.app.connect", fake_connect), patch(
            "investment_agent.dashboard.app.init_db", lambda: self.path
        ):
            client = TestClient(app)
            board = client.get("/api/review/book-scoreboard")
            self.assertEqual(board.status_code, 200)
            body = board.json()
            self.assertEqual(len(body["books"]), 3)
            self.assertIn('data-book="e4_trend_shadow"', body["html"])
            self.assertIn("Green Breather (E4)", body["html"])
            self.assertIn("0 / 50 fills", body["html"])
            status = client.get("/api/paper/status")
            self.assertEqual(status.status_code, 200)
            self.assertTrue(status.json()["skipped_falling_knife"]["active"])
            ops = client.get("/api/ops/today")
            self.assertEqual(ops.status_code, 200)
            self.assertEqual(ops.json()["skipped_falling_knife"]["label"], FALLING_KNIFE_LABEL)
            page = client.get("/")
            self.assertEqual(page.status_code, 200)
            html = page.text
            review = html.split('id="view-review"', 1)[1].split('id="view-account"', 1)[0]
            ops_html = html.split('id="view-trade"', 1)[1].split('id="view-screen"', 1)[0]
            self.assertLess(review.find('id="review-scoreboard"'), review.find("Daily"))
            self.assertIn("Three-book scoreboard", review)
            self.assertIn("loadReviewScoreboard", html)
            self.assertIn('id="skipped-falling-knife"', ops_html)
            self.assertIn("Skipped falling knife", ops_html)
            self.assertIn("protected the $50 stop-risk cap", ops_html)
            for view in ("trade", "screen", "review", "account", "plan", "setup"):
                self.assertIn(f'data-view="{view}"', html)


if __name__ == "__main__":
    unittest.main()
