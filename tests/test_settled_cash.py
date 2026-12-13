"""Cash-account settlement: holidays, deployable cash, flatten, loss halts."""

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
    next_trading_day_et,
    upsert_session_log,
)
from investment_agent.execution.paper_runner import run_paper_tick
from investment_agent.execution.paper_sim import simulate_round_trip_5m
from investment_agent.execution.settled_cash import (
    deployable_cash,
    require_whole_shares,
    reserve_pending_buy,
    settled_buy_allowed,
)

class SettledCashTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = connect(init_db(Path(self.tmp.name) / "t.db"))
        ensure_paper_accounts(self.conn, starting_cash=15_000)
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_settlement_skips_the_observed_july_fourth_holiday(self) -> None:
        self.assertEqual(next_trading_day_et("2026-10-16"), "2026-10-19")
        self.assertEqual(next_trading_day_et("2026-07-02"), "2026-07-06")
        self.assertEqual(next_trading_day_et("2026-12-24"), "2026-12-28")

    def test_buying_power_is_not_deployable(self) -> None:
        reserve_pending_buy(
            self.conn,
            account_name=ACCOUNT_GATE,
            session_date_et="2026-10-20",
            amount=1_000,
        )
        self.conn.commit()
        allowed = settled_buy_allowed(
            settled=15_000,
            reserved=1_000,
            order_cost=14_500,
            buying_power=100_000,
        )
        self.assertFalse(allowed["allowed"])
        self.assertEqual(allowed["deployable"], 14_000)
        self.assertEqual(
            deployable_cash(self.conn, ACCOUNT_GATE, buying_power=100_000),
            14_000,
        )
        self.assertEqual(require_whole_shares(10), 10)
        with self.assertRaises(ValueError):
            require_whole_shares(10.5)

    def test_flatten_before_1555_beats_a_later_target(self) -> None:
        bars = [
            {
                "ts": "2026-10-16T10:00:00-04:00",
                "open": 100,
                "high": 100.4,
                "low": 99.0,
                "close": 99.8,
            },
            {
                "ts": "2026-10-16T15:55:00-04:00",
                "open": 100.1,
                "high": 100.2,
                "low": 99.9,
                "close": 100.0,
            },
            {
                "ts": "2026-10-16T15:59:00-04:00",
                "open": 100.0,
                "high": 105.0,
                "low": 99.9,
                "close": 104.0,
            },
        ]
        sim = simulate_round_trip_5m(
            bars,
            buy=99.5,
            sell=101.0,
            stop=98.0,
            shares=10,
            buy_fee=0,
            sell_fee=0,
            session_date="2026-10-16",
            slippage_bps=0,
        )
        self.assertEqual(sim["exit_reason"], "eod_flatten")
        self.assertTrue(sim["flatten_alert"])
        self.assertEqual(sim["exit_price_raw"], 100.1)
        self.assertIn("15:55", sim["detail"])

    def test_loss_halt_uses_the_risk_engine_percents(self) -> None:
        from investment_agent.execution.paper_runner import _loss_halt

        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-10-20",
                "account_name": ACCOUNT_GATE,
                "ticker": "OLD",
                "status": "complete",
                "filled": True,
                "net_pnl": -300.0,
            },
        )
        self.conn.commit()
        halt = _loss_halt(self.conn, ACCOUNT_GATE, "2026-10-20", 15_000.0)
        assert halt is not None
        self.assertEqual(halt["scenario"], "daily_loss_halt")

    def test_weekly_loss_halt_blocks_a_new_entry(self) -> None:
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-10-19",
                "account_name": ACCOUNT_GATE,
                "ticker": "OLD",
                "status": "complete",
                "scenario": "exit_stop",
                "filled": True,
                "net_pnl": -800.0,
            },
        )
        self.conn.commit()
        signal = {
            "ok": True,
            "session_date_et": "2026-10-20",
            "ticker": "AAA",
            "limit_buy": 99.5,
            "limit_sell": 101.0,
            "stop": 98.5,
            "shares": 10,
            "deploy": 1000.0,
            "allow_trade": True,
            "ma_score": 70,
        }
        with (
            patch.object(paper_runner, "is_kill_switch_active", return_value=False),
            patch.object(paper_runner, "_plan_signal", return_value=signal),
            patch.object(paper_runner, "_fetch_day_bars", return_value=[]),
        ):
            out = run_paper_tick(self.conn, session_date_et="2026-10-20")
        self.assertTrue(out["ok"])
        gate = out["arms"][0]["log"]
        self.assertEqual(gate["scenario"], "weekly_loss_halt")
        self.assertFalse(bool(gate["filled"]))


if __name__ == "__main__":
    unittest.main()
