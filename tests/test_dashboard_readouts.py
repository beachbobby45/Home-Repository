"""Display-only dashboard readouts. GET routes must not write or fetch bars."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from investment_agent.account import get_setting, set_setting
from investment_agent.dashboard.app import app
from investment_agent.dashboard.readouts import (
    HONEST_RESCORE_KEY,
    go_live_checklist,
    honest_vs_stored,
    paper_end_2026,
    persist_honest_rescore,
    random_control_strip,
    settled_cash_readout,
)
from investment_agent.db import connect, init_db
from investment_agent.execution.paper_ledger import (
    ACCOUNT_GATE,
    ensure_paper_accounts,
    paper_scoreboard,
    upsert_session_log,
)
from investment_agent.funding_plan import funding_plan_rows
from investment_agent.execution.random_control import save_random_control_summary


BOB_RESCORE = {
    "ok": True,
    "account_name": ACCOUNT_GATE,
    "fills_stored": 5,
    "fills_rescored": 5,
    "fills_missing_bars": 0,
    "same_bar_target_wins_stored": 2,
    "same_bar_target_wins_new": 0,
    "stored": {"fills": 5, "wins": 3, "total_net_pnl": 75.86},
    "honest": {"fills": 3, "wins": 0, "total_net_pnl": -83.13},
    "policy": "honest",
}


def _bar(ts: str, *, open_: float, high: float, low: float, close: float) -> dict:
    return {"ts": ts, "open": open_, "high": high, "low": low, "close": close}


class ReadoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = connect(init_db(Path(self.tmp.name) / "t.db"))
        ensure_paper_accounts(self.conn, starting_cash=15_000)
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _client(self) -> TestClient:
        db_path = Path(self.tmp.name) / "t.db"

        def fake_connect():
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            return conn

        self._patchers = [
            patch("investment_agent.dashboard.app.connect", fake_connect),
            patch("investment_agent.dashboard.app.init_db", lambda: db_path),
        ]
        for patcher in self._patchers:
            patcher.start()
        self.addCleanup(lambda: [p.stop() for p in self._patchers])
        return TestClient(app)

    def test_missing_rescore_says_not_yet_rescored(self) -> None:
        payload = honest_vs_stored(self.conn)
        self.assertFalse(payload["available"])
        self.assertEqual(payload["status"], "not yet rescored")
        self.assertIsNone(payload["honest"])
        self.assertIn("untrusted same-bar wins", payload["note"])

    def test_fill_without_bars_stays_not_yet_rescored(self) -> None:
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-10-20",
                "account_name": ACCOUNT_GATE,
                "ticker": "AAA",
                "status": "complete",
                "scenario": "exit_target_same_bar_as_fill",
                "filled": True,
                "net_pnl": 40.0,
                "shares": 10,
                "entry_price": 100.0,
            },
        )
        self.conn.commit()
        payload = honest_vs_stored(self.conn)
        self.assertEqual(payload["status"], "not yet rescored")
        self.assertEqual(payload["stored"]["fills"], 1)
        self.assertEqual(payload["stored"]["wins"], 1)
        self.assertIsNone(payload["honest"])

    def test_cached_rescore_is_bobs_latest_and_does_not_fetch(self) -> None:
        self.assertTrue(persist_honest_rescore(self.conn, BOB_RESCORE))
        self.conn.commit()

        def _boom(*_args, **_kwargs):
            raise AssertionError("dashboard must not fetch bars")

        with patch("investment_agent.providers.yfinance_bars.get_intraday_bars", _boom):
            payload = honest_vs_stored(self.conn)
        self.assertEqual(payload["source"], "cached")
        self.assertEqual(payload["stored"], BOB_RESCORE["stored"])
        self.assertEqual(payload["honest"]["fills"], 3)
        self.assertEqual(payload["honest"]["wins"], 0)
        self.assertEqual(payload["honest"]["total_net_pnl"], -83.13)
        self.assertEqual(payload["voided_same_bar_wins"], 2)
        self.assertIn("untrusted same-bar wins", payload["note"])
        checklist = go_live_checklist(self.conn)
        fills = next(row for row in checklist["criteria"] if row["id"] == "fills_min_50")
        self.assertIn("0 stored / 3 honest", fills["value"])

    def test_stored_bars_rescore_without_a_fetcher(self) -> None:
        bars = [
            _bar("2026-10-20T10:00:00-04:00", open_=100.0, high=101.4, low=99.0, close=99.2)
        ]
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-10-20",
                "account_name": ACCOUNT_GATE,
                "ticker": "AAA",
                "status": "complete",
                "scenario": "exit_target_same_bar_as_fill",
                "filled": True,
                "net_pnl": 12.0,
                "shares": 10,
                "entry_price": 99.5,
                "payload_json": {
                    "bars": bars,
                    "limit_buy": 99.5,
                    "limit_sell": 101.0,
                    "stop": 98.5,
                },
            },
        )
        self.conn.commit()

        def _boom(*_args, **_kwargs):
            raise AssertionError("dashboard must not fetch bars")

        with patch("investment_agent.providers.yfinance_bars.get_intraday_bars", _boom):
            payload = honest_vs_stored(self.conn)
        self.assertEqual(payload["source"], "stored_bars")
        self.assertTrue(payload["available"])
        self.assertEqual(payload["stored"]["wins"], 1)
        self.assertEqual(payload["honest"]["wins"], 0)
        self.assertGreaterEqual(payload["voided_same_bar_wins"], 1)
        self.assertLess(payload["honest"]["total_net_pnl"], 0)

    def test_get_honest_endpoint_does_not_write(self) -> None:
        before = self.conn.execute("SELECT COUNT(*) AS n FROM app_settings").fetchone()["n"]
        client = self._client()
        resp = client.get("/api/paper/honest-vs-stored")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "not yet rescored")
        # Re-open because the request connection is separate.
        check = connect(init_db(Path(self.tmp.name) / "t.db"))
        try:
            after = check.execute("SELECT COUNT(*) AS n FROM app_settings").fetchone()["n"]
            self.assertEqual(after, before)
            self.assertEqual(get_setting(check, HONEST_RESCORE_KEY, ""), "")
        finally:
            check.close()

    def test_empty_rescore_does_not_overwrite_a_saved_result(self) -> None:
        persist_honest_rescore(self.conn, BOB_RESCORE)
        self.conn.commit()
        self.assertFalse(persist_honest_rescore(self.conn, {"fills_stored": 0, "fills_rescored": 0}))
        self.conn.commit()
        payload = honest_vs_stored(self.conn)
        self.assertEqual(payload["honest"]["total_net_pnl"], -83.13)

    def test_go_live_checklist_lists_every_criterion(self) -> None:
        report = go_live_checklist(self.conn)
        ids = [row["id"] for row in report["criteria"]]
        self.assertEqual(
            ids,
            [
                "fills_min_50",
                "expectancy_lb_positive",
                "win_rate_lb_above_breakeven",
                "profit_factor",
                "beats_random_p10",
                "drawdown",
                "weekly_growth",
                "ops_clean",
                "earliest_live_date",
                "written_go",
            ],
        )
        for row in report["criteria"]:
            self.assertIn(row["result"], {"PASS", "FAIL"})
            self.assertTrue(row["value"])
        fills = next(row for row in report["criteria"] if row["id"] == "fills_min_50")
        self.assertIn("0 stored", fills["value"])
        self.assertIn("honest not yet rescored", fills["value"])
        self.assertIn("toward 100", fills["value"])
        self.assertEqual(fills["result"], "FAIL")
        written = next(row for row in report["criteria"] if row["id"] == "written_go")
        self.assertEqual(written["value"], "not on file")
        self.assertEqual(written["result"], "FAIL")

    def test_settled_cash_shows_t_plus_one_and_does_not_store_slots(self) -> None:
        self.conn.execute(
            """
            UPDATE paper_balances
            SET settled_cash = 20000, unsettled_cash = 1500, equity = 21500
            WHERE account_name = ?
            """,
            (ACCOUNT_GATE,),
        )
        self.conn.execute(
            """
            INSERT INTO paper_unsettled
              (account_name, amount, from_session_date_et, settle_on_et, created_at, settled_at)
            VALUES (?, 1500, '2026-12-11', '2026-12-14', '2026-12-11T16:00:00-05:00', NULL)
            """,
            (ACCOUNT_GATE,),
        )
        set_setting(self.conn, "scale_position_slots", "2")
        self.conn.commit()
        payload = settled_cash_readout(self.conn)
        self.assertEqual(payload["settled_cash"], 20000.0)
        self.assertEqual(payload["unsettled_cash"], 1500.0)
        self.assertEqual(payload["releases"][0]["settle_on_et"], "2026-12-14")
        self.assertEqual(payload["releases"][0]["amount"], 1500.0)
        # 20000 is below the 22500 scale-down line, so the live reading is one
        # position, but the stored slot setting must stay untouched.
        self.assertEqual(payload["scaling"]["slots"], 1)
        self.assertEqual(payload["scaling"]["label"], "one position")
        self.assertEqual(payload["trades_fundable"], 1)
        self.assertEqual(get_setting(self.conn, "scale_position_slots", ""), "2")
        self.assertIn("T+1", payload["note"])

    def test_two_positions_when_settled_is_at_the_scale_up_line(self) -> None:
        self.conn.execute(
            "UPDATE paper_balances SET settled_cash = 25000, equity = 25000 WHERE account_name = ?",
            (ACCOUNT_GATE,),
        )
        self.conn.commit()
        payload = settled_cash_readout(self.conn)
        self.assertEqual(payload["scaling"]["slots"], 2)
        self.assertEqual(payload["scaling"]["label"], "two positions")
        self.assertEqual(payload["trades_fundable"], 2)
        self.assertEqual(get_setting(self.conn, "scale_position_slots", "1"), "1")

    def test_random_control_strip_reads_the_stored_summary(self) -> None:
        empty = random_control_strip(self.conn)
        self.assertFalse(empty["available"])
        self.assertEqual(empty["status"], "not run yet")
        self.assertIn("run_random_pick_control", empty["command"])
        save_random_control_summary(
            self.conn,
            {
                "beats_random": True,
                "p_value": 0.04,
                "draws": 1000,
                "gate_book": {"expectancy": 12.5, "fills": 5, "total_net_pnl": 62.5},
                "ranks_2_20": {"expectancy": -2.0, "fills": 400, "no_fills": 200},
                "liquid_universe": {"expectancy": -4.0},
                "note": "filled trades only",
            },
        )
        self.conn.commit()
        payload = random_control_strip(self.conn)
        self.assertTrue(payload["available"])
        self.assertEqual(payload["gate_expectancy"], 12.5)
        self.assertEqual(payload["control_expectancy"], -2.0)
        self.assertEqual(payload["p_value"], 0.04)
        self.assertTrue(payload["beats_random"])

    def test_paper_end_uses_both_bases(self) -> None:
        missing = paper_end_2026(self.conn)
        self.assertEqual(missing["begin"], 5000.0)
        self.assertEqual(missing["stored_end"], 5000.0)
        self.assertIsNone(missing["honest_end"])
        self.assertEqual(missing["honest_status"], "not yet rescored")
        persist_honest_rescore(self.conn, BOB_RESCORE)
        self.conn.commit()
        payload = paper_end_2026(self.conn)
        self.assertEqual(payload["stored_end"], 5075.86)
        self.assertEqual(payload["honest_end"], 4916.87)
        self.assertIn("does not transfer", payload["note"])

    def test_scoreboard_display_bar_is_stricter_and_legacy_stays_30(self) -> None:
        start = date(2026, 10, 20)
        for index in range(31):
            upsert_session_log(
                self.conn,
                {
                    "session_date_et": (start + timedelta(days=index)).isoformat(),
                    "account_name": ACCOUNT_GATE,
                    "ticker": "AAA",
                    "status": "complete",
                    "scenario": "exit_target",
                    "filled": True,
                    "net_pnl": 1.0,
                    "shares": 1,
                    "entry_price": 100.0,
                },
            )
        self.conn.commit()
        board = paper_scoreboard(self.conn)
        self.assertEqual(board["criteria"]["min_fills"], 50)
        self.assertEqual(board["criteria"]["legacy_min_fills"], 30)
        self.assertEqual(board["criteria"]["min_profit_factor"], 1.3)
        self.assertEqual(board["criteria"]["earliest_live_date"], "2027-01-04")
        self.assertTrue(board["checks"]["fills_ok"])
        self.assertTrue(board["legacy_paper_pass"])
        self.assertFalse(board["go_live"]["checks"]["fills_min_50"])
        self.assertEqual(board["stored_fills"], 31)
        self.assertIsNone(board["honest_fills"])
        review = next(row for row in funding_plan_rows() if row["id"] == "paper_review")
        self.assertIn("≥50 fills toward 100", review["gate"])
        self.assertNotIn("≥30", review["gate"])

    def test_readout_routes_are_get_only(self) -> None:
        methods = {}
        for route in app.routes:
            path = getattr(route, "path", None)
            if path in {
                "/api/paper/honest-vs-stored",
                "/api/paper/go-live-checklist",
                "/api/paper/settled-cash",
                "/api/paper/random-control",
                "/api/plan/paper-end-2026",
            }:
                methods[path] = set(getattr(route, "methods", set()))
        self.assertEqual(methods["/api/paper/honest-vs-stored"], {"GET"})
        self.assertEqual(methods["/api/paper/go-live-checklist"], {"GET"})
        self.assertEqual(methods["/api/paper/settled-cash"], {"GET"})
        self.assertEqual(methods["/api/paper/random-control"], {"GET"})
        self.assertEqual(methods["/api/plan/paper-end-2026"], {"GET"})

    def test_homepage_contains_the_new_panels(self) -> None:
        client = self._client()
        html = client.get("/").text
        self.assertIn("Honest vs stored", html)
        self.assertIn("Go-live checklist", html)
        self.assertIn("id=\"settled-cash-panel\"", html)
        self.assertIn("Strategy vs random control", html)
        self.assertIn("plan-paper-2026-honest", html)
        self.assertIn("untrusted same-bar wins", html)

    def test_http_checklist_and_paper_end(self) -> None:
        persist_honest_rescore(self.conn, BOB_RESCORE)
        self.conn.commit()
        client = self._client()
        checklist = client.get("/api/paper/go-live-checklist")
        self.assertEqual(checklist.status_code, 200)
        self.assertEqual(len(checklist.json()["criteria"]), 10)
        end = client.get("/api/plan/paper-end-2026")
        self.assertEqual(end.status_code, 200)
        body = end.json()
        self.assertEqual(body["stored_end"], 5075.86)
        self.assertEqual(body["honest_end"], 4916.87)
        saved = json.loads(get_setting(connect(Path(self.tmp.name) / "t.db"), HONEST_RESCORE_KEY, "{}"))
        # The GET must leave the saved rescore byte-for-byte in place.
        # Re-read through a fresh connection after the request.
        fresh = connect(Path(self.tmp.name) / "t.db")
        try:
            saved = json.loads(get_setting(fresh, HONEST_RESCORE_KEY, "{}"))
        finally:
            fresh.close()
        self.assertEqual(saved["honest"]["total_net_pnl"], -83.13)


if __name__ == "__main__":
    unittest.main()
