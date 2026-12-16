"""Today panel payload and the header freshness guard."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from investment_agent.account import get_setting, set_day_gate_mode, set_setting
from investment_agent.dashboard.app import app
from investment_agent.dashboard.readouts import HONEST_RESCORE_KEY
from investment_agent.dashboard.today_view import (
    RESTART_COMMAND,
    assess_freshness,
    build_freshness,
    build_today_view,
    read_code_version,
)
from investment_agent.db import connect, init_db
from investment_agent.execution.go_live import MIN_FILLS
from investment_agent.execution.paper_ledger import (
    ACCOUNT_GATE,
    ensure_paper_accounts,
    upsert_session_log,
)
from investment_agent.risk_engine import set_kill_switch
from investment_agent.version import __version__

ET = ZoneInfo("America/New_York")
PICK_KEYS = {
    "rank",
    "ticker",
    "opportunity_score",
    "confirmation_score",
    "entry",
    "target",
    "stop",
    "shares",
    "why",
    "why_no_fill",
}


def et(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=ET)


def _fresh(**overrides):
    base = dict(
        now=et(2026, 12, 9, 15, 0),
        quotes_newest_at=et(2026, 12, 9, 14, 50),
        metrics_newest_at=et(2026, 12, 9, 14, 0),
        screener_last_at=et(2026, 12, 9, 8, 0),
        running_version="0.9.27",
        disk_version="0.9.27",
        schedule_installed=True,
    )
    base.update(overrides)
    return assess_freshness(**base)


class FreshnessRuleTests(unittest.TestCase):
    def test_disk_version_matches_the_running_package(self) -> None:
        self.assertEqual(__version__, "0.9.38")
        self.assertEqual(read_code_version(), "0.9.38")
        self.assertEqual(MIN_FILLS, 50)

    def test_market_hours_uses_a_15_minute_quote_limit(self) -> None:
        now = et(2026, 12, 9, 15, 0)
        fresh = _fresh(now=now, quotes_newest_at=et(2026, 12, 9, 14, 46))
        stale = _fresh(now=now, quotes_newest_at=et(2026, 12, 9, 14, 44))
        self.assertTrue(fresh["market_hours"])
        self.assertEqual(fresh["quote_rule"], "15_minutes")
        self.assertFalse(fresh["quotes"]["stale"])
        self.assertFalse(fresh["stale"])
        self.assertTrue(stale["quotes"]["stale"])
        self.assertTrue(stale["stale"])
        self.assertIn("15 minutes", stale["warnings"][0])

    def test_weekend_with_fridays_close_is_not_red_for_quotes(self) -> None:
        payload = _fresh(
            now=et(2026, 12, 12, 11, 0),
            quotes_newest_at=et(2026, 12, 11, 16, 0),
            metrics_newest_at=et(2026, 12, 11, 18, 0),
        )
        self.assertFalse(payload["market_hours"])
        self.assertEqual(payload["quote_rule"], "last_close")
        self.assertFalse(payload["quotes"]["stale"])
        self.assertFalse(payload["metrics"]["stale"])
        self.assertFalse(payload["stale"])
        self.assertTrue(payload["last_session_close"].startswith("2026-12-11T16:00:00"))

    def test_weekend_quote_from_the_prior_session_is_red(self) -> None:
        late = _fresh(
            now=et(2026, 12, 12, 11, 0),
            quotes_newest_at=et(2026, 12, 11, 15, 0),
            metrics_newest_at=et(2026, 12, 11, 18, 0),
        )
        early = _fresh(
            now=et(2026, 12, 12, 11, 0),
            quotes_newest_at=et(2026, 12, 11, 12, 0),
            metrics_newest_at=et(2026, 12, 11, 18, 0),
        )
        self.assertFalse(late["quotes"]["stale"])
        self.assertTrue(early["quotes"]["stale"])
        self.assertIn("90-minute", early["quotes"]["warning"])

    def test_holiday_uses_the_previous_session_close(self) -> None:
        covered = _fresh(
            now=et(2026, 12, 25, 12, 0),
            quotes_newest_at=et(2026, 12, 24, 16, 0),
            metrics_newest_at=et(2026, 12, 24, 18, 0),
        )
        missed = _fresh(
            now=et(2026, 12, 25, 12, 0),
            quotes_newest_at=et(2026, 12, 23, 16, 0),
            metrics_newest_at=et(2026, 12, 24, 18, 0),
        )
        self.assertFalse(covered["market_hours"])
        self.assertFalse(covered["quotes"]["stale"])
        self.assertFalse(covered["stale"])
        self.assertTrue(missed["quotes"]["stale"])
        self.assertTrue(missed["last_session_close"].startswith("2026-12-24T16:00:00"))

    def test_premarket_keeps_the_prior_close_and_the_open_does_not(self) -> None:
        premarket = _fresh(
            now=et(2026, 12, 14, 8, 0),
            quotes_newest_at=et(2026, 12, 11, 16, 0),
            metrics_newest_at=et(2026, 12, 11, 18, 0),
        )
        opened = _fresh(
            now=et(2026, 12, 14, 10, 0),
            quotes_newest_at=et(2026, 12, 11, 16, 0),
            metrics_newest_at=et(2026, 12, 11, 18, 0),
        )
        self.assertFalse(premarket["quotes"]["stale"])
        self.assertFalse(premarket["market_hours"])
        self.assertTrue(opened["market_hours"])
        self.assertTrue(opened["quotes"]["stale"])
        self.assertIn("15 minutes", opened["quotes"]["warning"])

    def test_metrics_older_than_one_trading_day(self) -> None:
        monday = _fresh(
            now=et(2026, 12, 14, 10, 0),
            quotes_newest_at=et(2026, 12, 14, 9, 55),
            metrics_newest_at=et(2026, 12, 10, 18, 0),
        )
        friday_on_saturday = _fresh(
            now=et(2026, 12, 12, 11, 0),
            quotes_newest_at=et(2026, 12, 11, 16, 0),
            metrics_newest_at=et(2026, 12, 11, 18, 0),
        )
        wednesday_on_saturday = _fresh(
            now=et(2026, 12, 12, 11, 0),
            quotes_newest_at=et(2026, 12, 11, 16, 0),
            metrics_newest_at=et(2026, 12, 9, 18, 0),
        )
        self.assertTrue(monday["metrics"]["stale"])
        self.assertIn("older than one trading day", monday["metrics"]["warning"])
        self.assertFalse(friday_on_saturday["metrics"]["stale"])
        self.assertTrue(wednesday_on_saturday["metrics"]["stale"])

    def test_version_mismatch_names_the_restart_script(self) -> None:
        payload = _fresh(
            now=et(2026, 12, 12, 11, 0),
            quotes_newest_at=et(2026, 12, 11, 16, 0),
            metrics_newest_at=et(2026, 12, 11, 18, 0),
            running_version="0.9.15",
            disk_version="0.9.27",
        )
        self.assertTrue(payload["version"]["mismatch"])
        self.assertTrue(payload["stale"])
        self.assertFalse(payload["quotes"]["stale"])
        self.assertIn(RESTART_COMMAND, payload["version"]["warning"])
        self.assertIn("v0.9.15", payload["version"]["warning"])
        self.assertIn("v0.9.27", payload["version"]["warning"])

    def test_missing_ingest_schedule_is_red_on_a_fresh_weekend(self) -> None:
        payload = _fresh(
            now=et(2026, 12, 12, 11, 0),
            quotes_newest_at=et(2026, 12, 11, 16, 0),
            metrics_newest_at=et(2026, 12, 11, 18, 0),
            schedule_installed=False,
        )
        self.assertFalse(payload["quotes"]["stale"])
        self.assertTrue(payload["stale"])
        self.assertIn("Auto refresh is OFF", payload["schedule"]["warning"])
        self.assertEqual(payload["schedule"]["setup_anchor"], "setup-schedule")


class TodayViewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "t.db"
        self.conn = connect(init_db(self.path))

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _client(self) -> TestClient:
        def fake_connect(db_path=None):
            conn = sqlite3.connect(self.path)
            conn.row_factory = sqlite3.Row
            return conn

        patchers = [
            patch("investment_agent.dashboard.app.connect", fake_connect),
            patch("investment_agent.dashboard.app.init_db", lambda: self.path),
        ]
        for patcher in patchers:
            patcher.start()
        self.addCleanup(lambda: [item.stop() for item in patchers])
        return TestClient(app)

    def _prices(self, ticker: str, entry: float) -> str:
        return json.dumps(
            {
                "limit_buy_price": entry,
                "limit_sell_price": round(entry * 1.015, 4),
                "stop_price": round(entry * 0.9925, 4),
                "shares": 12,
            }
        )

    def _seed_names(self, day: str, *, score: int, allow: bool, bull: bool, blocked: bool) -> None:
        self.conn.execute(
            """
            INSERT INTO market_activity_evaluations
              (session_date_et, captured_at, slot, score, band, allow_trade, bull_gate_ok,
               exit_alert, components_json, summary)
            VALUES (?, ?, 'open', ?, 'band', ?, ?, 0, '{}', ?)
            """,
            (day, f"{day}T10:00:00-05:00", score, 1 if allow else 0, 1 if bull else 0, f"Market Activity {score}"),
        )
        for rank, ticker, confirm, opp, entry in (
            (1, "CCL", 80, 69, 18.5),
            (2, "DG", 74, 68, 22.0),
            (3, "IBM", 71, 67, 30.0),
        ):
            self.conn.execute(
                """
                INSERT INTO confirmation_evaluations
                  (session_date_et, captured_at, ticker, rank, score, passes, blocked_by_day,
                   components_json, summary)
                VALUES (?, ?, ?, ?, ?, ?, ?, '{}', 'stored')
                """,
                (
                    day,
                    f"{day}T10:00:00-05:00",
                    ticker,
                    rank,
                    confirm,
                    0 if blocked else 1,
                    1 if blocked else 0,
                ),
            )
            self.conn.execute(
                """
                INSERT INTO trade_proposals
                  (proposal_uuid, strategy_version, model_version, created_at, session_date_et,
                   ticker, direction, opportunity_score, factor_scores_json, plan_json,
                   risk_verdict, risk_checks_json, status)
                VALUES (?, 'v', 'm', ?, ?, ?, 'long', ?, '{}', ?, 'ok', '{}', 'proposed')
                """,
                (f"p-{day}-{ticker}", f"{day}T10:00:00", day, ticker, opp, self._prices(ticker, entry)),
            )

    def _seed_market_facts(self) -> None:
        start = date(2026, 10, 1)
        for offset in range(21):
            day = (start + timedelta(days=offset)).isoformat()
            close = 100 + offset * 0.5
            self.conn.execute(
                """
                INSERT INTO ohlcv_daily (ticker, date, open, high, low, close, volume)
                VALUES ('SPY', ?, ?, ?, ?, ?, 1000)
                """,
                (day, close, close, close, close),
            )
        self.conn.execute(
            """
            INSERT INTO macro_snapshots (captured_at, series_id, value, observation_date)
            VALUES ('2026-12-09T16:00:00-05:00', 'VIXCLS', 16.4, '2026-12-09')
            """
        )

    def _seed_cash_and_fills(self, *logs: dict) -> None:
        ensure_paper_accounts(self.conn)
        self.conn.execute(
            """
            UPDATE paper_balances
            SET settled_cash = 12400, unsettled_cash = 800, equity = 13200
            WHERE account_name = ?
            """,
            (ACCOUNT_GATE,),
        )
        self.conn.execute(
            """
            INSERT INTO paper_unsettled
              (account_name, amount, from_session_date_et, settle_on_et, created_at)
            VALUES (?, 800, '2026-12-08', '2026-12-10', '2026-12-08T16:00:00')
            """,
            (ACCOUNT_GATE,),
        )
        for row in logs:
            upsert_session_log(self.conn, row)
        set_setting(
            self.conn,
            HONEST_RESCORE_KEY,
            json.dumps(
                {
                    "ok": True,
                    "available": True,
                    "status": "rescored",
                    "fills_stored": 2,
                    "fills_rescored": 2,
                    "same_bar_target_wins_stored": 1,
                    "same_bar_target_wins_new": 0,
                    "voided_same_bar_wins": 1,
                    "stored": {"fills": 2, "wins": 2, "total_net_pnl": 65.0},
                    "honest": {"fills": 2, "wins": 1, "total_net_pnl": 40.0},
                }
            ),
        )

    def _commit(self) -> None:
        self.conn.commit()

    def test_today_module_does_not_call_slow_or_live_paths(self) -> None:
        text = (ROOT / "src/investment_agent/dashboard/today_view.py").read_text(encoding="utf-8")
        for banned in (
            "build_trading_day_status",
            "build_ranked_candidates",
            "build_trading_candidates",
            "set_kill_switch",
            "set_day_gate_mode",
            "EXECUTION_LIVE",
            "auto_engaged_kill_switch",
        ):
            self.assertNotIn(banned, text)

    def test_go_day_payload_shape(self) -> None:
        day = "2026-12-09"
        set_day_gate_mode(self.conn, "produce")
        self._seed_market_facts()
        self._seed_names(day, score=72, allow=True, bull=True, blocked=False)
        self._seed_cash_and_fills(
            {
                "session_date_et": "2026-12-07",
                "account_name": ACCOUNT_GATE,
                "ticker": "DG",
                "status": "complete",
                "scenario": "exit_target",
                "filled": True,
                "net_pnl": 25.0,
            },
            {
                "session_date_et": day,
                "account_name": ACCOUNT_GATE,
                "ticker": "CCL",
                "status": "complete",
                "scenario": "exit_target",
                "filled": True,
                "net_pnl": 40.0,
            },
        )
        self._commit()
        payload = build_today_view(self.conn, now=et(2026, 12, 9, 10, 30))
        self.assertEqual(payload["verdict"], "GO")
        self.assertIn("Market Activity 72", payload["reason"])
        self.assertIn("meets the produce floor of 50", payload["reason"])
        self.assertIn("+10.00%", payload["reason"])
        self.assertIn("VIX is 16.4", payload["reason"])
        self.assertIn("Kill switch is OFF", payload["reason"])
        self.assertEqual(len(payload["picks"]), 3)
        first = payload["picks"][0]
        self.assertTrue(PICK_KEYS <= set(first))
        self.assertEqual(first["ticker"], "CCL")
        self.assertEqual(first["opportunity_score"], 69)
        self.assertEqual(first["confirmation_score"], 80)
        self.assertEqual(first["entry"], 18.5)
        self.assertEqual(first["target"], 18.7775)
        self.assertEqual(first["stop"], 18.3613)
        self.assertEqual(first["shares"], 12)
        self.assertIn("Filled", first["why"])
        self.assertIsNone(first["why_no_fill"])
        self.assertNotIn("Filled", payload["picks"][1]["why"])
        self.assertEqual(payload["cash"]["settled_cash"], 12400.0)
        self.assertEqual(payload["cash"]["next_release"]["settle_on_et"], "2026-12-10")
        self.assertEqual(payload["cash"]["next_release"]["amount"], 800.0)
        self.assertEqual(payload["pnl"]["today_net"], 40.0)
        self.assertEqual(payload["pnl"]["today_fills"], 1)
        self.assertEqual(payload["pnl"]["week_net"], 65.0)
        self.assertEqual(payload["pnl"]["week_fills"], 2)
        self.assertEqual(payload["pnl"]["go_live_fills"], 2)
        self.assertEqual(payload["pnl"]["go_live_minimum"], 50)
        self.assertIn("Stored $65.00", payload["honest"]["line"])
        self.assertIn("Honest $40.00", payload["honest"]["line"])
        self.assertTrue(payload["honest"]["available"])

    def test_day_blocked_book_stays_on_the_table(self) -> None:
        day = "2026-12-09"
        set_day_gate_mode(self.conn, "produce")
        self._seed_names(day, score=43, allow=False, bull=False, blocked=True)
        upsert_session_log(
            self.conn,
            {
                "session_date_et": day,
                "account_name": ACCOUNT_GATE,
                "status": "propose_failed",
                "scenario": "propose_failed",
                "filled": False,
                "detail": "No top pick available to propose",
            },
        )
        self._commit()
        payload = build_today_view(self.conn, now=et(2026, 12, 9, 10, 30))
        self.assertEqual(payload["verdict"], "NO TRADE")
        self.assertIn("is below the produce floor of 50", payload["reason"])
        self.assertEqual([row["ticker"] for row in payload["picks"]], ["CCL", "DG", "IBM"])
        self.assertTrue(all(row["why_no_fill"] == "propose_failed" for row in payload["picks"]))
        self.assertIn("No fill: propose_failed", payload["picks"][0]["why"])
        self.assertIn("43", payload["picks"][0]["why"])

    def test_propose_failure_reason_shows_in_the_why_column(self) -> None:
        day = "2026-12-09"
        set_day_gate_mode(self.conn, "produce")
        self._seed_market_facts()
        self._seed_names(day, score=72, allow=True, bull=True, blocked=False)
        reason = "CCL: Risk Engine: Reward:risk 1.34 below minimum 1.5"
        upsert_session_log(
            self.conn,
            {
                "session_date_et": day,
                "account_name": ACCOUNT_GATE,
                "status": "no_signal",
                "scenario": "propose_failed",
                "filled": False,
                "detail": reason,
            },
        )
        self._commit()
        payload = build_today_view(self.conn, now=et(2026, 12, 9, 10, 30))
        first = payload["picks"][0]
        self.assertEqual(first["why_no_fill"], reason)
        self.assertIn("Reward:risk 1.34", first["why"])
        self.assertIn("Risk Engine", first["why"])

    def test_kill_switch_and_a_closed_market_are_no_trade(self) -> None:
        day = "2026-12-11"
        set_day_gate_mode(self.conn, "produce")
        self._seed_names(day, score=72, allow=True, bull=True, blocked=False)
        set_kill_switch(self.conn, True)
        self._commit()
        killed = build_today_view(self.conn, now=et(2026, 12, 11, 10, 30))
        self.assertEqual(killed["verdict"], "NO TRADE")
        self.assertIn("Kill switch is ON", killed["reason"])
        self.assertIn("meets the produce floor of 50", killed["reason"])
        set_kill_switch(self.conn, False)
        self._commit()
        closed = build_today_view(self.conn, now=et(2026, 12, 12, 11, 0))
        self.assertEqual(closed["verdict"], "NO TRADE")
        self.assertIn("The market is closed.", closed["reason"])
        self.assertEqual(closed["picks_session_date_et"], day)
        self.assertEqual(len(closed["picks"]), 3)

    def test_preserve_floor_is_60_and_needs_the_bull_gate(self) -> None:
        day = "2026-12-09"
        set_day_gate_mode(self.conn, "preserve")
        self._seed_names(day, score=65, allow=True, bull=False, blocked=False)
        self._commit()
        payload = build_today_view(self.conn, now=et(2026, 12, 9, 10, 30))
        self.assertEqual(payload["verdict"], "NO TRADE")
        self.assertIn("meets the preserve floor of 60", payload["reason"])
        self.assertIn("Bull gate is off", payload["reason"])
        self.assertEqual(payload["trade_day"]["required_floor"], 60)

    def test_routes_are_get_only_and_do_not_write(self) -> None:
        day = "2026-12-09"
        set_day_gate_mode(self.conn, "produce")
        self._seed_names(day, score=72, allow=True, bull=True, blocked=False)
        self._seed_cash_and_fills()
        self._commit()
        before_settings = get_setting(self.conn, HONEST_RESCORE_KEY, "")
        before_logs = self.conn.execute("SELECT COUNT(*) AS n FROM paper_session_logs").fetchone()["n"]
        client = self._client()
        with patch("investment_agent.dashboard.today_view._now_et", return_value=et(2026, 12, 9, 10, 30)):
            today = client.get("/api/ops/today")
            fresh = client.get("/api/data/freshness")
        self.assertEqual(today.status_code, 200)
        self.assertEqual(fresh.status_code, 200)
        body = today.json()
        self.assertEqual(body["verdict"], "GO")
        self.assertEqual(len(body["picks"]), 3)
        self.assertIn("settled_cash", body["cash"])
        self.assertIn("next_release", body["cash"])
        for key in ("today_net", "week_net", "go_live_fills", "go_live_minimum"):
            self.assertIn(key, body["pnl"])
        self.assertIn("line", body["honest"])
        self.assertIn("warnings", fresh.json())
        self.assertIn("version", fresh.json())
        self.assertIn("screener", fresh.json())
        methods = {}
        for route in app.routes:
            path = getattr(route, "path", None)
            if path in {"/api/ops/today", "/api/data/freshness"}:
                methods[path] = set(getattr(route, "methods", set()))
        self.assertEqual(methods["/api/ops/today"], {"GET"})
        self.assertEqual(methods["/api/data/freshness"], {"GET"})
        again = connect(self.path)
        try:
            self.assertEqual(get_setting(again, HONEST_RESCORE_KEY, ""), before_settings)
            logs = again.execute("SELECT COUNT(*) AS n FROM paper_session_logs").fetchone()["n"]
            self.assertEqual(logs, before_logs)
        finally:
            again.close()
        html = client.get("/").text
        self.assertIn('id="today-panel"', html)
        self.assertIn('id="data-freshness"', html)
        self.assertIn('id="setup-schedule"', html)
        self.assertLess(html.index('id="today-panel"'), html.index("Automation ops"))

    def test_freshness_route_flags_a_stale_open_and_a_version_mismatch(self) -> None:
        self.conn.execute("INSERT INTO watchlist (ticker, active) VALUES ('SPY', 1)")
        self.conn.execute(
            """
            INSERT INTO quotes (ticker, captured_at, price)
            VALUES ('SPY', '2026-12-09T14:44:00-05:00', 100)
            """
        )
        self.conn.execute(
            """
            INSERT INTO ticker_metrics (ticker, computed_at, meets_liquidity_min, near_swing_target)
            VALUES ('SPY', '2026-12-09T14:00:00-05:00', 1, 1)
            """
        )
        self.conn.execute(
            """
            INSERT INTO screener_runs (run_type, started_at, finished_at, params_json, status)
            VALUES ('period', '2026-12-09T08:00:00-05:00', '2026-12-09T08:05:00-05:00', '{}', 'completed')
            """
        )
        self._commit()
        client = self._client()
        with (
            patch("investment_agent.dashboard.today_view._now_et", return_value=et(2026, 12, 9, 15, 0)),
            patch("investment_agent.dashboard.today_view.ingest_schedule_installed", return_value=True),
            patch("investment_agent.dashboard.today_view.read_code_version", return_value="0.9.15"),
        ):
            payload = client.get("/api/data/freshness").json()
        self.assertTrue(payload["stale"])
        self.assertTrue(payload["market_hours"])
        self.assertTrue(payload["quotes"]["stale"])
        self.assertIn("15 minutes", " ".join(payload["warnings"]))
        self.assertTrue(payload["version"]["mismatch"])
        self.assertIn(RESTART_COMMAND, " ".join(payload["warnings"]))
        self.assertIn("2026-12-09", payload["screener"]["last_at"])
        direct = build_freshness(self.conn, now=et(2026, 12, 12, 11, 0))
        self.assertIn("quotes", direct)
        self.assertIn("metrics", direct)

    def test_closed_day_labels_market_activity_as_last_close_read(self) -> None:
        day = "2026-12-11"
        set_day_gate_mode(self.conn, "produce")
        self._seed_names(day, score=72, allow=True, bull=True, blocked=False)
        detail = json.dumps(
            {
                "market_breadth": {"summary": "8 up, 2 down"},
                "vwap_trend": {"summary": "SPY above VWAP"},
            }
        )
        self.conn.execute(
            """
            UPDATE market_activity_evaluations
            SET v0_score = 72, full_score = 68, gate_source = 'v0',
                components_json = ?, component_detail_json = ?
            WHERE session_date_et = ?
            """,
            ('{"market_breadth": 61, "vwap_trend": 55}', detail, day),
        )
        self._commit()
        closed = build_today_view(self.conn, now=et(2026, 12, 12, 11, 0))
        panel = closed["market_activity_panel"]
        self.assertEqual(panel["reading_label"], "Last close read (2026-12-11)")
        self.assertIn("Last close read (2026-12-11)", closed["reason"])
        self.assertEqual(panel["v0_score"], 72)
        self.assertEqual(panel["full_score"], 68)
        self.assertEqual(panel["gate_using"], "6-part score")
        self.assertIn("8 up, 2 down", panel["breadth_summary"])
        self.assertIn("SPY above VWAP", panel["vwap_summary"])
        live = build_today_view(self.conn, now=et(2026, 12, 11, 10, 30))
        self.assertIsNone(live["market_activity_panel"]["reading_label"])
        self.assertNotIn("Last close read", live["reason"])
        html = (ROOT / "src/investment_agent/dashboard/templates/dashboard.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("Gate score (6 parts)", html)
        self.assertIn("Full score (8 parts, shadow)", html)
        self.assertIn('id="today-market"', html)
        self.assertNotIn("Breadth: ${breadth}", html)
        self.assertNotIn("VWAP: ${vwap}", html)


if __name__ == "__main__":
    unittest.main()
