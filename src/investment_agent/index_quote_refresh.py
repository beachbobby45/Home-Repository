"""Five-minute Finnhub refresh of SPY, DIA, and QQQ for the paper worker.

The hourly ``trade_refresh`` job is what used to write ``quotes``. Market
Activity on today's session prefers those rows when they are strictly newer
than the morning snapshot, so this refresh runs inside the paper worker's
existing loop, before that tick's evaluation.

Regular NYSE hours only (09:30–16:00 ET, weekdays that are not full-day
holidays). A missing API key, a Finnhub error, or a locked database is logged
and swallowed. The paper tick still runs.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from investment_agent.regime import REGIME_SYMBOLS

ET = ZoneInfo("America/New_York")

# Default spacing between Finnhub pulls. Override with INDEX_QUOTE_REFRESH_SEC
# or the paper worker's --index-quote-interval.
INDEX_QUOTE_REFRESH_INTERVAL_SEC = 300
INDEX_QUOTE_REFRESH_ENV = "INDEX_QUOTE_REFRESH_SEC"
# A locked database should not add the worker's full busy wait on top of the tick.
INDEX_QUOTE_BUSY_TIMEOUT_MS = 1000

NO_KEY_LINE = "paper-worker: index quotes skipped, FINNHUB_API_KEY not set"
LOCKED_LINE = "paper-worker: index quotes skipped, database is locked"
HISTORY_LOCKED_LINE = (
    "paper-worker: index quotes stored; market activity history not recorded "
    "(database is locked)"
)

_TOKEN_QUERY = re.compile(r"(?i)([?&]?(?:token|apikey|api_key)=)([^&\s]+)")
_BEARER = re.compile(r"(?i)\bbearer\s+\S+")


@dataclass
class IndexQuoteRefreshState:
    """Process-local throttle. A restart refreshes on the next open tick."""

    last_attempt_monotonic: float | None = None
    missing_key_logged: bool = False


def index_quote_refresh_interval_sec() -> float:
    """Seconds between refreshes. Invalid or empty env keeps the 300s default."""
    raw = os.environ.get(INDEX_QUOTE_REFRESH_ENV, "").strip()
    if not raw:
        return float(INDEX_QUOTE_REFRESH_INTERVAL_SEC)
    try:
        value = float(raw)
    except ValueError:
        return float(INDEX_QUOTE_REFRESH_INTERVAL_SEC)
    if value <= 0:
        return float(INDEX_QUOTE_REFRESH_INTERVAL_SEC)
    return value


def db_error_is_locked(exc: BaseException) -> bool:
    message = str(exc).lower()
    return "database is locked" in message or "busy" in message


def redact_secrets(text: str, *secrets: str) -> str:
    """Drop API keys and token query values. Does not print the secret."""
    cleaned = str(text)
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = _TOKEN_QUERY.sub(r"\1[redacted]", cleaned)
    cleaned = _BEARER.sub("bearer [redacted]", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:300]


def _as_et(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=ET)
    return now.astimezone(ET)


def captured_at_iso(now: datetime) -> str:
    """UTC ISO timestamp, the form ``quotes.captured_at`` already uses."""
    return _as_et(now).astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.rollback()
    except sqlite3.Error:
        pass


def _busy_timeout_ms(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA busy_timeout").fetchone()
    if row is None or row[0] is None:
        return 0
    return int(row[0])


def _quote_row(symbol: str, quote: dict, captured_at: str) -> dict[str, Any]:
    return {
        "ticker": symbol,
        "captured_at": captured_at,
        "price": float(quote["c"]),
        "open": float(quote.get("o") or 0) or None,
        "high": float(quote.get("h") or 0) or None,
        "low": float(quote.get("l") or 0) or None,
        "prev_close": float(quote.get("pc") or 0) or None,
        "source": "finnhub",
    }


def _fetch_and_store(
    conn: sqlite3.Connection,
    client: Any,
    *,
    captured_at: str,
    api_key: str,
) -> dict[str, Any]:
    from investment_agent.db import insert_quote, log_ingest

    updated: list[str] = []
    errors: list[str] = []
    try:
        for symbol in REGIME_SYMBOLS:
            try:
                quote = client.get_quote(symbol)
                insert_quote(conn, _quote_row(symbol, quote, captured_at))
                updated.append(symbol)
            except sqlite3.OperationalError:
                raise
            except Exception as exc:
                detail = redact_secrets(f"{symbol}: {exc}", api_key)
                errors.append(detail)
                try:
                    log_ingest(conn, "finnhub", "error", f"index-quote {detail}")
                except sqlite3.OperationalError as log_exc:
                    if db_error_is_locked(log_exc):
                        raise
    finally:
        close = getattr(client, "close", None)
        if close is not None:
            close()
    return {"updated": updated, "errors": errors}


def _finnhub_client(api_key: str) -> Any:
    """Finnhub client with a 10s timeout. ``close`` also closes the HTTP client.

    ``FinnhubClient`` only closes an HTTP client it constructed itself.
    """
    import httpx

    from investment_agent.providers.finnhub import FinnhubClient

    http = httpx.Client(timeout=10.0)
    inner = FinnhubClient(api_key, min_interval_sec=1.05, client=http)

    class _Client:
        def get_quote(self, symbol: str) -> dict:
            return inner.get_quote(symbol)

        def close(self) -> None:
            inner.close()
            http.close()

    return _Client()


def _record_evaluation(conn: sqlite3.Connection, when: datetime) -> None:
    from investment_agent.market_activity import evaluate_market_activity

    evaluate_market_activity(conn, when=when, persist=True)


def _print_fetch(updated: list[str], errors: list[str]) -> None:
    if updated and errors:
        detail = "; ".join(errors[:3])
        print(
            f"paper-worker: index quotes updated {', '.join(updated)}; errors: {detail}",
            flush=True,
        )
        return
    if updated:
        print(f"paper-worker: index quotes updated {', '.join(updated)}", flush=True)
        return
    detail = "; ".join(errors[:3]) or "no quotes"
    print(f"paper-worker: index quotes failed: {detail}", flush=True)


def refresh_regime_index_quotes(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    state: IndexQuoteRefreshState | None = None,
    interval_sec: float | None = None,
    settings: Any | None = None,
    client_factory: Callable[[Any], Any] | None = None,
    monotonic: Callable[[], float] | None = None,
    record_evaluation: bool = True,
    busy_timeout_ms: int = INDEX_QUOTE_BUSY_TIMEOUT_MS,
) -> dict[str, Any]:
    """Refresh SPY, DIA, and QQQ when the market is open and the interval elapsed.

    Returns a result dict and does not raise for a missing key, a Finnhub
    error, or a locked database. ``state`` remembers the last attempt in this
    process. Pass the same object on every tick.
    """
    from investment_agent.dashboard.today_view import in_market_hours

    clock = _as_et(now if now is not None else datetime.now(ET))
    mono = monotonic or time.monotonic
    holder = state if state is not None else IndexQuoteRefreshState()
    spacing = (
        float(interval_sec)
        if interval_sec is not None and interval_sec > 0
        else index_quote_refresh_interval_sec()
    )
    result: dict[str, Any] = {
        "ran": False,
        "skipped": None,
        "updated": [],
        "errors": [],
        "locked": False,
        "evaluation_recorded": False,
    }
    if not in_market_hours(clock):
        result["skipped"] = "outside_hours"
        return result
    if (
        holder.last_attempt_monotonic is not None
        and mono() - holder.last_attempt_monotonic < spacing
    ):
        result["skipped"] = "throttled"
        return result

    if settings is None:
        from investment_agent.config import Settings

        settings = Settings.from_env()
    api_key = str(getattr(settings, "finnhub_api_key", "") or "")
    if not api_key.strip():
        if not holder.missing_key_logged:
            print(NO_KEY_LINE, flush=True)
            holder.missing_key_logged = True
        result["skipped"] = "no_key"
        return result

    if client_factory is not None:
        client = client_factory(settings)
    else:
        client = _finnhub_client(api_key)

    previous_busy = _busy_timeout_ms(conn)
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    try:
        try:
            fetched = _fetch_and_store(
                conn,
                client,
                captured_at=captured_at_iso(clock),
                api_key=api_key,
            )
            conn.commit()
        except sqlite3.OperationalError as exc:
            _rollback_quietly(conn)
            if not db_error_is_locked(exc):
                raise
            print(LOCKED_LINE, flush=True)
            result["locked"] = True
            result["skipped"] = "locked"
            return result
    finally:
        try:
            conn.execute(f"PRAGMA busy_timeout={previous_busy}")
        except sqlite3.Error:
            pass

    holder.last_attempt_monotonic = mono()
    result["ran"] = True
    result["updated"] = list(fetched["updated"])
    result["errors"] = list(fetched["errors"])
    _print_fetch(result["updated"], result["errors"])

    complete = set(result["updated"]) == set(REGIME_SYMBOLS)
    if not record_evaluation or not complete:
        return result
    try:
        _record_evaluation(conn, clock)
        conn.commit()
    except sqlite3.OperationalError as exc:
        _rollback_quietly(conn)
        if not db_error_is_locked(exc):
            raise
        print(HISTORY_LOCKED_LINE, flush=True)
        result["locked"] = True
        return result
    except Exception as exc:
        _rollback_quietly(conn)
        detail = redact_secrets(str(exc), api_key)
        print(
            f"paper-worker: index quotes stored; market activity history not recorded "
            f"({type(exc).__name__}: {detail})",
            flush=True,
        )
        return result
    result["evaluation_recorded"] = True
    return result
