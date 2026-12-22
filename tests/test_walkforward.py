"""Walk-forward replay is measurement only and stays point-in-time."""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

ROOT_SRC = __import__("pathlib").Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(ROOT_SRC))

from investment_agent.walkforward import intraday_source, replay_names, summarize_replay


class WalkforwardTests(unittest.TestCase):
    def test_source_uses_massive_only_when_a_key_exists(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MASSIVE_API_KEY", None)
            os.environ.pop("POLYGON_API_KEY", None)
            self.assertEqual(intraday_source(), "yfinance")
        with patch.dict(os.environ, {"MASSIVE_API_KEY": "test-key"}):
            self.assertEqual(intraday_source(), "massive")

    def test_replay_uses_only_the_bars_it_is_given(self) -> None:
        seen: list[tuple[str, str]] = []

        def bars(ticker: str, day: str) -> list[dict]:
            seen.append((ticker, day))
            if ticker == "AAA":
                return [
                    {
                        "ts": f"{day}T10:00:00-04:00",
                        "open": 100,
                        "high": 100.4,
                        "low": 99.0,
                        "close": 99.8,
                    },
                    {
                        "ts": f"{day}T10:20:00-04:00",
                        "open": 99.8,
                        "high": 101.6,
                        "low": 99.7,
                        "close": 101.2,
                    },
                ]
            return [
                {
                    "ts": f"{day}T09:35:00-04:00",
                    "open": 50,
                    "high": 51,
                    "low": 49.0,
                    "close": 50.5,
                }
            ]

        rows = replay_names(
            "2026-10-21",
            [
                {
                    "rank": 1,
                    "ticker": "AAA",
                    "limit_buy": 99.5,
                    "limit_sell": 101.0,
                    "stop": 98.5,
                    "shares": 10,
                },
                {
                    "rank": 2,
                    "ticker": "BBB",
                    "limit_buy": 49.5,
                    "limit_sell": 51.0,
                    "stop": 48.5,
                    "shares": 10,
                },
            ],
            bars,
            market_activity_band="above_average",
            allow_trade=True,
        )
        self.assertEqual(seen, [("AAA", "2026-10-21"), ("BBB", "2026-10-21")])
        self.assertTrue(rows[0]["filled"])
        self.assertEqual(rows[0]["entry_hour"], 10)
        # 09:35 is outside the standard entry window, so rank #2 does not fill.
        self.assertFalse(rows[1]["filled"])
        report = summarize_replay(rows, random_nets=[-5.0])
        self.assertTrue(report["measurement_only"])
        self.assertFalse(report["thresholds_changed"])
        self.assertEqual(report["by_rank"]["1"]["fills"], 1)
        self.assertEqual(report["by_market_activity_band"]["above_average"]["fills"], 1)
        self.assertEqual(report["by_entry_hour"]["10"]["fills"], 1)
        self.assertEqual(report["no_fills"], 1)
        self.assertTrue(report["beats_random_point"])
        self.assertEqual(report["overall"]["win_rate"], 1.0)
        self.assertGreater(report["overall"]["expectancy"], 0)


if __name__ == "__main__":
    unittest.main()
