"""Pull broker ledger → SQLite mirror (Robinhood is source of truth)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from investment_agent.broker.client import BrokerAccountSnapshot, BrokerClient

ET = ZoneInfo("America/New_York")
BROKER_ROBINHOOD = "robinhood"


def _now() -> str:
    return datetime.now(ET).replace(microsecond=0).isoformat()


def _today_et() -> str:
    return datetime.now(ET).strftime("%Y-%m-%d")


def _flag(value: bool | None) -> int | None:
    if value is None:
        return None
    return 1 if value else 0


def _captured_from_as_of(as_of: str) -> str:
    text = as_of.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("UTC"))
    return parsed.astimezone(ET).replace(microsecond=0).isoformat()


def upsert_broker_account(
    conn: sqlite3.Connection,
    *,
    external_account_id: str,
    is_paper: bool = True,
    label: str | None = None,
    broker: str = BROKER_ROBINHOOD,
    nickname: str | None = None,
    account_type: str | None = None,
    is_agentic: bool | None = None,
    is_default: bool | None = None,
    account_last4: str | None = None,
) -> int:
    now = _now()
    conn.execute(
        """
        INSERT INTO broker_accounts (
          broker, external_account_id, label, is_paper, created_at,
          nickname, account_type, is_agentic, is_default, account_last4
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(broker, external_account_id) DO UPDATE SET
          label = COALESCE(excluded.label, broker_accounts.label),
          is_paper = excluded.is_paper,
          nickname = COALESCE(excluded.nickname, broker_accounts.nickname),
          account_type = COALESCE(excluded.account_type, broker_accounts.account_type),
          is_agentic = COALESCE(excluded.is_agentic, broker_accounts.is_agentic),
          is_default = COALESCE(excluded.is_default, broker_accounts.is_default),
          account_last4 = COALESCE(excluded.account_last4, broker_accounts.account_last4)
        """,
        (
            broker,
            external_account_id,
            label,
            1 if is_paper else 0,
            now,
            nickname,
            account_type,
            _flag(is_agentic),
            _flag(is_default),
            account_last4,
        ),
    )
    row = conn.execute(
        """
        SELECT id FROM broker_accounts
        WHERE broker = ? AND external_account_id = ?
        """,
        (broker, external_account_id),
    ).fetchone()
    return int(row["id"])


def latest_broker_balance(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT b.*, a.external_account_id, a.is_paper, a.broker
        FROM broker_balances b
        JOIN broker_accounts a ON a.id = b.broker_account_id
        ORDER BY b.captured_at DESC, b.id DESC
        LIMIT 1
        """
    ).fetchone()
    return dict(row) if row else None


def sync_account_snapshot(
    conn: sqlite3.Connection,
    snapshot: BrokerAccountSnapshot,
    *,
    session_date_et: str | None = None,
    broker: str = BROKER_ROBINHOOD,
) -> dict[str, Any]:
    """Append a balance capture. The same snapshot_as_of is stored once.

    Fills and orders still upsert by external id. A repeated ``snapshot_as_of``
    does not insert another balance, position batch, or value-history row.
    """
    day = session_date_et or _today_et()
    captured = _captured_from_as_of(snapshot.snapshot_as_of) if snapshot.snapshot_as_of else _now()
    account_id = upsert_broker_account(
        conn,
        external_account_id=snapshot.external_account_id,
        is_paper=snapshot.is_paper,
        label=snapshot.nickname,
        broker=broker,
        nickname=snapshot.nickname,
        account_type=snapshot.account_type,
        is_agentic=snapshot.is_agentic,
        is_default=snapshot.is_default,
        account_last4=snapshot.account_last4,
    )

    if snapshot.snapshot_as_of:
        existing = conn.execute(
            """
            SELECT id, captured_at FROM broker_balances
            WHERE broker_account_id = ? AND snapshot_as_of = ?
            """,
            (account_id, snapshot.snapshot_as_of),
        ).fetchone()
        if existing:
            return {
                "ok": True,
                "idempotent": True,
                "skipped": True,
                "broker_account_id": account_id,
                "session_date_et": day,
                "captured_at": existing["captured_at"],
                "snapshot_as_of": snapshot.snapshot_as_of,
                "equity": float(snapshot.equity),
                "cash": float(snapshot.cash),
                "buying_power": snapshot.buying_power,
                "positions": 0,
                "orders_upserted": 0,
                "fills_upserted": 0,
                "is_paper": bool(snapshot.is_paper),
            }

    conn.execute(
        """
        INSERT INTO broker_balances (
          broker_account_id, captured_at, session_date_et, equity, cash, buying_power,
          portfolio_value, settled_cash, unsettled_cash, snapshot_as_of, raw_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            account_id,
            captured,
            day,
            float(snapshot.equity),
            float(snapshot.cash),
            snapshot.buying_power,
            snapshot.portfolio_value,
            snapshot.settled_cash,
            snapshot.unsettled_cash,
            snapshot.snapshot_as_of,
            json.dumps(snapshot.raw) if snapshot.raw is not None else None,
        ),
    )

    for pos in snapshot.positions:
        conn.execute(
            """
            INSERT INTO broker_positions (
              broker_account_id, captured_at, session_date_et, ticker, qty, avg_cost,
              market_value, last_price, day_return_dollars, day_return_pct,
              total_return_dollars, total_return_pct, raw_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                captured,
                day,
                str(pos.get("ticker", "")).upper(),
                float(pos.get("qty") or 0),
                pos.get("avg_cost"),
                pos.get("market_value"),
                pos.get("last_price"),
                pos.get("day_return_dollars"),
                pos.get("day_return_pct"),
                pos.get("total_return_dollars"),
                pos.get("total_return_pct"),
                json.dumps(pos),
            ),
        )

    orders_upserted = 0
    for order in snapshot.open_orders:
        ext = str(order.get("external_order_id") or order.get("id") or "")
        if not ext:
            continue
        conn.execute(
            """
            INSERT INTO broker_orders (
              broker_account_id, external_order_id, session_date_et, ticker, side,
              order_type, status, limit_price, stop_price, qty, filled_qty,
              avg_fill_price, created_at, updated_at, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(broker_account_id, external_order_id) DO UPDATE SET
              status = excluded.status,
              filled_qty = excluded.filled_qty,
              avg_fill_price = excluded.avg_fill_price,
              limit_price = excluded.limit_price,
              stop_price = excluded.stop_price,
              qty = excluded.qty,
              order_type = excluded.order_type,
              updated_at = excluded.updated_at,
              raw_json = excluded.raw_json
            """,
            (
                account_id,
                ext,
                order.get("session_date_et") or day,
                str(order.get("ticker", "")).upper(),
                str(order.get("side", "")).lower(),
                order.get("order_type"),
                str(order.get("status", "unknown")),
                order.get("limit_price"),
                order.get("stop_price"),
                order.get("qty"),
                order.get("filled_qty"),
                order.get("avg_fill_price"),
                order.get("created_at") or captured,
                order.get("updated_at") or captured,
                json.dumps(order),
            ),
        )
        orders_upserted += 1

    fills_upserted = 0
    for fill in snapshot.fills:
        ext = str(fill.get("external_fill_id") or fill.get("id") or "")
        if not ext:
            continue
        conn.execute(
            """
            INSERT INTO broker_fills (
              broker_account_id, external_fill_id, external_order_id, session_date_et,
              ticker, side, qty, price, fee, filled_at, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(broker_account_id, external_fill_id) DO UPDATE SET
              qty = excluded.qty,
              price = excluded.price,
              fee = excluded.fee,
              raw_json = excluded.raw_json
            """,
            (
                account_id,
                ext,
                fill.get("external_order_id"),
                fill.get("session_date_et") or day,
                str(fill.get("ticker", "")).upper(),
                str(fill.get("side", "")).lower(),
                float(fill.get("qty") or 0),
                float(fill.get("price") or 0),
                float(fill.get("fee") or 0),
                fill.get("filled_at") or captured,
                json.dumps(fill),
            ),
        )
        fills_upserted += 1

    for point in snapshot.value_history or []:
        ts = point.get("ts")
        if not ts:
            continue
        conn.execute(
            """
            INSERT INTO broker_value_history
              (broker_account_id, ts, portfolio_value, snapshot_as_of)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(broker_account_id, ts) DO NOTHING
            """,
            (
                account_id,
                str(ts),
                float(point.get("portfolio_value") or 0),
                snapshot.snapshot_as_of,
            ),
        )

    return {
        "ok": True,
        "idempotent": False,
        "skipped": False,
        "broker_account_id": account_id,
        "session_date_et": day,
        "captured_at": captured,
        "equity": float(snapshot.equity),
        "cash": float(snapshot.cash),
        "buying_power": snapshot.buying_power,
        "positions": len(snapshot.positions),
        "orders_upserted": orders_upserted,
        "fills_upserted": fills_upserted,
        "is_paper": bool(snapshot.is_paper),
    }


def sync_from_client(
    conn: sqlite3.Connection,
    client: BrokerClient,
    *,
    session_date_et: str | None = None,
) -> dict[str, Any]:
    snap = client.fetch_account_snapshot()
    return sync_account_snapshot(conn, snap, session_date_et=session_date_et)
