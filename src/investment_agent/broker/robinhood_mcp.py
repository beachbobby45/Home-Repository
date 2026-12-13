"""Robinhood agentic MCP adapter. Orders are hard-locked.

Nothing in this module opens a network connection unless a caller passes an
HTTP transport and the live lock is open. Tests pass a fake transport. The
default process keeps using ``StubBrokerClient``.

An order is sent only when all of these are true:

- ``EXECUTION_LIVE`` is exactly ``1``
- the session date is on or after 2027-01-04
- Bob's written go file exists and is non-empty
  (``BOB_WRITTEN_GO_FILE``, default ``data/BOB_WRITTEN_GO``)
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.request import Request, urlopen

from investment_agent.broker.client import BrokerAccountSnapshot
from investment_agent.execution.go_live import EARLIEST_LIVE_DATE

MCP_URL = "https://agent.robinhood.com/mcp/trading"
MCP_TOOLS = (
    "get_portfolio",
    "get_equity_positions",
    "get_equity_orders",
    "get_equity_quotes",
    "review_equity_order",
    "place_equity_order",
    "cancel_equity_order",
    "place_advanced_order",
)
SECRET_KEYS = {"api_key", "apikey", "authorization", "token", "access_token", "secret"}


class McpTransport(Protocol):
    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


def live_lock_status(
    *,
    today: date | None = None,
    go_file: Path | None = None,
) -> dict[str, Any]:
    """Why an order is or is not allowed to leave the process."""
    day = today or date.today()
    flag = os.getenv("EXECUTION_LIVE", "").strip()
    path = go_file or Path(os.getenv("BOB_WRITTEN_GO_FILE", "data/BOB_WRITTEN_GO"))
    written = False
    try:
        written = path.is_file() and bool(path.read_text(encoding="utf-8").strip())
    except OSError:
        written = False
    checks = {
        "execution_live": flag == "1",
        "earliest_date": day >= EARLIEST_LIVE_DATE,
        "written_go_file": written,
    }
    return {
        "open": all(checks.values()),
        "checks": checks,
        "as_of": day.isoformat(),
        "go_file": str(path),
    }


def client_order_id(logical_key: str) -> str:
    """Stable id for one logical order so a retry does not double-place."""
    digest = hashlib.sha256(logical_key.encode("utf-8")).hexdigest()[:24]
    return f"ia-{digest}"


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if str(key).lower() in SECRET_KEYS:
                cleaned[key] = "[redacted]"
            else:
                cleaned[key] = redact(item)
        return cleaned
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


@dataclass
class RobinhoodMcpClient:
    """MCP trading client. ``transport`` is required so tests never hit the network."""

    transport: McpTransport
    today: date | None = None
    go_file: Path | None = None
    sleeper: Callable[[float], None] = time.sleep
    max_attempts: int = 3
    audit: list[dict[str, Any]] = field(default_factory=list)

    def fetch_account_snapshot(self) -> BrokerAccountSnapshot:
        portfolio = self._call("get_portfolio", {})
        positions = self._call("get_equity_positions", {})
        orders = self._call("get_equity_orders", {})
        return BrokerAccountSnapshot(
            external_account_id=str(portfolio.get("account_id") or "robinhood"),
            equity=float(portfolio.get("equity") or 0),
            cash=float(portfolio.get("cash") or portfolio.get("settled_cash") or 0),
            buying_power=portfolio.get("buying_power"),
            positions=list(positions.get("positions") or []),
            open_orders=list(orders.get("orders") or []),
            fills=list(portfolio.get("fills") or []),
            raw=redact({"portfolio": portfolio}),
            is_paper=False,
        )

    def review_and_place(self, order: dict[str, Any]) -> dict[str, Any]:
        """Review, then place. Refuses without calling the broker when the lock is shut."""
        lock = live_lock_status(today=self.today, go_file=self.go_file)
        logical = str(order.get("logical_key") or json.dumps(order, sort_keys=True, default=str))
        ref = client_order_id(logical)
        payload = {**order, "client_order_id": ref}
        if not lock["open"]:
            refused = {"placed": False, "reason": "live_lock_closed", "lock": lock, "client_order_id": ref}
            self.audit.append({"tool": "place_equity_order", "refused": True, "request": redact(payload), "response": refused})
            return refused
        review = self._call("review_equity_order", payload)
        if not review.get("ok", True) or review.get("approved") is False:
            return {"placed": False, "reason": "review_rejected", "review": review, "client_order_id": ref}
        tool = "place_advanced_order" if order.get("advanced") else "place_equity_order"
        placed = self._call(tool, payload)
        placed["client_order_id"] = ref
        placed["review"] = review
        return placed

    def place_entry_then_exits(self, plan: dict[str, Any]) -> dict[str, Any]:
        """Limit entry. After a fill, prefer a linked bracket, else a limit target.

        The stop is software-managed when the broker has no linked stop. A
        partial fill sizes the exit to the filled quantity. If both exit legs
        report a fill, no further order is sent.
        """
        entry = self.review_and_place(
            {
                "logical_key": plan["logical_key"] + ":entry",
                "symbol": plan["symbol"],
                "side": "buy",
                "type": "limit",
                "limit_price": plan["limit_price"],
                "quantity": plan["quantity"],
            }
        )
        if not entry.get("placed", entry.get("ok")):
            return {"entry": entry, "exits": []}
        filled = float(entry.get("filled_qty") or 0)
        if filled <= 0:
            return {"entry": entry, "exits": [], "waiting_for_fill": True}
        if entry.get("both_legs_filled"):
            return {"entry": entry, "exits": [], "both_legs_filled": True, "halt_new_orders": True}
        qty = min(filled, float(plan["quantity"]))
        advanced = bool(plan.get("linked_bracket_supported", True))
        exit_order = {
            "logical_key": plan["logical_key"] + ":exit",
            "symbol": plan["symbol"],
            "side": "sell",
            "quantity": qty,
            "advanced": advanced,
        }
        if advanced:
            exit_order.update(
                {
                    "take_profit_price": plan["target_price"],
                    "stop_price": plan["stop_price"],
                }
            )
        else:
            exit_order.update({"type": "limit", "limit_price": plan["target_price"], "software_stop": plan["stop_price"]})
        return {"entry": entry, "exits": [self.review_and_place(exit_order)], "partial": filled < float(plan["quantity"])}

    def reconcile(
        self,
        *,
        internal_positions: list[dict[str, Any]],
        internal_orders: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Compare the internal ledger with the broker. Halt when they differ."""
        snapshot = self.fetch_account_snapshot()
        problems = _position_mismatches(internal_positions, snapshot.positions)
        if internal_orders is not None:
            problems.extend(_order_mismatches(internal_orders, snapshot.open_orders))
        return {
            "ok": not problems,
            "halt": bool(problems),
            "problems": problems,
            "broker_positions": snapshot.positions,
        }

    def cancel_all_open_orders(self) -> dict[str, Any]:
        """STOP PROCESS: cancel every open order the broker still has."""
        orders = self._call("get_equity_orders", {})
        cancelled = []
        for order in orders.get("orders") or []:
            if str(order.get("status") or "").lower() not in {"open", "queued", "pending", "partially_filled"}:
                continue
            order_id = str(order.get("id") or "")
            if not order_id:
                continue
            cancelled.append(self._call("cancel_equity_order", {"order_id": order_id}))
        return {"cancelled": len(cancelled), "results": cancelled}

    def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool not in MCP_TOOLS:
            raise ValueError(f"Unknown MCP tool {tool}")
        attempt = 0
        while True:
            attempt += 1
            response = self.transport.call(tool, arguments)
            self.audit.append(
                {
                    "tool": tool,
                    "attempt": attempt,
                    "request": redact(arguments),
                    "response": redact(response),
                }
            )
            status = int(response.get("status_code") or 200)
            if status != 429 or attempt >= self.max_attempts:
                return response
            self.sleeper(min(2 ** (attempt - 1), 8))


def _qty_map(rows: list[dict[str, Any]], qty_key: str = "qty") -> dict[str, float]:
    out: dict[str, float] = {}
    for row in rows:
        ticker = str(row.get("ticker") or row.get("symbol") or "").upper()
        if not ticker:
            continue
        out[ticker] = out.get(ticker, 0.0) + float(row.get(qty_key) or row.get("quantity") or 0)
    return out


def _position_mismatches(internal: list[dict[str, Any]], broker: list[dict[str, Any]]) -> list[str]:
    left = _qty_map(internal)
    right = _qty_map(broker)
    problems = []
    for ticker in sorted(set(left) | set(right)):
        if abs(left.get(ticker, 0.0) - right.get(ticker, 0.0)) > 1e-6:
            problems.append(
                f"{ticker} internal {left.get(ticker, 0)} vs broker {right.get(ticker, 0)}"
            )
    return problems


def _order_mismatches(internal: list[dict[str, Any]], broker: list[dict[str, Any]]) -> list[str]:
    left = {str(row.get("id") or row.get("client_order_id")) for row in internal}
    right = {str(row.get("id") or row.get("client_order_id")) for row in broker}
    missing = sorted(ref for ref in left - right if ref and ref != "None")
    return [f"internal order {ref} missing at broker" for ref in missing]


class HttpMcpTransport:
    """Real HTTP transport. Not used by tests or by the default worker."""

    def __init__(self, url: str = MCP_URL) -> None:
        self.url = url

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps({"tool": tool, "arguments": redact(arguments)}).encode("utf-8")
        request = Request(self.url, data=body, headers={"Content-Type": "application/json"})  # noqa: S310
        with urlopen(request, timeout=20) as response:  # noqa: S310
            return json.loads(response.read().decode("utf-8"))
