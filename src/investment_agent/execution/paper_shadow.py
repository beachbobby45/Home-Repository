"""Zero-capital shadow ledger for prep ranks #1, #2, and #3.

``paper_session_logs`` keeps one name per book per day. This table records a
simulated round-trip for each of the top three ranks without moving settled
cash. Fills use the honest paper rules and the gate book's share cap.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from investment_agent.execution.paper_ledger import (
    PAPER_ACCOUNTS,
    PAPER_STARTING_CASH,
    get_paper_balance,
)
from investment_agent.execution.paper_sim import (
    ENTRY_TYPE_STANDARD,
    simulate_round_trip_5m,
)
from investment_agent.pullback_entry import LIMIT_FILL_DEADLINE

ET = ZoneInfo("America/New_York")
SHADOW_RANKS = (1, 2, 3)
# Open rows the close-out may finish. A fill (filled != 0) is never in this set.
OPEN_UNFILLED_STATUSES = ("in_progress", "waiting_signal")

SHADOW_SQL = """
CREATE TABLE IF NOT EXISTS paper_shadow_ranks (
  id INTEGER PRIMARY KEY,
  session_date_et TEXT NOT NULL,
  rank INTEGER NOT NULL,
  ticker TEXT,
  status TEXT NOT NULL,
  scenario TEXT,
  filled INTEGER NOT NULL DEFAULT 0,
  fill_ts TEXT,
  exit_ts TEXT,
  exit_reason TEXT,
  entry_price REAL,
  exit_price REAL,
  shares INTEGER,
  deploy REAL,
  net_pnl REAL,
  detail TEXT,
  payload_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(session_date_et, rank)
);
"""


def _now() -> str:
    return datetime.now(ET).replace(microsecond=0).isoformat()


def ensure_shadow_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SHADOW_SQL)


def _norm_ticker(value: object) -> str:
    return str(value or "").strip().upper()


def candidates_from_selection(selection: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Prep ranks #1–#3 from a propose selection audit.

    Missing levels are skipped. The same ticker keeps its best rank. When a
    duplicate ticker is dropped, the remaining names are rewritten to ranks
    1..N so the shadow slots stay contiguous.
    """
    if not isinstance(selection, dict):
        return []
    rows = selection.get("scored") or []
    pending: list[tuple[int, int, dict[str, Any]]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        try:
            rank = int(row.get("rank") or 0)
        except (TypeError, ValueError):
            continue
        if rank not in SHADOW_RANKS:
            continue
        ticker = _norm_ticker(row.get("ticker"))
        if not ticker or row.get("limit_buy") is None:
            continue
        if row.get("limit_sell") is None or row.get("stop") is None:
            continue
        pending.append((rank, index, {**row, "ticker": ticker, "rank": rank}))

    pending.sort(key=lambda item: (item[0], item[1]))
    chosen: list[dict[str, Any]] = []
    seen_ranks: set[int] = set()
    seen_tickers: set[str] = set()
    dropped_ticker = False
    for rank, _index, row in pending:
        ticker = str(row["ticker"])
        if ticker in seen_tickers:
            dropped_ticker = True
            continue
        if rank in seen_ranks:
            continue
        seen_ranks.add(rank)
        seen_tickers.add(ticker)
        chosen.append(row)
    if dropped_ticker:
        chosen = [{**row, "rank": index} for index, row in enumerate(chosen, start=1)]
    return chosen


def _shares(entry: float, stop: float) -> tuple[int, float]:
    from investment_agent.execution.random_control import shares_for_gate_book

    return shares_for_gate_book(entry, stop, deploy=PAPER_STARTING_CASH)


def record_shadow_session(
    conn: sqlite3.Connection,
    *,
    session_date_et: str,
    names: list[dict[str, Any]],
    bars_for: Callable[[str], list[dict]],
    minute_bars_for: Callable[[str], list[dict] | None] | None = None,
    as_of_et: datetime | None = None,
    entry_type: str = ENTRY_TYPE_STANDARD,
) -> dict[str, Any]:
    """Simulate ranks #1–#3 and store the outcome. Does not touch cash balances."""
    ensure_shadow_schema(conn)
    day = session_date_et[:10]
    before = {
        name: (
            float(get_paper_balance(conn, name)["equity"]),
            float(get_paper_balance(conn, name)["settled_cash"]),
        )
        for name in ("gate_approved", "all_signals")
    }
    written: list[dict[str, Any]] = []
    now = _now()
    for name in candidates_from_selection({"scored": names}):
        rank = int(name["rank"])
        ticker = str(name["ticker"]).upper()
        buy = float(name["limit_buy"])
        sell = float(name["limit_sell"])
        stop = float(name["stop"])
        shares, deploy = _shares(buy, stop)
        if shares < 1:
            row = {
                "status": "skipped_size",
                "scenario": "zero_shares",
                "filled": 0,
                "net_pnl": None,
                "detail": "Stop-risk cap left zero shares",
            }
            sim: dict[str, Any] = {}
        else:
            minutes = minute_bars_for(ticker) if minute_bars_for else None
            sim = simulate_round_trip_5m(
                bars_for(ticker),
                buy=buy,
                sell=sell,
                stop=stop,
                shares=shares,
                buy_fee=0.0,
                sell_fee=0.0,
                as_of_et=as_of_et,
                entry_type=str(name.get("entry_type") or entry_type),
                minute_bars=minutes,
                session_date=day,
            )
            row = {
                "status": "complete" if sim.get("complete") else "in_progress",
                "scenario": sim.get("scenario"),
                "filled": 1 if sim.get("filled") else 0,
                "net_pnl": sim.get("net_pnl"),
                "detail": sim.get("detail"),
            }
        payload = {"sim": sim, "name": {k: name.get(k) for k in ("rank", "ticker", "limit_buy", "limit_sell", "stop")}}
        conn.execute(
            """
            INSERT INTO paper_shadow_ranks (
              session_date_et, rank, ticker, status, scenario, filled, fill_ts, exit_ts,
              exit_reason, entry_price, exit_price, shares, deploy, net_pnl, detail,
              payload_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_date_et, rank) DO UPDATE SET
              ticker = excluded.ticker,
              status = excluded.status,
              scenario = excluded.scenario,
              filled = excluded.filled,
              fill_ts = excluded.fill_ts,
              exit_ts = excluded.exit_ts,
              exit_reason = excluded.exit_reason,
              entry_price = excluded.entry_price,
              exit_price = excluded.exit_price,
              shares = excluded.shares,
              deploy = excluded.deploy,
              net_pnl = excluded.net_pnl,
              detail = excluded.detail,
              payload_json = excluded.payload_json,
              updated_at = excluded.updated_at
            """,
            (
                day,
                rank,
                ticker,
                row["status"],
                row.get("scenario"),
                row["filled"],
                sim.get("fill_ts"),
                sim.get("exit_ts"),
                sim.get("exit_reason"),
                sim.get("entry_price"),
                sim.get("exit_price"),
                shares,
                deploy,
                row.get("net_pnl"),
                row.get("detail"),
                json.dumps(payload),
                now,
                now,
            ),
        )
        written.append({"rank": rank, "ticker": ticker, **row})
    after = {
        name: (
            float(get_paper_balance(conn, name)["equity"]),
            float(get_paper_balance(conn, name)["settled_cash"]),
        )
        for name in before
    }
    return {
        "ok": True,
        "session_date_et": day,
        "recorded": len(written),
        "rows": written,
        "capital_unchanged": before == after,
    }


def session_entry_window_closed(
    session_date_et: str,
    *,
    today: str,
    as_of_et: datetime | None,
    force_complete: bool = False,
) -> bool:
    """True once a session can no longer take a new limit entry.

    Earlier dates are closed. The tick's own date closes after 12:30 ET,
    or immediately when the caller is forcing the session complete.
    """
    day = (session_date_et or "")[:10]
    current = (today or "")[:10]
    if not day or not current or day > current:
        return False
    if day < current or force_complete:
        return True
    when = as_of_et or datetime.now(ET)
    if when.tzinfo is None:
        when = when.replace(tzinfo=ET)
    else:
        when = when.astimezone(ET)
    return when.timetz().replace(tzinfo=None) > LIMIT_FILL_DEADLINE


def _payload_dict(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("payload_json")
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _positive(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number


def stored_trade_levels(
    row: dict[str, Any],
) -> tuple[float, float, float, str, int | None] | None:
    """Entry, target, and stop saved on a shadow row or session log.

    Returns None when any price is missing. The close-out does not invent
    a target or stop from the strategy percents.
    """
    payload = _payload_dict(row)
    name = payload.get("name") if isinstance(payload.get("name"), dict) else {}
    sim = payload.get("sim") if isinstance(payload.get("sim"), dict) else {}
    plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else {}
    legs = plan.get("legs") if isinstance(plan, dict) else None
    leg = legs[0] if isinstance(legs, list) and legs and isinstance(legs[0], dict) else {}
    buy = next(
        (
            price
            for price in (
                _positive(payload.get("limit_buy")),
                _positive(name.get("limit_buy")),
                _positive(sim.get("limit_buy")),
                _positive(leg.get("limit_buy")),
                _positive(payload.get("entry_price_raw")),
                _positive(sim.get("entry_price_raw")),
                _positive(row.get("entry_price")),
            )
            if price is not None
        ),
        None,
    )
    sell = next(
        (
            price
            for price in (
                _positive(payload.get("limit_sell")),
                _positive(name.get("limit_sell")),
                _positive(sim.get("limit_sell")),
                _positive(leg.get("limit_sell")),
            )
            if price is not None
        ),
        None,
    )
    stop = next(
        (
            price
            for price in (
                _positive(payload.get("stop")),
                _positive(name.get("stop")),
                _positive(sim.get("stop")),
                _positive(leg.get("stop")),
            )
            if price is not None
        ),
        None,
    )
    if buy is None or sell is None or stop is None:
        return None
    entry_type = str(
        payload.get("entry_type")
        or sim.get("entry_type")
        or name.get("entry_type")
        or ENTRY_TYPE_STANDARD
    )
    shares_raw = row.get("shares")
    if shares_raw is None:
        shares_raw = payload.get("shares") if payload.get("shares") is not None else leg.get("shares")
    try:
        shares = int(shares_raw) if shares_raw is not None else None
    except (TypeError, ValueError):
        shares = None
    return buy, sell, stop, entry_type, shares


def _no_fill_closeout(
    detail: str,
    *,
    resimulated: bool,
    scenario: str = "no_fill_by_1130",
    net_pnl: float = 0.0,
    sim: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "status": "complete",
        "scenario": scenario,
        "filled": 0,
        "net_pnl": float(net_pnl or 0.0),
        "detail": detail,
        "resimulated": resimulated,
        "sim": sim,
    }


def closeout_unfilled(
    *,
    bars: list[dict] | None,
    buy: float | None,
    sell: float | None,
    stop: float | None,
    shares: int | None,
    entry_type: str | None,
    session_date: str,
    buy_fee: float = 0.0,
    sell_fee: float = 0.0,
) -> dict[str, Any]:
    """Finish one unfilled open row. Never returns filled=1.

    A re-sim that already says no-fill is kept (``no_fill_by_1130`` or
    ``no_fill_opening_drive``). A re-sim that would book a new fill is not
    booked. Missing bars or missing stored levels are marked no-fill.
    """
    if buy is None or sell is None or stop is None:
        return _no_fill_closeout(
            "Stored entry, target, or stop missing; marked no-fill after the 12:30 ET entry window",
            resimulated=False,
        )
    if not bars:
        return _no_fill_closeout(
            "No 5m bars available; marked no-fill after the 12:30 ET entry window",
            resimulated=False,
        )
    probe_shares = shares if shares is not None and shares >= 1 else 1
    sim = simulate_round_trip_5m(
        bars,
        buy=float(buy),
        sell=float(sell),
        stop=float(stop),
        shares=int(probe_shares),
        buy_fee=buy_fee,
        sell_fee=sell_fee,
        as_of_et=None,
        entry_type=str(entry_type or ENTRY_TYPE_STANDARD),
        session_date=session_date[:10],
    )
    scenario = str(sim.get("scenario") or "")
    if sim.get("complete") and not sim.get("filled") and scenario.startswith("no_fill"):
        return _no_fill_closeout(
            str(sim.get("detail") or "No fill by the 12:30 ET entry window"),
            resimulated=True,
            scenario=scenario,
            net_pnl=float(sim.get("net_pnl") or 0.0),
            sim=sim,
        )
    if sim.get("filled"):
        detail = (
            "Re-sim would have filled; closed as no-fill without booking a trade or moving cash"
        )
    else:
        detail = "No 5m bars available; marked no-fill after the 12:30 ET entry window"
    return _no_fill_closeout(detail, resimulated=bool(sim.get("filled")), sim=sim)


def merge_closeout_payload(row: dict[str, Any], closeout: dict[str, Any]) -> str:
    data = dict(_payload_dict(row))
    data["stuck_close"] = {
        "scenario": closeout["scenario"],
        "detail": closeout["detail"],
        "resimulated": bool(closeout.get("resimulated")),
    }
    if closeout.get("sim") is not None:
        data["closeout_sim"] = closeout["sim"]
    return json.dumps(data)


def ledger_fingerprint(conn: sqlite3.Connection) -> tuple[Any, ...]:
    """Settled cash, equity, fill count, and unsettled lots. Close-out must not change these."""
    balances = tuple(
        (
            name,
            round(float(get_paper_balance(conn, name)["settled_cash"]), 4),
            round(float(get_paper_balance(conn, name)["unsettled_cash"]), 4),
            round(float(get_paper_balance(conn, name)["equity"]), 4),
        )
        for name in PAPER_ACCOUNTS
    )
    fills = int(conn.execute("SELECT COUNT(*) AS n FROM paper_fills").fetchone()["n"])
    lots = int(
        conn.execute("SELECT COUNT(*) AS n FROM paper_unsettled").fetchone()["n"]
    )
    return balances, fills, lots


def _open_unfilled(row: dict[str, Any]) -> bool:
    status = str(row.get("status") or "").strip()
    return status in OPEN_UNFILLED_STATUSES and not row.get("filled")


def finalize_stuck_shadow_ranks(
    conn: sqlite3.Connection,
    *,
    today: str,
    as_of_et: datetime | None,
    force_complete: bool = False,
    bars_for: Callable[[str, str], list[dict]] | None = None,
) -> dict[str, Any]:
    """Close dropped unfilled shadow ranks once their entry window is over.

    Ranks still in today's selection are updated by ``record_shadow_session``.
    This pass finishes rows that a later selection no longer upserts, and rows
    from earlier sessions the worker does not reopen. Filled rows are skipped.
    """
    ensure_shadow_schema(conn)
    before = ledger_fingerprint(conn)
    now = _now()
    finalized: list[dict[str, Any]] = []
    rows = [
        dict(row)
        for row in conn.execute(
            """
            SELECT * FROM paper_shadow_ranks
            WHERE COALESCE(filled, 0) = 0
              AND status IN ('in_progress', 'waiting_signal')
            ORDER BY session_date_et, rank
            """
        )
    ]
    for row in rows:
        if not _open_unfilled(row):
            continue
        day = str(row.get("session_date_et") or "")[:10]
        if not session_entry_window_closed(
            day,
            today=today,
            as_of_et=as_of_et,
            force_complete=force_complete,
        ):
            continue
        levels = stored_trade_levels(row)
        ticker = str(row.get("ticker") or "").upper()
        bars: list[dict] = []
        if levels is not None and ticker and bars_for is not None:
            bars = list(bars_for(ticker, day) or [])
        if levels is None:
            closeout = closeout_unfilled(
                bars=bars,
                buy=None,
                sell=None,
                stop=None,
                shares=None,
                entry_type=None,
                session_date=day,
            )
        else:
            buy, sell, stop, entry_type, shares = levels
            closeout = closeout_unfilled(
                bars=bars,
                buy=buy,
                sell=sell,
                stop=stop,
                shares=shares,
                entry_type=entry_type,
                session_date=day,
            )
        payload = merge_closeout_payload(row, closeout)
        cur = conn.execute(
            """
            UPDATE paper_shadow_ranks
            SET status = ?,
                scenario = ?,
                filled = 0,
                net_pnl = ?,
                detail = ?,
                payload_json = ?,
                updated_at = ?
            WHERE id = ?
              AND COALESCE(filled, 0) = 0
              AND status IN ('in_progress', 'waiting_signal')
            """,
            (
                closeout["status"],
                closeout["scenario"],
                closeout["net_pnl"],
                closeout["detail"],
                payload,
                now,
                int(row["id"]),
            ),
        )
        if cur.rowcount != 1:
            continue
        finalized.append(
            {
                "id": int(row["id"]),
                "session_date_et": day,
                "rank": row.get("rank"),
                "ticker": ticker or None,
                "scenario": closeout["scenario"],
                "resimulated": bool(closeout.get("resimulated")),
            }
        )
    after = ledger_fingerprint(conn)
    return {
        "ok": True,
        "finalized": finalized,
        "capital_unchanged": before == after,
    }


def list_shadow_rows(
    conn: sqlite3.Connection,
    *,
    since: str | None = None,
    limit: int = 300,
) -> list[dict[str, Any]]:
    ensure_shadow_schema(conn)
    sql = "SELECT * FROM paper_shadow_ranks WHERE 1=1"
    params: list[Any] = []
    if since:
        sql += " AND session_date_et >= ?"
        params.append(since[:10])
    sql += " ORDER BY session_date_et DESC, rank LIMIT ?"
    params.append(int(limit))
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def shadow_rank_report(
    conn: sqlite3.Connection,
    *,
    since: str = "2026-10-20",
) -> dict[str, Any]:
    """Performance by prep rank. No-fills are not treated as $0 expectancy."""
    rows = list_shadow_rows(conn, since=since, limit=500)
    by_rank: dict[str, Any] = {}
    for rank in SHADOW_RANKS:
        group = [row for row in rows if int(row["rank"]) == rank]
        fills = [row for row in group if row.get("filled") and row.get("net_pnl") is not None]
        nets = [float(row["net_pnl"]) for row in fills]
        no_fills = [
            row
            for row in group
            if not row.get("filled") and str(row.get("scenario") or "").startswith("no_fill")
        ]
        wins = sum(1 for net in nets if net > 0)
        by_rank[str(rank)] = {
            "rank": rank,
            "sessions": len(group),
            "fills": len(fills),
            "no_fills": len(no_fills),
            "wins": wins,
            "win_rate": round(wins / len(fills), 4) if fills else None,
            "expectancy_per_fill": round(sum(nets) / len(nets), 4) if nets else None,
            "total_net_pnl": round(sum(nets), 2) if nets else 0.0,
            "latest_ticker": group[0]["ticker"] if group else None,
        }
    return {
        "ok": True,
        "since": since,
        "capital": "zero — shadow rows do not change settled cash",
        "by_rank": by_rank,
        "rows": rows[:30],
    }
