"""Display-only pick reasons, fill reasons, walk-forward, and the stop-risk ceiling."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from investment_agent.account import get_setting
from investment_agent.dashboard.app import app
from investment_agent.dashboard.readouts import (
    WALKFORWARD_REPORT_KEY,
    cap_limited_max_win,
    persist_walkforward_report,
    top3_why,
    walkforward_report,
    why_no_fill,
)
from investment_agent.db import connect, init_db
from investment_agent.execution.armed_plan import (
    AllocationMode,
    ArmedLeg,
    ArmedPlan,
    PlanStatus,
    save_armed_plan,
)
from investment_agent.execution.paper_ledger import ACCOUNT_GATE, upsert_session_log
from investment_agent.strategy import MAX_STOP_RISK_DOLLARS


class PickReasonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "t.db"
        self.conn = connect(init_db(self.path))

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _client(self) -> TestClient:
        def fake_connect():
            conn = sqlite3.connect(self.path)
            conn.row_factory = sqlite3.Row
            return conn

        patchers = [
            patch("investment_agent.dashboard.app.connect", fake_connect),
            patch("investment_agent.dashboard.app.init_db", lambda: self.path),
        ]
        for patcher in patchers:
            patcher.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        return TestClient(app)

    def test_structural_ceiling_is_about_100_and_225_is_unreachable(self) -> None:
        self.assertEqual(MAX_STOP_RISK_DOLLARS, 50.0)
        structural = cap_limited_max_win(daily_goal=225)
        self.assertEqual(structural["max_win"], 100.0)
        self.assertTrue(structural["goal_unreachable"])
        self.assertIn("stop-risk cap $50", structural["label"])
        sized = cap_limited_max_win(entry=100, stop=99.25, target=101.5, daily_goal=225)
        self.assertEqual(sized["shares_at_cap"], 66)
        self.assertEqual(sized["max_win"], 99.0)
        self.assertTrue(sized["goal_unreachable"])
        small = cap_limited_max_win(daily_goal=75)
        self.assertFalse(small["goal_unreachable"])

    def test_day_blocked_top3_stays_visible(self) -> None:
        self.conn.execute(
            """
            INSERT INTO market_activity_evaluations
              (session_date_et, captured_at, slot, score, band, allow_trade, bull_gate_ok,
               exit_alert, components_json, summary)
            VALUES ('2026-12-11', '2026-12-11T10:00:00-05:00', 'open', 43, 'below', 0, 0,
                    0, '{}', 'Market Activity 43')
            """
        )
        for rank, ticker, score in ((1, "CCL", 61), (2, "DG", 58), (3, "IBM", 55)):
            self.conn.execute(
                """
                INSERT INTO confirmation_evaluations
                  (session_date_et, captured_at, ticker, rank, score, passes, blocked_by_day,
                   components_json, summary)
                VALUES ('2026-12-11', '2026-12-11T10:00:00-05:00', ?, ?, ?, 0, 1, '{}', 'blocked')
                """,
                (ticker, rank, score),
            )
            self.conn.execute(
                """
                INSERT INTO trade_proposals
                  (proposal_uuid, strategy_version, model_version, created_at, session_date_et,
                   ticker, direction, opportunity_score, factor_scores_json, plan_json,
                   risk_verdict, risk_checks_json, status)
                VALUES (?, 'v', 'm', '2026-12-11T10:00:00', '2026-12-11', ?, 'long', ?, ?,
                        '{}', 'blocked', '{}', 'proposed')
                """,
                (f"p-{ticker}", ticker, 70 - rank, json.dumps({"momentum": 60})),
            )
        self.conn.commit()
        payload = top3_why(self.conn, session_date="2026-12-11")
        self.assertTrue(payload["all_day_blocked"])
        self.assertIsNone(payload["selected_ticker"])
        self.assertIn("Market Activity 43", payload["why"])
        tickers = [row["ticker"] for row in payload["rows"]]
        self.assertEqual(tickers, ["CCL", "DG", "IBM"])
        self.assertEqual(payload["rows"][0]["gates"]["market_activity"]["result"], "FAIL")
        self.assertEqual(payload["rows"][0]["opportunity_score"], 69)
        self.assertEqual(payload["rows"][0]["factor_scores"]["momentum"], 60)

    def test_selection_note_names_the_pick_and_the_score(self) -> None:
        self.conn.execute(
            """
            INSERT INTO market_activity_evaluations
              (session_date_et, captured_at, slot, score, band, allow_trade, bull_gate_ok,
               exit_alert, components_json, summary)
            VALUES ('2026-12-09', '2026-12-09T10:00:00-05:00', 'open', 70, 'go', 1, 1,
                    0, '{}', 'Market Activity 70')
            """
        )
        for rank, ticker in ((1, "IVZ"), (2, "TPR"), (3, "META")):
            self.conn.execute(
                """
                INSERT INTO confirmation_evaluations
                  (session_date_et, captured_at, ticker, rank, score, passes, blocked_by_day,
                   components_json, summary)
                VALUES ('2026-12-09', '2026-12-09T10:00:00-05:00', ?, ?, 80, 1, 0, '{}', 'pass')
                """,
                (ticker, rank),
            )
        note = "Selected TPR (prep #2, score 0.762); also considered IVZ=0.595, META=0.578"
        save_armed_plan(
            self.conn,
            ArmedPlan(
                session_date_et="2026-12-09",
                allocation_mode=AllocationMode.BEST_TRADABLE_TOP3,
                status=PlanStatus.PROPOSED,
                legs=[
                    ArmedLeg(
                        rank=2, ticker="TPR", limit_buy=10, limit_sell=11, stop=9, shares=1, deploy=10
                    )
                ],
                allow_trade=True,
                ma_score=70,
                notes=note,
                selection_audit={
                    "reason": note,
                    "winner": {"ticker": "TPR", "rank": 2, "composite": 0.762},
                    "scored": [
                        {"ticker": "IVZ", "rank": 1, "composite": 0.595},
                        {"ticker": "TPR", "rank": 2, "composite": 0.762},
                        {"ticker": "META", "rank": 3, "composite": 0.578},
                    ],
                },
            ),
        )
        self.conn.commit()
        payload = top3_why(self.conn, session_date="2026-12-09")
        self.assertFalse(payload["all_day_blocked"])
        self.assertEqual(payload["selected_ticker"], "TPR")
        self.assertIn("0.762", payload["why"])
        tpr = next(row for row in payload["rows"] if row["ticker"] == "TPR")
        self.assertEqual(tpr["best_tradable_score"], 0.762)
        self.assertEqual(tpr["gates"]["confirmation"]["result"], "PASS")

    def test_why_no_fill_uses_the_calendar_and_the_rank_snapshot(self) -> None:
        self.conn.execute(
            """
            INSERT INTO rank_snapshots (snapshot_date, created_at, ranked_json, top_n)
            VALUES ('2026-12-10', '2026-12-10T12:00:00', ?, 20)
            """,
            (json.dumps([{"ticker": "CASY"}]),),
        )
        weekend = why_no_fill(
            self.conn,
            {
                "session_date_et": "2026-12-12",
                "filled": 0,
                "status": "propose_failed",
                "scenario": "propose_failed",
                "detail": "No top pick available to propose",
            },
        )
        self.assertEqual(weekend["why_no_fill"], "market closed")
        holiday = why_no_fill(
            self.conn,
            {"session_date_et": "2026-12-25", "filled": 0, "scenario": "propose_failed"},
        )
        self.assertEqual(holiday["why_no_fill"], "market closed")
        ranked = why_no_fill(
            self.conn,
            {
                "session_date_et": "2026-12-10",
                "filled": 0,
                "status": "propose_failed",
                "scenario": "propose_failed",
                "detail": "No top pick available to propose",
            },
        )
        self.assertEqual(ranked["why_no_fill"], "propose_failed")
        self.assertIn("CASY", ranked["why_no_fill_note"])
        self.assertIn("not rewritten", ranked["why_no_fill_note"])
        self.assertEqual(
            why_no_fill(
                self.conn,
                {"session_date_et": "2026-12-10", "filled": 0, "scenario": "no_fill_by_1130"},
            )["why_no_fill"],
            "deadline passed",
        )
        self.assertEqual(
            why_no_fill(
                self.conn,
                {"session_date_et": "2026-12-10", "filled": 0, "status": "skipped_gate", "scenario": "gate_blocked"},
            )["why_no_fill"],
            "gate blocked",
        )
        self.assertEqual(
            why_no_fill(
                self.conn,
                {"session_date_et": "2026-12-10", "filled": 0, "scenario": "daily_loss_halt"},
            )["why_no_fill"],
            "risk reject",
        )
        self.assertEqual(
            why_no_fill(
                self.conn,
                {"session_date_et": "2026-12-10", "filled": 0, "scenario": "waiting_for_fill"},
            )["why_no_fill"],
            "limit not reached",
        )

    def test_walkforward_empty_state_and_saved_report_does_not_rewrite_on_get(self) -> None:
        empty = walkforward_report(self.conn)
        self.assertFalse(empty["available"])
        self.assertEqual(empty["status"], "not run yet")
        self.assertIn("run_walkforward.py", empty["command"])
        persist_walkforward_report(
            self.conn,
            {"overall": {"fills": 4, "win_rate": 0.5, "expectancy": 1.5, "profit_factor": 1.4, "drawdown_pct": 2.0}},
        )
        self.conn.commit()
        before = get_setting(self.conn, WALKFORWARD_REPORT_KEY, "")
        client = self._client()
        resp = client.get("/api/review/walkforward")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["overall"]["fills"], 4)
        fresh = connect(self.path)
        try:
            self.assertEqual(get_setting(fresh, WALKFORWARD_REPORT_KEY, ""), before)
        finally:
            fresh.close()

    def test_new_routes_are_get_only_and_labels_are_updated(self) -> None:
        methods = {}
        for route in app.routes:
            path = getattr(route, "path", None)
            if path in {"/api/ops/top3-why", "/api/review/walkforward"}:
                methods[path] = set(getattr(route, "methods", set()))
        self.assertEqual(methods["/api/ops/top3-why"], {"GET"})
        self.assertEqual(methods["/api/review/walkforward"], {"GET"})
        html = self._client().get("/").text
        self.assertIn("Robinhood or paper fill", html)
        self.assertIn("Why these three", html)
        self.assertIn("Walk-forward replay", html)
        self.assertIn("Daily attendance:", html)
        self.assertNotIn("September paper", html)
        self.assertIn("style.css?v=0.9.26", html)
        self.assertIn("setup-latest-release", html)
        self.assertNotIn("11:30 / MA", html)
        self.assertNotIn("use Trade tab", html)
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-12-13",
                "account_name": ACCOUNT_GATE,
                "status": "propose_failed",
                "scenario": "propose_failed",
                "filled": False,
                "detail": "No top pick available to propose",
            },
        )
        self.conn.commit()
        sessions = self._client().get("/api/paper/sessions?since=2026-12-13").json()["sessions"]
        self.assertEqual(sessions[0]["why_no_fill"], "market closed")


if __name__ == "__main__":
    unittest.main()
