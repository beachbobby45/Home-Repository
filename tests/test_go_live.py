"""Stricter go-live bar: bounds, profit factor, control p-value, calendar, written go."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.account import set_setting
from investment_agent.db import connect, init_db
from investment_agent.execution.go_live import (
    EARLIEST_LIVE_DATE,
    assess_go_live,
    break_even_win_rate,
)
from investment_agent.execution.paper_ledger import (
    ACCOUNT_GATE,
    ensure_paper_accounts,
    paper_scoreboard,
    upsert_session_log,
)
from investment_agent.execution.random_control import save_random_control_summary


def _weekdays_ending(end: str, count: int) -> list[str]:
    day = date.fromisoformat(end)
    out: list[str] = []
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day -= timedelta(days=1)
    return sorted(out)


class GoLiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = connect(init_db(Path(self.tmp.name) / "t.db"))
        ensure_paper_accounts(self.conn, starting_cash=15_000)
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _seed_passing_book(self) -> None:
        days = _weekdays_ending("2026-12-11", 60)
        for index, day in enumerate(days):
            win = index % 3 != 2
            upsert_session_log(
                self.conn,
                {
                    "session_date_et": day,
                    "account_name": ACCOUNT_GATE,
                    "ticker": "AAA",
                    "status": "complete",
                    "scenario": "exit_target" if win else "exit_stop",
                    "filled": True,
                    "exit_reason": "target" if win else "stop",
                    "net_pnl": 30.0 if win else -15.0,
                    "shares": 10,
                    "entry_price": 100.0,
                },
            )
        save_random_control_summary(
            self.conn,
            {"beats_random": True, "p_value": 0.04, "ok": True},
        )
        set_setting(self.conn, "bob_written_go", "2027-01-04 Bob")
        self.conn.commit()

    def test_break_even_at_two_to_one_is_one_third(self) -> None:
        self.assertAlmostEqual(break_even_win_rate([2.0, 2.0, -1.0]), 1.0 / 3.0, places=4)

    def test_full_bar_passes_only_on_or_after_earliest_live_date(self) -> None:
        self._seed_passing_book()
        early = assess_go_live(self.conn, since="2026-09-01", as_of=date(2026, 12, 13))
        self.assertFalse(early["paper_pass"])
        self.assertIn("earliest_live_date", early["blocking"])
        self.assertGreaterEqual(early["fills"]["have"], 50)
        self.assertEqual(early["fills"]["progress_target"], 100)
        self.assertGreater(early["expectancy_lower_90"], 0)
        self.assertGreater(early["win_rate_lower_90"], early["break_even_win_rate"])
        self.assertGreaterEqual(early["profit_factor"], 1.3)
        self.assertLessEqual(early["drawdown_pct"], 10.0)
        self.assertGreater(early["weekly_equity_slope"], 0)
        self.assertAlmostEqual(early["break_even_win_rate"], 15.0 / 45.0, places=3)

        ready = assess_go_live(self.conn, since="2026-09-01", as_of=date(2027, 1, 6))
        self.assertEqual(EARLIEST_LIVE_DATE.isoformat(), "2027-01-04")
        self.assertTrue(ready["checks"]["written_go"])
        self.assertTrue(ready["checks"]["beats_random_p10"])
        self.assertTrue(ready["paper_pass"], ready["blocking"])
        board = paper_scoreboard(self.conn, until="2027-01-06")
        # Scoreboard uses today's calendar date, which is still before 2027-01-04.
        self.assertFalse(board["paper_pass"])
        self.assertIn("go_live", board)
        self.assertIn("legacy_paper_pass", board)

    def test_short_sample_shows_progress_and_does_not_pass(self) -> None:
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-10-20",
                "account_name": ACCOUNT_GATE,
                "ticker": "AAA",
                "status": "complete",
                "filled": True,
                "net_pnl": 10.0,
            },
        )
        self.conn.commit()
        report = assess_go_live(self.conn, as_of=date(2027, 1, 6))
        self.assertEqual(report["fills"]["have"], 1)
        self.assertEqual(report["fills"]["toward_100"], 1)
        self.assertFalse(report["checks"]["fills_min_50"])
        self.assertFalse(report["paper_pass"])


if __name__ == "__main__":
    unittest.main()
