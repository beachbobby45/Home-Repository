"""Honest paper fills: same-bar ambiguity, entry window, gaps, slippage, fees."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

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
    FILL_MODE_TOUCH,
    FILL_MODE_TRADE_THROUGH,
    RULES_HONEST,
    RULES_LEGACY,
    simulate_round_trip_5m,
)
from investment_agent.finance import regulatory_sell_fee
from investment_agent.strategy import (
    MAX_STOP_RISK_DOLLARS,
    STOP_PCT,
    TARGET_PCT,
    max_shares_for_stop_risk,
)

ET = ZoneInfo("America/New_York")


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
            _bar("2026-10-16T10:00:00-04:00", open_=100.2, high=100.4, low=99.0, close=99.8),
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


class FallingKnifeFillTests(unittest.TestCase):
    """Honest limit buys fill only on a pullback from above the limit.

    A bar that opens at or below the buy is already through the resting
    order. The 10:00 ET case is the one that used to gap-stop past the
    $50 cap: the stock crashed through buy and stop before the entry
    window, and the 10:00 bar opened below both.
    """

    def _levels(self) -> tuple[float, float, float, int]:
        buy = 100.0
        stop = round(buy * (1.0 - STOP_PCT / 100.0), 2)
        sell = round(buy * (1.0 + TARGET_PCT / 100.0), 2)
        shares = max_shares_for_stop_risk(buy, stop=stop)
        return buy, sell, stop, shares

    def _sim(
        self,
        bars: list[dict],
        *,
        mode: str = FILL_MODE_TRADE_THROUGH,
        entry_type: str = ENTRY_TYPE_STANDARD,
        rules: str = RULES_HONEST,
        as_of: datetime | None = None,
        minutes: list[dict] | None = None,
        slippage_bps: float | None = None,
    ) -> dict:
        buy, sell, stop, shares = self._levels()
        kwargs: dict = {
            "buy": buy,
            "sell": sell,
            "stop": stop,
            "shares": shares,
            "buy_fee": 0,
            "sell_fee": 0,
            "fill_mode": mode,
            "entry_type": entry_type,
            "rules": rules,
            "session_date": "2026-10-16",
            "as_of_et": as_of,
            "minute_bars": minutes,
        }
        if slippage_bps is not None:
            kwargs["slippage_bps"] = slippage_bps
        return simulate_round_trip_5m(bars, **kwargs)

    def test_strategy_geometry_stays_inside_the_stop_cap(self) -> None:
        buy, sell, stop, shares = self._levels()
        self.assertEqual(TARGET_PCT, 1.50)
        self.assertEqual(STOP_PCT, 0.75)
        self.assertEqual(stop, 99.25)
        self.assertEqual(sell, 101.5)
        self.assertEqual(MAX_STOP_RISK_DOLLARS, 50.0)
        self.assertLessEqual(shares * (buy - stop), MAX_STOP_RISK_DOLLARS)
        self.assertGreater((sell - buy) / (buy - stop), 1.5)

    def test_pre_1000_crash_does_not_fill_the_1000_bar(self) -> None:
        buy, _, stop, shares = self._levels()
        crashed_open = 96.40
        bars = [
            # Opens above the limit, then crashes through buy and stop.
            # Standard entries ignore this bar because it is before 10:00 ET.
            _bar("2026-10-16T09:35:00-04:00", open_=101.20, high=101.40, low=96.00, close=96.50),
            # Already below buy and stop when the entry window opens.
            _bar(
                "2026-10-16T10:00:00-04:00",
                open_=crashed_open,
                high=96.90,
                low=95.80,
                close=96.20,
            ),
            _bar("2026-10-16T11:00:00-04:00", open_=96.10, high=96.80, low=95.70, close=96.30),
        ]
        avoided = shares * (buy - crashed_open)
        self.assertGreater(avoided, MAX_STOP_RISK_DOLLARS * 4)
        self.assertLess(crashed_open, stop)
        for mode in (FILL_MODE_TOUCH, FILL_MODE_TRADE_THROUGH):
            with self.subTest(mode=mode):
                sim = self._sim(bars, mode=mode)
                self.assertFalse(sim["filled"])
                self.assertEqual(sim["net_pnl"], 0.0)
                self.assertEqual(sim["scenario"], "no_fill_by_1130")
                self.assertNotEqual(sim.get("exit_reason"), "stop")
                self.assertNotIn("gap", sim.get("scenario", ""))
                self.assertIn("opened at or below the limit", sim["detail"])
                self.assertEqual(sim["entry_type"], ENTRY_TYPE_STANDARD)
                self.assertEqual(sim["rules"], RULES_HONEST)

    def test_gap_open_below_buy_that_never_recovers_does_not_fill(self) -> None:
        bars = [
            _bar("2026-10-16T10:00:00-04:00", open_=99.40, high=99.80, low=99.30, close=99.50),
            _bar("2026-10-16T11:30:00-04:00", open_=99.10, high=99.60, low=99.00, close=99.20),
            _bar("2026-10-16T12:25:00-04:00", open_=99.00, high=99.40, low=98.80, close=98.95),
        ]
        for mode in (FILL_MODE_TOUCH, FILL_MODE_TRADE_THROUGH):
            with self.subTest(mode=mode):
                sim = self._sim(bars, mode=mode)
                self.assertFalse(sim["filled"])
                self.assertEqual(sim["scenario"], "no_fill_by_1130")
                self.assertEqual(sim["net_pnl"], 0.0)
                self.assertIn("opened at or below the limit", sim["detail"])

    def test_normal_pullback_from_above_still_fills(self) -> None:
        buy, sell, _, _ = self._levels()
        bars = [
            _bar("2026-10-16T10:00:00-04:00", open_=100.45, high=100.60, low=99.70, close=99.85),
            _bar("2026-10-16T10:05:00-04:00", open_=99.85, high=101.70, low=99.80, close=101.55),
        ]
        for mode in (FILL_MODE_TOUCH, FILL_MODE_TRADE_THROUGH):
            with self.subTest(mode=mode):
                sim = self._sim(bars, mode=mode)
                self.assertTrue(sim["filled"])
                self.assertEqual(sim["exit_reason"], "target")
                self.assertIn("10:00:00", sim["fill_ts"])
                self.assertGreater(sim["entry_price"], buy)
                self.assertLess(sim["exit_price"], sell)
                self.assertEqual(sim["slippage_bps"], 1.5)
                self.assertGreater(sim["net_pnl"], 0)

    def test_exact_touch_fills_only_in_touch_mode_when_open_is_above(self) -> None:
        bars = [
            _bar("2026-10-16T10:00:00-04:00", open_=100.40, high=100.50, low=100.00, close=100.10),
            _bar("2026-10-16T10:15:00-04:00", open_=100.10, high=101.70, low=100.05, close=101.50),
        ]
        touch = self._sim(bars, mode=FILL_MODE_TOUCH)
        through = self._sim(bars, mode=FILL_MODE_TRADE_THROUGH)
        self.assertTrue(touch["filled"])
        self.assertEqual(touch["exit_reason"], "target")
        self.assertFalse(through["filled"])
        self.assertEqual(through["scenario"], "no_fill_by_1130")

    def test_open_exactly_at_the_limit_does_not_fill(self) -> None:
        bars = [
            _bar("2026-10-16T10:00:00-04:00", open_=100.00, high=100.30, low=99.40, close=99.70),
        ]
        for mode in (FILL_MODE_TOUCH, FILL_MODE_TRADE_THROUGH):
            with self.subTest(mode=mode):
                sim = self._sim(bars, mode=mode)
                self.assertFalse(sim["filled"])
                self.assertEqual(sim["net_pnl"], 0.0)
                self.assertIn("opened at or below the limit", sim["detail"])

    def test_recovery_then_pullback_before_1230_still_fills(self) -> None:
        bars = [
            _bar("2026-10-16T09:45:00-04:00", open_=101.00, high=101.20, low=96.50, close=97.00),
            _bar("2026-10-16T10:00:00-04:00", open_=96.80, high=97.20, low=96.20, close=96.90),
            # Rally clears the limit, but the bar opens below it, so it is not the fill.
            _bar("2026-10-16T10:35:00-04:00", open_=97.10, high=100.90, low=96.90, close=100.70),
            _bar("2026-10-16T11:20:00-04:00", open_=100.70, high=100.85, low=99.60, close=99.80),
            _bar("2026-10-16T11:25:00-04:00", open_=99.80, high=101.70, low=99.75, close=101.55),
        ]
        for mode in (FILL_MODE_TOUCH, FILL_MODE_TRADE_THROUGH):
            with self.subTest(mode=mode):
                sim = self._sim(bars, mode=mode)
                self.assertTrue(sim["filled"])
                self.assertIn("11:20:00", sim["fill_ts"])
                self.assertNotIn("10:00:00", sim["fill_ts"])
                self.assertNotIn("10:35:00", sim["fill_ts"])
                self.assertEqual(sim["exit_reason"], "target")
                self.assertGreater(sim["net_pnl"], 0)

    def test_pullback_after_the_deadline_does_not_fill(self) -> None:
        bars = [
            _bar("2026-10-16T10:00:00-04:00", open_=96.50, high=97.00, low=96.00, close=96.40),
            _bar("2026-10-16T12:35:00-04:00", open_=100.50, high=100.60, low=99.60, close=99.80),
            _bar("2026-10-16T12:40:00-04:00", open_=99.80, high=101.80, low=99.70, close=101.60),
        ]
        sim = self._sim(bars)
        self.assertFalse(sim["filled"])
        self.assertEqual(sim["scenario"], "no_fill_by_1130")
        self.assertEqual(sim["net_pnl"], 0.0)

    def test_pullback_on_the_1230_bar_still_fills(self) -> None:
        bars = [
            _bar("2026-10-16T10:00:00-04:00", open_=96.50, high=97.00, low=96.00, close=96.40),
            _bar("2026-10-16T12:30:00-04:00", open_=100.50, high=100.60, low=99.60, close=99.80),
            _bar("2026-10-16T12:35:00-04:00", open_=99.80, high=101.80, low=99.70, close=101.60),
        ]
        sim = self._sim(bars)
        self.assertTrue(sim["filled"])
        self.assertIn("12:30:00", sim["fill_ts"])
        self.assertEqual(sim["exit_reason"], "target")

    def test_fast_pullback_through_the_stop_still_exits_at_the_stop(self) -> None:
        """A bar that opens above the limit and then knifes through the stop still fills.

        The guard rejects an open that is already through the limit. It does
        not cancel a pullback that starts above the buy and trades down
        through the stop on that same bar. That exit is the planned stop,
        not the bar's low.
        """
        buy, _, stop, shares = self._levels()
        crashed_low = 96.00
        bars = [
            _bar(
                "2026-10-16T10:00:00-04:00",
                open_=100.40,
                high=100.50,
                low=crashed_low,
                close=96.40,
            ),
        ]
        sim = self._sim(bars, slippage_bps=0)
        self.assertTrue(sim["filled"])
        self.assertEqual(sim["exit_reason"], "stop")
        self.assertFalse(sim["gap_stop"])
        self.assertEqual(sim["exit_price_raw"], stop)
        self.assertLessEqual(shares * (buy - stop), MAX_STOP_RISK_DOLLARS)
        self.assertGreater(shares * (buy - crashed_low), MAX_STOP_RISK_DOLLARS)
        self.assertGreater(sim["net_pnl"], -(MAX_STOP_RISK_DOLLARS + 1))

    def test_opening_drive_skips_a_gap_then_fills_a_later_pullback(self) -> None:
        bars = [
            _bar("2026-10-16T09:35:00-04:00", open_=97.00, high=97.40, low=96.40, close=96.90),
            _bar("2026-10-16T09:40:00-04:00", open_=100.45, high=100.55, low=99.60, close=99.85),
            _bar("2026-10-16T09:45:00-04:00", open_=99.85, high=101.70, low=99.75, close=101.50),
        ]
        drive = self._sim(bars, entry_type=ENTRY_TYPE_OPENING_DRIVE)
        standard = self._sim(bars, entry_type=ENTRY_TYPE_STANDARD)
        self.assertTrue(drive["filled"])
        self.assertIn("09:40:00", drive["fill_ts"])
        self.assertEqual(drive["exit_reason"], "target")
        self.assertEqual(drive["entry_type"], ENTRY_TYPE_OPENING_DRIVE)
        self.assertIn("Opening Drive", drive["detail"])
        self.assertFalse(standard["filled"])
        self.assertEqual(standard["scenario"], "no_fill_by_1130")

    def test_opening_drive_does_not_borrow_a_later_standard_pullback(self) -> None:
        bars = [
            _bar("2026-10-16T09:40:00-04:00", open_=97.00, high=97.50, low=96.20, close=96.80),
            _bar("2026-10-16T10:05:00-04:00", open_=100.45, high=100.55, low=99.60, close=99.85),
            _bar("2026-10-16T10:10:00-04:00", open_=99.85, high=101.70, low=99.75, close=101.50),
        ]
        drive = self._sim(bars, entry_type=ENTRY_TYPE_OPENING_DRIVE)
        standard = self._sim(bars, entry_type=ENTRY_TYPE_STANDARD)
        self.assertFalse(drive["filled"])
        self.assertEqual(drive["scenario"], "no_fill_opening_drive")
        self.assertIn("opened at or below the limit", drive["detail"])
        self.assertTrue(standard["filled"])
        self.assertIn("10:05:00", standard["fill_ts"])
        self.assertEqual(standard["exit_reason"], "target")

    def test_intraday_as_of_waits_through_the_knife_then_fills(self) -> None:
        knife = _bar(
            "2026-10-16T10:00:00-04:00",
            open_=96.40,
            high=96.90,
            low=95.80,
            close=96.20,
        )
        pullback = _bar(
            "2026-10-16T11:15:00-04:00",
            open_=100.50,
            high=100.60,
            low=99.60,
            close=99.85,
        )
        target = _bar(
            "2026-10-16T11:20:00-04:00",
            open_=99.85,
            high=101.70,
            low=99.75,
            close=101.50,
        )
        early = self._sim(
            [knife],
            as_of=datetime(2026, 10, 16, 10, 5, tzinfo=ET),
        )
        self.assertFalse(early["filled"])
        self.assertFalse(early["complete"])
        self.assertEqual(early["scenario"], "waiting_for_fill")
        self.assertIn("opened at or below the limit", early["detail"])
        later = self._sim(
            [knife, pullback, target],
            as_of=datetime(2026, 10, 16, 11, 25, tzinfo=ET),
        )
        self.assertTrue(later["filled"])
        self.assertIn("11:15:00", later["fill_ts"])
        self.assertEqual(later["exit_reason"], "target")

    def test_minute_bars_cannot_fill_a_five_minute_bar_that_opens_below_buy(self) -> None:
        five = [
            _bar("2026-10-16T10:00:00-04:00", open_=96.40, high=96.80, low=95.50, close=96.00),
        ]
        minutes = [
            _bar("2026-10-16T10:00:00-04:00", open_=96.40, high=96.50, low=96.10, close=96.20),
            _bar("2026-10-16T10:01:00-04:00", open_=96.20, high=96.80, low=95.50, close=96.00),
        ]
        sim = self._sim(five, minutes=minutes)
        self.assertFalse(sim["filled"])
        self.assertEqual(sim["scenario"], "no_fill_by_1130")

    def test_minute_gap_after_an_open_above_exits_at_the_stop(self) -> None:
        """1-minute bars that gap through the limit do not book the crashed open.

        The 5-minute bar itself opened above the buy, so the pullback fill
        stands. The stop prints at the planned stop, not at the minute that
        opened already below the buy and the stop.
        """
        buy, _, stop, shares = self._levels()
        minute_open = 96.40
        five = [
            _bar("2026-10-16T10:00:00-04:00", open_=100.80, high=100.90, low=96.00, close=96.40),
        ]
        minutes = [
            _bar("2026-10-16T10:00:00-04:00", open_=100.80, high=100.90, low=100.40, close=100.50),
            _bar(
                "2026-10-16T10:02:00-04:00",
                open_=minute_open,
                high=96.60,
                low=96.00,
                close=96.20,
            ),
        ]
        sim = self._sim(five, minutes=minutes, slippage_bps=0)
        self.assertTrue(sim["filled"])
        self.assertEqual(sim["exit_reason"], "stop")
        self.assertFalse(sim["gap_stop"])
        self.assertEqual(sim["exit_price_raw"], stop)
        self.assertNotEqual(sim["exit_price_raw"], minute_open)
        self.assertGreater(shares * (buy - minute_open), MAX_STOP_RISK_DOLLARS * 4)
        self.assertGreater(sim["net_pnl"], -(MAX_STOP_RISK_DOLLARS + 1))

    def test_legacy_still_fills_a_bar_that_opens_through_the_limit(self) -> None:
        """Legacy resimulation keeps the old touch so stored fills stay comparable."""
        _, _, stop, _ = self._levels()
        bars = [
            _bar("2026-10-16T10:00:00-04:00", open_=96.40, high=96.90, low=95.80, close=96.20),
        ]
        legacy = self._sim(bars, rules=RULES_LEGACY)
        honest = self._sim(bars, rules=RULES_HONEST)
        self.assertTrue(legacy["filled"])
        self.assertEqual(legacy["rules"], RULES_LEGACY)
        self.assertEqual(legacy["exit_reason"], "stop")
        self.assertEqual(legacy["exit_price"], stop)
        self.assertEqual(legacy["scenario"], "exit_stop_same_bar_as_fill")
        self.assertFalse(honest["filled"])
        self.assertEqual(honest["net_pnl"], 0.0)


if __name__ == "__main__":
    unittest.main()
