"""Zero-capital shadow ledger for prep ranks #1–#3."""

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
from investment_agent.execution.paper_shadow import record_shadow_session, shadow_rank_report
from investment_agent.execution.paper_runner import run_paper_tick


def _bar(ts: str, **ohlc: float) -> dict:
    return {"ts": ts, **ohlc}


class ShadowLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = connect(init_db(Path(self.tmp.name) / "t.db"))
        ensure_paper_accounts(self.conn, starting_cash=15_000)
        self.conn.commit()
        self.day = "2026-10-21"

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _names(self) -> list[dict]:
        return [
            {"rank": 1, "ticker": "AAA", "limit_buy": 99.5, "limit_sell": 101.0, "stop": 98.5},
            {"rank": 2, "ticker": "BBB", "limit_buy": 50.0, "limit_sell": 51.0, "stop": 49.5},
            {"rank": 3, "ticker": "CCC", "limit_buy": 20.0, "limit_sell": 20.4, "stop": 19.8},
        ]

    def test_shadow_does_not_move_cash_and_groups_by_rank(self) -> None:
        before = get_paper_balance(self.conn, ACCOUNT_GATE)
        ambiguous = [
            _bar(
                f"{self.day}T10:00:00-04:00",
                open=100,
                high=101.4,
                low=99.0,
                close=99.2,
            )
        ]
        result = record_shadow_session(
            self.conn,
            session_date_et=self.day,
            names=self._names(),
            bars_for=lambda _ticker: ambiguous,
        )
        self.conn.commit()
        after = get_paper_balance(self.conn, ACCOUNT_GATE)
        self.assertTrue(result["capital_unchanged"])
        self.assertEqual(after["settled_cash"], before["settled_cash"])
        self.assertEqual(after["equity"], before["equity"])
        self.assertEqual(result["recorded"], 3)
        report = shadow_rank_report(self.conn, since=self.day)
        self.assertEqual(report["by_rank"]["1"]["fills"], 1)
        self.assertEqual(report["by_rank"]["1"]["expectancy_per_fill"] < 0, True)
        # Same-bar target is not booked as a win under the honest rules.
        self.assertNotEqual(result["rows"][0]["scenario"], "exit_target_same_bar_as_fill")

    def test_tick_records_selection_ranks(self) -> None:
        signal = {
            "ok": True,
            "session_date_et": self.day,
            "ticker": "AAA",
            "limit_buy": 99.5,
            "limit_sell": 101.0,
            "stop": 98.5,
            "shares": 10,
            "deploy": 1000.0,
            "allow_trade": True,
            "ma_score": 70,
            "selection": {"scored": self._names()},
        }
        bars = [
            _bar(f"{self.day}T10:00:00-04:00", open=100, high=100.2, low=99.0, close=99.6),
            _bar(f"{self.day}T10:20:00-04:00", open=99.6, high=101.5, low=99.4, close=101.2),
        ]
        with (
            patch.object(paper_runner, "is_kill_switch_active", return_value=False),
            patch.object(paper_runner, "_plan_signal", return_value=signal),
            patch.object(paper_runner, "_fetch_day_bars", return_value=bars),
        ):
            out = run_paper_tick(self.conn, session_date_et=self.day, force_complete=True)
        self.assertTrue(out["ok"])
        self.assertEqual(out["shadow_ranks"]["recorded"], 3)
        self.assertTrue(out["shadow_ranks"]["capital_unchanged"])
        report = shadow_rank_report(self.conn, since=self.day)
        self.assertEqual(report["by_rank"]["1"]["fills"], 1)
        self.assertEqual(report["by_rank"]["2"]["sessions"], 1)
        self.assertGreater(report["by_rank"]["1"]["total_net_pnl"], 0)


if __name__ == "__main__":
    unittest.main()
