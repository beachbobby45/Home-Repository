"""Robinhood MCP adapter with a fake transport. No network."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.broker.robinhood_mcp import (
    RobinhoodMcpClient,
    client_order_id,
    live_lock_status,
)


class FakeTransport:
    def __init__(self, responses: list[dict] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[tuple[str, dict]] = []

    def call(self, tool: str, arguments: dict) -> dict:
        self.calls.append((tool, arguments))
        if self.responses:
            return self.responses.pop(0)
        return {"ok": True, "approved": True, "placed": True, "filled_qty": 10}


class RobinhoodMcpTests(unittest.TestCase):
    def test_lock_refuses_before_any_broker_call(self) -> None:
        transport = FakeTransport()
        client = RobinhoodMcpClient(transport, today=date(2026, 12, 13))
        with patch.dict(os.environ, {"EXECUTION_LIVE": "0"}):
            result = client.review_and_place(
                {"logical_key": "day:AAA", "symbol": "AAA", "quantity": 10, "api_key": "sekret"}
            )
        self.assertFalse(result["placed"])
        self.assertEqual(result["reason"], "live_lock_closed")
        self.assertEqual(transport.calls, [])
        self.assertNotIn("sekret", json_dump(client.audit))

    def test_open_lock_reviews_then_places_with_a_stable_id(self) -> None:
        transport = FakeTransport(
            [
                {"ok": True, "approved": True},
                {"ok": True, "placed": True, "filled_qty": 10},
                {"ok": True, "approved": True},
                {"ok": True, "placed": True, "filled_qty": 10, "status": "already_exists"},
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            flag = Path(tmp) / "GO"
            flag.write_text("Bob 2027-01-04\n", encoding="utf-8")
            client = RobinhoodMcpClient(transport, today=date(2027, 1, 5), go_file=flag)
            with patch.dict(os.environ, {"EXECUTION_LIVE": "1"}):
                self.assertTrue(live_lock_status(today=date(2027, 1, 5), go_file=flag)["open"])
                first = client.review_and_place({"logical_key": "day:AAA:entry", "symbol": "AAA", "quantity": 10})
                second = client.review_and_place({"logical_key": "day:AAA:entry", "symbol": "AAA", "quantity": 10})
        self.assertTrue(first["placed"])
        self.assertEqual(first["client_order_id"], second["client_order_id"])
        self.assertEqual(first["client_order_id"], client_order_id("day:AAA:entry"))
        self.assertEqual([call[0] for call in transport.calls], [
            "review_equity_order",
            "place_equity_order",
            "review_equity_order",
            "place_equity_order",
        ])

    def test_rate_limit_backs_off(self) -> None:
        transport = FakeTransport(
            [
                {"status_code": 429},
                {"ok": True, "approved": True, "status_code": 200},
            ]
        )
        sleeps: list[float] = []
        client = RobinhoodMcpClient(transport, sleeper=sleeps.append, max_attempts=3)
        response = client._call("get_equity_quotes", {"symbol": "AAA"})
        self.assertEqual(response["status_code"], 200)
        self.assertEqual(sleeps, [1])

    def test_partial_fill_sizes_the_exit_and_both_legs_stops(self) -> None:
        transport = FakeTransport(
            [
                {"ok": True, "approved": True},
                {"ok": True, "placed": True, "filled_qty": 4},
                {"ok": True, "approved": True},
                {"ok": True, "placed": True, "filled_qty": 4},
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            flag = Path(tmp) / "GO"
            flag.write_text("go", encoding="utf-8")
            client = RobinhoodMcpClient(transport, today=date(2027, 1, 5), go_file=flag)
            plan = {
                "logical_key": "day:AAA",
                "symbol": "AAA",
                "quantity": 10,
                "limit_price": 100,
                "target_price": 102,
                "stop_price": 99,
                "linked_bracket_supported": False,
            }
            with patch.dict(os.environ, {"EXECUTION_LIVE": "1"}):
                result = client.place_entry_then_exits(plan)
        self.assertTrue(result["partial"])
        self.assertEqual(result["exits"][0]["client_order_id"], client_order_id("day:AAA:exit"))
        exit_call = transport.calls[3][1]
        self.assertEqual(exit_call["quantity"], 4)
        self.assertEqual(exit_call["type"], "limit")
        self.assertEqual(exit_call["software_stop"], 99)

        both = FakeTransport(
            [
                {"ok": True, "approved": True},
                {"ok": True, "placed": True, "filled_qty": 10, "both_legs_filled": True},
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            flag = Path(tmp) / "GO"
            flag.write_text("go", encoding="utf-8")
            client = RobinhoodMcpClient(both, today=date(2027, 1, 5), go_file=flag)
            with patch.dict(os.environ, {"EXECUTION_LIVE": "1"}):
                done = client.place_entry_then_exits(plan)
        self.assertTrue(done["both_legs_filled"])
        self.assertEqual(done["exits"], [])
        self.assertEqual([call[0] for call in both.calls], ["review_equity_order", "place_equity_order"])

    def test_reconcile_halts_on_mismatch_and_stop_cancels_open_orders(self) -> None:
        transport = FakeTransport(
            [
                {"account_id": "rh", "equity": 15_000, "cash": 15_000},
                {"positions": [{"ticker": "AAA", "qty": 0}]},
                {"orders": []},
                {"orders": [
                    {"id": "o1", "status": "open"},
                    {"id": "o2", "status": "filled"},
                ]},
                {"ok": True, "cancelled": True},
            ]
        )
        client = RobinhoodMcpClient(transport, today=date(2026, 12, 13))
        report = client.reconcile(internal_positions=[{"ticker": "AAA", "qty": 10}])
        self.assertTrue(report["halt"])
        self.assertIn("AAA", report["problems"][0])
        cancelled = client.cancel_all_open_orders()
        self.assertEqual(cancelled["cancelled"], 1)
        self.assertEqual(transport.calls[-1], ("cancel_equity_order", {"order_id": "o1"}))


def json_dump(value: object) -> str:
    import json

    return json.dumps(value)


if __name__ == "__main__":
    unittest.main()
