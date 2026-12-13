"""Honest paper fills: same-bar ambiguity, entry window, gaps, slippage, fees."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import connect, init_db
from investment_agent.execution.paper_ledger import (
    ACCOUNT_GATE,
    ensure_paper_accounts,
    upsert_session_log,
)
from investment_agent.execution.paper_rescore import rescore_logged_fills
from investment_agent.execution.paper_sim import (
    ENTRY_TYPE_OPENING_DRIVE,
    ENTRY_TYPE_STANDARD,
    RULES_HONEST,
    RULES_LEGACY,
    simulate_round_trip_5m,
)
from investment_agent.finance import regulatory_sell_fee


def _bar(ts: str, *, open_: float, high: float, low: float, close: float) -> dict:
    return {"ts": ts, "open": open_, "high": high, "low": low, "close": close}


class SameBarPolicyTests(unittest.TestCase):
    def _ambiguous(self) -> list[dict]:
        # One 5m bar trades through 99.50 and touches the 101 target. Close is red.
        return [
            _bar(
                "2026-10-16T10:00:00-04:00",
                open_=100.0,
                high=101.4,
                low=99.0,
                close=99.2,
            )
        ]

    def test_legacy_books_same_bar_target_as_a_win(self) -> None:
        sim = simulate_round_trip_5m(
            self._ambiguous(),
            buy=99.5,
            sell=101.0,
            stop=98.5,
            shares=10,
            buy_fee=0,
            sell_fee=0,
            rules=RULES_LEGACY,
        )
        self.assertEqual(sim["scenario"], "exit_target_same_bar_as_fill")
        self.assertEqual(sim["exit_reason"], "target")
        self.assertGreater(sim["net_pnl"], 0)

    def test_honest_does_not_book_unknowable_same_bar_target(self) -> None:
        sim = simulate_round_trip_5m(
            self._ambiguous(),
            buy=99.5,
            sell=101.0,
            stop=98.5,
            shares=10,
            buy_fee=0,
            sell_fee=0,
            rules=RULES_HONEST,
            session_date="2026-10-16",
        )
        self.assertNotEqual(sim["scenario"], "exit_target_same_bar_as_fill")
        self.assertEqual(sim["exit_reason"], "eod_flatten")
        self.assertTrue(sim["flatten_alert"])
        self.assertEqual(sim["same_bar_resolution"], "same_bar_target_deferred")
        self.assertLess(sim["net_pnl"], 0)

    def test_same_bar_stop_is_stop_first(self) -> None:
        bars = [
            _bar(
                "2026-10-16T10:00:00-04:00",
                open_=100.0,
                high=101.4,
                low=98.0,
                close=100.2,
            )
        ]
        sim = simulate_round_trip_5m(
            bars,
            buy=99.5,
            sell=101.0,
            stop=98.5,
            shares=10,
            buy_fee=0,
            sell_fee=0,
            rules=RULES_HONEST,
            session_date="2026-10-16",
        )
        self.assertEqual(sim["exit_reason"], "stop")
        self.assertEqual(sim["scenario"], "exit_stop_same_bar_as_fill")
        self.assertLess(sim["net_pnl"], 0)

    def test_later_bar_target_still_counts(self) -> None:
        bars = [
            _bar("2026-10-16T10:00:00-04:00", open_=100, high=100.4, low=99.0, close=99.8),
            _bar("2026-10-16T10:05:00-04:00", open_=99.8, high=101.6, low=99.7, close=101.2),
        ]
        sim = simulate_round_trip_5m(
            bars,
            buy=99.5,
            sell=101.0,
            stop=98.5,
            shares=10,
            buy_fee=0,
            sell_fee=0,
            rules=RULES_HONEST,
            session_date="2026-10-16",
        )
        self.assertEqual(sim["exit_reason"], "target")
        self.assertEqual(sim["scenario"], "exit_target")
        self.assertGreater(sim["net_pnl"], 0)

    def test_minute_bars_can_confirm_target_after_the_fill(self) -> None:
        five = [
            _bar("2026-10-16T10:00:00-04:00", open_=100, high=101.4, low=99.0, close=101.1)
        ]
        minutes = [
            _bar("2026-10-16T10:00:00-04:00", open_=100, high=100.2, low=99.8, close=100.0),
            _bar("2026-10-16T10:01:00-04:00", open_=100, high=100.1, low=99.0, close=99.6),
            _bar("2026-10-16T10:03:00-04:00", open_=99.6, high=101.4, low=99.5, close=101.1),
        ]
        sim = simulate_round_trip_5m(
            five,
            buy=99.5,
            sell=101.0,
            stop=98.5,
            shares=10,
            buy_fee=0,
            sell_fee=0,
            minute_bars=minutes,
            session_date="2026-10-16",
        )
        self.assertEqual(sim["exit_reason"], "target")
        self.assertEqual(sim["same_bar_resolution"], "minute_bars")
        self.assertNotIn("same_bar_as_fill", sim["scenario"])

    def test_minute_bars_ignore_a_target_that_prints_before_the_fill(self) -> None:
        five = [
            _bar("2026-10-16T10:00:00-04:00", open_=100, high=101.4, low=99.0, close=99.4)
        ]
        minutes = [
            _bar("2026-10-16T10:00:00-04:00", open_=100, high=101.4, low=100.2, close=101.0),
            _bar("2026-10-16T10:02:00-04:00", open_=101.0, high=101.1, low=99.0, close=99.4),
        ]
        sim = simulate_round_trip_5m(
            five,
            buy=99.5,
            sell=101.0,
            stop=98.5,
            shares=10,
            buy_fee=0,
            sell_fee=0,
            minute_bars=minutes,
            session_date="2026-10-16",
        )
        self.assertNotEqual(sim["exit_reason"], "target")
        self.assertEqual(sim["exit_reason"], "eod_flatten")


class EntryWindowTests(unittest.TestCase):
    def test_standard_entry_ignores_the_opening_print(self) -> None:
        bars = [
            _bar("2026-10-16T09:35:00-04:00", open_=100, high=100.2, low=99.0, close=99.4),
            _bar("2026-10-16T10:30:00-04:00", open_=100, high=100.4, low=99.8, close=100.1),
        ]
        sim = simulate_round_trip_5m(
            bars,
            buy=99.5,
            sell=101.0,
            stop=98.5,
            shares=10,
            buy_fee=0,
            sell_fee=0,
            entry_type=ENTRY_TYPE_STANDARD,
            session_date="2026-10-16",
        )
        self.assertFalse(sim["filled"])
        self.assertEqual(sim["scenario"], "no_fill_by_1130")
        self.assertEqual(sim["entry_type"], ENTRY_TYPE_STANDARD)

    def test_opening_drive_is_a_separate_entry_type(self) -> None:
        bars = [
            _bar("2026-10-16T09:40:00-04:00", open_=100, high=100.2, low=99.0, close=99.6),
            _bar("2026-10-16T10:05:00-04:00", open_=99.6, high=101.5, low=99.5, close=101.2),
        ]
        standard = simulate_round_trip_5m(
            bars,
            buy=99.5,
            sell=101.0,
            stop=98.5,
            shares=10,
            buy_fee=0,
            sell_fee=0,
            entry_type=ENTRY_TYPE_STANDARD,
            session_date="2026-10-16",
        )
        drive = simulate_round_trip_5m(
            bars,
            buy=99.5,
            sell=101.0,
            stop=98.5,
            shares=10,
            buy_fee=0,
            sell_fee=0,
            entry_type=ENTRY_TYPE_OPENING_DRIVE,
            session_date="2026-10-16",
        )
        self.assertFalse(standard["filled"])
        self.assertTrue(drive["filled"])
        self.assertEqual(drive["entry_type"], ENTRY_TYPE_OPENING_DRIVE)
        self.assertEqual(drive["exit_reason"], "target")
        self.assertIn("Opening Drive", drive["detail"])


class GapSlippageFeeTests(unittest.TestCase):
    def test_stop_gaps_through_at_the_open(self) -> None:
        bars = [
            _bar("2026-10-16T10:00:00-04:00", open_=100, high=100.4, low=99.0, close=99.8),
            _bar("2026-10-16T10:05:00-04:00", open_=97.0, high=97.4, low=96.5, close=97.1),
        ]
        sim = simulate_round_trip_5m(
            bars,
            buy=99.5,
            sell=101.0,
            stop=98.5,
            shares=10,
            buy_fee=0,
            sell_fee=0,
            slippage_bps=0,
            session_date="2026-10-16",
        )
        self.assertTrue(sim["gap_stop"])
        self.assertEqual(sim["exit_reason"], "stop")
        self.assertEqual(sim["exit_price_raw"], 97.0)
        self.assertLess(sim["exit_price"], 98.5)

    def test_slippage_is_adverse_on_both_sides(self) -> None:
        bars = [
            _bar("2026-10-16T10:00:00-04:00", open_=100, high=100.4, low=99.0, close=99.8),
            _bar("2026-10-16T10:05:00-04:00", open_=99.8, high=101.6, low=99.7, close=101.2),
        ]
        sim = simulate_round_trip_5m(
            bars,
            buy=100.0,
            sell=101.5,
            stop=98.0,
            shares=10,
            buy_fee=0,
            sell_fee=0,
            slippage_bps=1.5,
            session_date="2026-10-16",
        )
        self.assertGreater(sim["entry_price"], 100.0)
        self.assertLess(sim["exit_price"], 101.5)
        self.assertEqual(sim["slippage_bps"], 1.5)

    def test_regulatory_sell_fees(self) -> None:
        small = regulatory_sell_fee(10, 400.0, session_date="2026-10-16")
        self.assertEqual(small, round(10 * 0.000003, 6))
        at_cap = regulatory_sell_fee(40, 500.0, session_date="2026-12-31")
        self.assertEqual(at_cap, round(40 * 0.000003, 6))
        sec = regulatory_sell_fee(100, 1_000_000.0, session_date="2026-10-16")
        self.assertAlmostEqual(sec, 20.60 + 100 * 0.000003, places=6)
        before = regulatory_sell_fee(100, 10_000.0, session_date="2026-12-31")
        on_day = regulatory_sell_fee(100, 10_000.0, session_date="2027-01-01")
        waived = regulatory_sell_fee(50, 10_000.0, session_date="2027-01-02")
        self.assertAlmostEqual(on_day - before, min(100 * 0.000195, 9.79), places=6)
        self.assertAlmostEqual(
            waived,
            regulatory_sell_fee(50, 10_000.0, session_date="2026-12-31"),
            places=6,
        )
        capped = regulatory_sell_fee(1_000_000, 10_000.0, session_date="2027-06-01")
        self.assertLess(capped, 9.79 + 10_000 / 1_000_000 * 20.60 + 1_000_000 * 0.000003 + 0.01)
        self.assertGreater(capped, 9.79)


class RescoreTests(unittest.TestCase):
    def test_two_of_three_same_bar_wins_are_removed(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = connect(init_db(Path(tmp.name) / "t.db"))
        self.addCleanup(conn.close)
        ensure_paper_accounts(conn, starting_cash=15_000)
        cases = [
            (
                "2026-10-20",
                "AAA",
                [_bar("2026-10-20T10:00:00-04:00", open_=100, high=101.4, low=99.0, close=99.2)],
                "exit_target_same_bar_as_fill",
                15.0,
            ),
            (
                "2026-10-21",
                "BBB",
                [
                    _bar("2026-10-21T10:00:00-04:00", open_=100, high=101.4, low=99.0, close=100.2),
                    _bar("2026-10-21T10:10:00-04:00", open_=100.2, high=100.3, low=98.0, close=98.4),
                ],
                "exit_target_same_bar_as_fill",
                15.0,
            ),
            (
                "2026-10-22",
                "CCC",
                [
                    _bar("2026-10-22T10:00:00-04:00", open_=100, high=100.4, low=99.0, close=99.8),
                    _bar("2026-10-22T10:15:00-04:00", open_=99.8, high=101.6, low=99.7, close=101.2),
                ],
                "exit_target",
                15.0,
            ),
        ]
        for day, ticker, bars, scenario, net in cases:
            upsert_session_log(
                conn,
                {
                    "session_date_et": day,
                    "account_name": ACCOUNT_GATE,
                    "ticker": ticker,
                    "status": "complete",
                    "scenario": scenario,
                    "filled": True,
                    "exit_reason": "target",
                    "entry_price": 99.5,
                    "exit_price": 101.0,
                    "shares": 10,
                    "net_pnl": net,
                    "payload_json": json.dumps(
                        {
                            "limit_buy": 99.5,
                            "limit_sell": 101.0,
                            "stop": 98.5,
                            "bars": bars,
                            "entry_type": "standard",
                        }
                    ),
                },
            )
        conn.commit()
        summary = rescore_logged_fills(conn, account_name=ACCOUNT_GATE)
        self.assertEqual(summary["fills_stored"], 3)
        self.assertEqual(summary["fills_rescored"], 3)
        self.assertEqual(summary["same_bar_target_wins_stored"], 2)
        self.assertEqual(summary["same_bar_target_wins_new"], 0)
        self.assertEqual(summary["stored"]["wins"], 3)
        self.assertEqual(summary["honest"]["wins"], 1)
        self.assertLess(summary["honest"]["total_net_pnl"], summary["stored"]["total_net_pnl"])
        reasons = {row["ticker"]: row["new_exit_reason"] for row in summary["rows"]}
        self.assertEqual(reasons["AAA"], "eod_flatten")
        self.assertEqual(reasons["BBB"], "stop")
        self.assertEqual(reasons["CCC"], "target")


if __name__ == "__main__":
    unittest.main()
