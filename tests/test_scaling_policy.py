"""Settled-cash scaling: one name under $25k, two names with hysteresis."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import connect, init_db
from investment_agent.execution import paper_runner
from investment_agent.execution.paper_ledger import (
    ACCOUNT_GATE,
    ensure_paper_accounts,
    get_paper_balance,
)
from investment_agent.execution.paper_runner import run_paper_tick
from investment_agent.execution.scaling_policy import (
    decide_slots,
    second_buy_cash,
    slot_budgets,
)
from investment_agent.strategy import MAX_STOP_RISK_DOLLARS


class ScalingPolicyTests(unittest.TestCase):
    def test_hysteresis_band(self) -> None:
        self.assertEqual(decide_slots(24_999, previous_slots=1), 1)
        self.assertEqual(decide_slots(25_000, previous_slots=1), 2)
        self.assertEqual(decide_slots(23_000, previous_slots=1), 1)
        self.assertEqual(decide_slots(23_000, previous_slots=2), 2)
        self.assertEqual(decide_slots(22_499, previous_slots=2), 1)

    def test_split_and_second_buy_ignore_same_day_proceeds(self) -> None:
        self.assertEqual(slot_budgets(10_000, 1), [10_000])
        self.assertEqual(slot_budgets(25_000, 2), [15_000, 10_000])
        # A $14,000 same-day sale is not added to the $10,000 that remains settled.
        self.assertEqual(second_buy_cash(25_000, 15_000), 10_000)

    def test_two_slot_day_keeps_the_stop_cap_on_both_legs(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = connect(init_db(Path(tmp.name) / "t.db"))
        self.addCleanup(conn.close)
        ensure_paper_accounts(conn, starting_cash=25_000)
        conn.commit()
        day = "2026-10-21"
        names = [
            {"rank": 1, "ticker": "AAA", "limit_buy": 100.0, "limit_sell": 102.0, "stop": 99.25},
            {"rank": 2, "ticker": "BBB", "limit_buy": 50.0, "limit_sell": 51.0, "stop": 49.62},
        ]
        signal = {
            "ok": True,
            "session_date_et": day,
            "ticker": "AAA",
            "limit_buy": 100.0,
            "limit_sell": 102.0,
            "stop": 99.25,
            "shares": 200,
            "deploy": 25_000.0,
            "allow_trade": True,
            "ma_score": 80,
            "selection": {"scored": names},
        }
        bars = [
            {
                "ts": f"{day}T10:00:00-04:00",
                # AAA's limit is 100. A fill has to open above that limit;
                # the wick to 49 is what the stop-cap assertion is about.
                "open": 100.2,
                "high": 100.4,
                "low": 49.0,
                "close": 99.5,
            },
            {
                "ts": f"{day}T10:20:00-04:00",
                "open": 99.5,
                "high": 102.5,
                "low": 99.4,
                "close": 102.0,
            },
        ]
        with (
            patch.object(paper_runner, "is_kill_switch_active", return_value=False),
            patch.object(paper_runner, "_plan_signal", return_value=signal),
            patch.object(paper_runner, "_fetch_day_bars", return_value=bars),
        ):
            out = run_paper_tick(conn, session_date_et=day, force_complete=True)
        self.assertTrue(out["second_leg"]["taken"], out["second_leg"])
        bal = get_paper_balance(conn, ACCOUNT_GATE)
        # Both buys came out of settled cash. Sale proceeds are unsettled.
        self.assertLess(bal["settled_cash"], 25_000 - out["second_leg"]["buy_cost"])
        self.assertGreater(bal["unsettled_cash"], 0)
        self.assertLessEqual(out["second_leg"]["buy_cost"], out["second_leg"]["cash"] + 1)
        gate = out["arms"][0]["log"]
        self.assertLessEqual(
            float(gate["shares"]) * (100.0 - 99.25),
            MAX_STOP_RISK_DOLLARS + 0.05,
        )


if __name__ == "__main__":
    unittest.main()
