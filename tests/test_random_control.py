"""Bootstrap random control matches gate-book sizing and separates no-fills."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import connect, init_db
from investment_agent.execution.random_control import (
    DEFAULT_DEPLOY,
    run_random_pick_control,
    shares_for_gate_book,
)
from investment_agent.strategy import MAX_STOP_RISK_DOLLARS


def _bar(ts: str, *, low: float, high: float, open_: float = 100.0, close: float = 100.0) -> dict:
    return {"ts": ts, "open": open_, "high": high, "low": low, "close": close}


class RandomControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = connect(init_db(Path(self.tmp.name) / "t.db"))
        self.day = "2026-10-20"
        self.conn.execute(
            """
            INSERT INTO ohlcv_daily (ticker, date, open, high, low, close, volume, source)
            VALUES ('SPY', ?, 100, 101, 99, 100, 1000000, 'test')
            """,
            (self.day,),
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_share_cap_matches_gate_book(self) -> None:
        self.assertEqual(DEFAULT_DEPLOY, 15_000.0)
        shares, _deploy = shares_for_gate_book(100.0, 99.25, deploy=15_000.0)
        self.assertEqual(shares, int(MAX_STOP_RISK_DOLLARS / 0.75))
        self.assertLess(shares, int(15_000 / 100))
        self.assertLessEqual(shares * 0.75, MAX_STOP_RISK_DOLLARS + 0.01)
        self.assertIsInstance(shares, int)

    def test_bootstrap_p_value_and_no_fills_are_separate(self) -> None:
        names = [
            {"ticker": "AAA", "avg_range_pct": 2.0, "session_open": 100.0},
            {"ticker": "BBB", "avg_range_pct": 2.0, "session_open": 100.0},
            {"ticker": "CCC", "avg_range_pct": 2.0, "session_open": 100.0},
        ]

        def ranked(_day: str) -> list[dict]:
            return names

        def universe(_day: str) -> list[dict]:
            return [names[2]]

        def bars(ticker: str, _day: str) -> list[dict]:
            # BBB/CCC trade through the pullback and stop. AAA never fills.
            if ticker == "AAA":
                return [_bar(f"{self.day}T10:00:00-04:00", low=99.9, high=100.4, close=100.2)]
            return [
                _bar(f"{self.day}T10:00:00-04:00", low=98.5, high=99.6, close=99.2),
                _bar(f"{self.day}T10:10:00-04:00", low=97.5, high=99.0, close=98.0),
            ]

        summary = run_random_pick_control(
            self.conn,
            since=self.day,
            until=self.day,
            draws=30,
            persist=False,
            ranked_for_day=ranked,
            universe_for_day=universe,
            bars_provider=bars,
            gate_nets=[25.0],
        )
        self.assertEqual(summary["deploy"], 15_000.0)
        self.assertEqual(summary["max_stop_risk_dollars"], 50.0)
        self.assertTrue(summary["whole_shares"])
        self.assertEqual(summary["gate_book"]["fills"], 1)
        self.assertEqual(summary["gate_book"]["expectancy"], 25.0)
        ranks = summary["ranks_2_20"]
        self.assertGreater(ranks["fills"], 0)
        self.assertLess(ranks["expectancy"], 0)
        self.assertTrue(summary["beats_random"])
        self.assertIsNotNone(summary["p_value"])
        self.assertLess(summary["p_value"], 0.10)
        self.assertEqual(summary["p_value_liquid_universe"], summary["liquid_universe"]["p_value"])
        # AAA is rank #1 and is not in the #2–#20 pool, so that pool has no no-fills.
        self.assertEqual(ranks["no_fills"], 0)
        sample = summary["days"][0]["pick"]
        self.assertLessEqual(
            sample["shares"] * (sample["entry_price"] - sample["stop_price"]),
            MAX_STOP_RISK_DOLLARS + 0.01,
        )

    def test_no_fill_is_not_a_zero_expectancy(self) -> None:
        idle = [{"ticker": "ZZZ", "avg_range_pct": 2.0, "session_open": 100.0}]

        summary = run_random_pick_control(
            self.conn,
            since=self.day,
            until=self.day,
            top_n=5,
            draws=5,
            persist=False,
            ranked_for_day=lambda _day: [{"ticker": "AAA", "avg_range_pct": 2.0, "session_open": 100.0}, *idle],
            universe_for_day=lambda _day: idle,
            bars_provider=lambda _ticker, _day: [
                _bar(f"{self.day}T10:00:00-04:00", low=99.9, high=100.3, close=100.1)
            ],
            gate_nets=[10.0],
        )
        self.assertGreater(summary["ranks_2_20"]["no_fills"], 0)
        self.assertEqual(summary["ranks_2_20"]["fills"], 0)
        self.assertIsNone(summary["ranks_2_20"]["expectancy"])
        self.assertIsNone(summary["p_value"])
        self.assertIsNone(summary["beats_random"])


if __name__ == "__main__":
    unittest.main()
