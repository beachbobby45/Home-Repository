"""Quote-only Finnhub refresh for the 15-minute Mac LaunchAgent.

Writes ``quotes`` the same way the hourly trade refresh does
(``FinnhubClient.get_quote`` and ``insert_quote``). It does not score, gate,
record market activity, or place an order.

The ticker set is the one ``trade_refresh`` already quotes, read from stored
rows so this job stays small: SPY and the other regime indices, today's top
picks, any open paper or journal position, and names still on the queue.
Calls are capped and spaced so one run stays under Finnhub's free-tier limit
of 60 calls per minute.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# Shared connect() waits 60s. This job gives up quickly so a busy ingest
# or paper-worker write is left alone.
QUOTE_REFRESH_BUSY_TIMEOUT_SEC = 5.0
# Free tier is 60 calls/minute. The client waits 1.05s between calls
# (about 57/min). The cap is a second guard if that wait is ever removed.
FINNHUB_MIN_INTERVAL_SEC = 1.05
MAX_SYMBOLS_PER_RUN = 24

OUTSIDE_HOURS_LINE = "quote-refresh: outside regular market hours, exiting"
BUSY_LINE = "quote-refresh: DB busy, skipping this run"
NO_KEY_LINE = "quote-refresh: FINNHUB_API_KEY not set"


def db_error_is_locked(exc: BaseException) -> bool:
    """True when SQLite is busy or locked and a later run can retry."""
    message = str(exc).lower()
    return "database is locked" in message or "busy" in message


def _session_date(now: datetime) -> str:
    if now.tzinfo is None:
        local = now.replace(tzinfo=ET)
    else:
        local = now.astimezone(ET)
    return local.date().isoformat()


def _rows(
    conn: sqlite3.Connection,
    sql: str,
    params: tuple[Any, ...] = (),
) -> list[sqlite3.Row]:
    try:
        return list(conn.execute(sql, params).fetchall())
    except sqlite3.OperationalError as exc:
        if db_error_is_locked(exc):
            raise
        return []


def quote_refresh_symbols(
    conn: sqlite3.Connection,
    *,
    session_date: str,
) -> list[str]:
    """Tickers for one quote-only run, in priority order, capped.

    Priority is SPY and the other regime indices, open positions, today's
    pick, then the stored top picks and the open queue. A missing rank
    snapshot falls back to the first names on today's overnight shortlist,
    still inside the same cap the hourly scan uses.
    """
    from investment_agent.account import get_setting
    from investment_agent.close_report import get_rank_snapshot
    from investment_agent.journal import get_open_positions
    from investment_agent.regime import REGIME_SYMBOLS
    from investment_agent.trading_day import ACTIONABLE_PICK_SCAN

    ordered: list[str] = []
    seen: set[str] = set()

    def add(symbol: object) -> bool:
        if symbol is None:
            return False
        sym = str(symbol).strip().upper()
        if not sym or sym in seen or len(ordered) >= MAX_SYMBOLS_PER_RUN:
            return False
        seen.add(sym)
        ordered.append(sym)
        return True

    for symbol in REGIME_SYMBOLS:
        add(symbol)

    for row in _rows(
        conn,
        """
        SELECT DISTINCT ticker FROM paper_session_logs
        WHERE filled = 1
          AND ticker IS NOT NULL
          AND TRIM(ticker) != ''
          AND (exit_ts IS NULL OR TRIM(exit_ts) = '')
        ORDER BY ticker
        """,
    ):
        add(row["ticker"])

    for pos in get_open_positions(conn):
        add(pos.get("ticker"))

    for row in _rows(
        conn,
        """
        SELECT DISTINCT ticker FROM paper_session_logs
        WHERE session_date_et = ?
          AND ticker IS NOT NULL
          AND TRIM(ticker) != ''
        ORDER BY ticker
        """,
        (session_date,),
    ):
        add(row["ticker"])

    for row in _rows(
        conn,
        """
        SELECT DISTINCT ticker FROM trade_proposals
        WHERE session_date_et = ?
        ORDER BY ticker
        """,
        (session_date,),
    ):
        add(row["ticker"])

    add(get_setting(conn, "pinned_pick_ticker", ""))

    ranked = get_rank_snapshot(conn, session_date) or []
    rank_added = 0
    for row in ranked:
        if rank_added >= ACTIONABLE_PICK_SCAN:
            break
        ticker = row.get("ticker") if isinstance(row, dict) else None
        if add(ticker):
            rank_added += 1

    if rank_added == 0:
        _add_shortlist(conn, add, limit=ACTIONABLE_PICK_SCAN)

    for row in _rows(
        conn,
        """
        SELECT DISTINCT ticker FROM queue_items
        WHERE state NOT IN ('closed')
        ORDER BY ticker
        """,
    ):
        add(row["ticker"])

    return ordered


def _connection_db_path(conn: sqlite3.Connection) -> Path | None:
    row = conn.execute("PRAGMA database_list").fetchone()
    if row is None:
        return None
    file_name = row["file"]
    if not file_name:
        return None
    return Path(file_name)


def _add_shortlist(
    conn: sqlite3.Connection,
    add: Callable[[object], bool],
    *,
    limit: int,
) -> None:
    """First names on a fresh overnight handoff. Skips a stale file.

    The handoff file is the one next to this connection's database, not the
    process default. A test database does not pick up the repo's shortlist.
    """
    from investment_agent.overnight_funnel import load_overnight_handoff

    handoff = load_overnight_handoff(conn, db_path=_connection_db_path(conn))
    if not handoff or handoff.get("stale"):
        return
    added = 0
    for row in handoff.get("shortlist") or []:
        if added >= limit:
            return
        if not isinstance(row, dict) or row.get("regime_only"):
            continue
        if add(row.get("ticker")):
            added += 1


def store_finnhub_quotes(
    conn: sqlite3.Connection,
    symbols: list[str],
    client: Any,
) -> dict[str, Any]:
    """Fetch each symbol and insert a ``quotes`` row.

    The row matches ``refresh_live_quotes``: price, open, high, low,
    previous close, source ``finnhub``. A per-symbol failure is recorded
    and the rest continue. A database lock is raised for the caller.
    """
    from investment_agent.db import insert_quote, log_ingest
    from investment_agent.providers.finnhub import utc_now_iso as fh_now

    updated: list[str] = []
    errors: list[str] = []
    try:
        for symbol in symbols:
            try:
                quote = client.get_quote(symbol)
                row = {
                    "ticker": symbol,
                    "captured_at": fh_now(),
                    "price": float(quote["c"]),
                    "open": float(quote.get("o") or 0) or None,
                    "high": float(quote.get("h") or 0) or None,
                    "low": float(quote.get("l") or 0) or None,
                    "prev_close": float(quote.get("pc") or 0) or None,
                    "source": "finnhub",
                }
                insert_quote(conn, row)
                updated.append(symbol)
            except sqlite3.OperationalError:
                raise
            except Exception as exc:
                errors.append(f"{symbol}: {exc}")
                try:
                    log_ingest(conn, "finnhub", "error", f"quote-refresh {symbol}: {exc}")
                except sqlite3.OperationalError as log_exc:
                    if db_error_is_locked(log_exc):
                        raise
    finally:
        close = getattr(client, "close", None)
        if close is not None:
            close()
    return {
        "ok": bool(updated),
        "updated": updated,
        "errors": errors,
        "symbols": list(symbols),
    }


def open_quote_db(db_path: Path | None, *, timeout: float) -> sqlite3.Connection:
    """Open the database with a short busy timeout.

    A missing file is created. An existing file is not initialized with the
    shared 60-second wait.
    """
    from investment_agent.db import DEFAULT_DB_PATH, connect, init_db

    path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    if not path.exists():
        init_db(path)
    return connect(path, timeout=timeout)


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.rollback()
    except sqlite3.Error:
        pass


def execute_quote_refresh(
    *,
    now: datetime | None = None,
    db_path: Path | None = None,
    settings: Any | None = None,
    timeout: float = QUOTE_REFRESH_BUSY_TIMEOUT_SEC,
    connect_fn: Callable[..., sqlite3.Connection] | None = None,
    client_factory: Callable[[Any], Any] | None = None,
) -> int:
    """One quote refresh. Returns 0 outside market hours and when the DB is locked.

    ``now`` is an aware or ET-naive clock. The LaunchAgent leaves it unset.
    A locked database logs one line and does not raise.
    """
    from investment_agent.dashboard.today_view import in_market_hours

    clock = now if now is not None else datetime.now(ET)
    if not in_market_hours(clock):
        print(OUTSIDE_HOURS_LINE, flush=True)
        return 0

    if settings is None:
        from investment_agent.config import Settings

        settings = Settings.from_env()
    if not getattr(settings, "finnhub_api_key", ""):
        print(NO_KEY_LINE, flush=True)
        return 2

    opener = connect_fn or open_quote_db
    try:
        conn = opener(db_path, timeout=timeout)
    except sqlite3.OperationalError as exc:
        if db_error_is_locked(exc):
            print(BUSY_LINE, flush=True)
            return 0
        raise

    try:
        try:
            # Reserve the writer lock before any Finnhub call. A busy
            # database then exits here, with no quote request spent.
            conn.execute("BEGIN IMMEDIATE")
            symbols = quote_refresh_symbols(conn, session_date=_session_date(clock))
            if not symbols:
                _rollback_quietly(conn)
                print("quote-refresh: no symbols", flush=True)
                return 0
            if client_factory is not None:
                client = client_factory(settings)
            else:
                from investment_agent.providers.finnhub import FinnhubClient

                client = FinnhubClient(
                    settings.finnhub_api_key,
                    min_interval_sec=FINNHUB_MIN_INTERVAL_SEC,
                )
            result = store_finnhub_quotes(conn, symbols, client)
            conn.commit()
        except sqlite3.OperationalError as exc:
            if not db_error_is_locked(exc):
                raise
            _rollback_quietly(conn)
            print(BUSY_LINE, flush=True)
            return 0
    finally:
        conn.close()

    updated = result["updated"]
    if not updated:
        detail = "; ".join(result["errors"][:3]) or "no quotes"
        print(f"quote-refresh: no quotes stored ({detail})", flush=True)
        return 1
    print(
        f"quote-refresh: updated {len(updated)} symbols ({', '.join(updated)})",
        flush=True,
    )
    return 0
