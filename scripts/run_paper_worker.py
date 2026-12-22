#!/usr/bin/env python3
"""Paper ledger worker — no order placement. Dual arms: gate_approved + all_signals.

Each loop also fast-forwards the read-only ia-results clone and loads
account_snapshot.json when it is present. A missing repo is a warning.
An unchanged HEAD and snapshot file are not written into SQLite again.
A locked database during that load skips the tick and retries the next one.

During regular NYSE hours the same loop refreshes SPY, DIA, and QQQ from
Finnhub at most once every 5 minutes (``--index-quote-interval``, default
300, or ``INDEX_QUOTE_REFRESH_SEC``) before the paper tick. That write is
what Market Activity reads. A missing key, a Finnhub error, or a locked
database is logged and the tick still runs.

A locked database (ingest still writing) logs one line and waits for the
next tick. The tick rolls back first, so nothing from that paper attempt is
kept. Index quotes that already committed stay.
The 12:30 ET fill deadline and the 15:55 ET flatten run again on the next
tick that can write. They read the clock and the bars; they are not flags
consumed by a skipped tick.


Usage:
  PYTHONPATH=src .venv/bin/python3 scripts/run_paper_worker.py --once
  PYTHONPATH=src .venv/bin/python3 scripts/run_paper_worker.py --loop --interval 60
  PYTHONPATH=src .venv/bin/python3 scripts/run_paper_worker.py --once --force-complete --date 2026-10-17
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import connect, init_db
from investment_agent.execution.paper_runner import paper_status_payload, run_paper_tick
from investment_agent.index_quote_refresh import (
    IndexQuoteRefreshState,
    redact_secrets,
    refresh_regime_index_quotes,
)

# Pytest imports this loop. The refresh must not call Finnhub from those
# tests. Set INDEX_QUOTE_REFRESH_IN_TESTS=1 to exercise the hook.
_INDEX_QUOTE_REFRESH_IN_TESTS = "INDEX_QUOTE_REFRESH_IN_TESTS"
_index_quote_state = IndexQuoteRefreshState()

# Shared connect() waits 60s. This loop gives up after 10s so a long ingest
# lock does not stall the 60s cadence for a full minute before the quiet skip.
PAPER_WORKER_BUSY_TIMEOUT_SEC = 10.0
DB_BUSY_SKIP_LINE = "paper-worker: DB busy (ingest?), skipping this tick"


def _pull_ia_results_quietly(conn) -> None:
    """Read-only mirror refresh. Never places an order.

    A locked database raises so this tick is skipped and retried. Any other
    failure is printed with a timestamp and a sanitized message.
    """
    try:
        from investment_agent.broker.ia_snapshot import (
            log_snapshot_failure,
            pull_and_load_ia_results,
        )

        mirrored = pull_and_load_ia_results(conn)
        if mirrored.get("retry") or mirrored.get("reason") == "busy":
            raise sqlite3.OperationalError("database is locked")
        if mirrored.get("ok"):
            if not mirrored.get("unchanged"):
                conn.commit()
            return
        warning = mirrored.get("warning") or mirrored.get("reason") or "not loaded"
        print(f"[paper-worker] ia-results: {warning}", flush=True)
    except sqlite3.OperationalError:
        raise
    except Exception as exc:
        message = log_snapshot_failure("ia-results warning", exc)
        print(f"[paper-worker] ia-results: {message}", flush=True)


def db_error_is_locked(exc: BaseException) -> bool:
    """True when SQLite is busy or locked and a later tick can retry."""
    message = str(exc).lower()
    return "database is locked" in message or "busy" in message


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.rollback()
    except sqlite3.Error:
        pass


def _index_quote_refresh_enabled() -> bool:
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    return os.environ.get(_INDEX_QUOTE_REFRESH_IN_TESTS, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _refresh_index_quotes_quietly(
    conn: sqlite3.Connection,
    *,
    interval_sec: float | None,
) -> None:
    """Quote refresh before the tick. Failures are logged and do not skip it."""
    if not _index_quote_refresh_enabled():
        return
    try:
        refresh_regime_index_quotes(
            conn,
            state=_index_quote_state,
            interval_sec=interval_sec,
        )
    except Exception as exc:
        print(
            f"paper-worker: index quotes skipped ({redact_secrets(str(exc))})",
            flush=True,
        )


def run_tick_or_skip(
    conn: sqlite3.Connection,
    *,
    session_date_et: str | None,
    starting_cash: float,
    force_complete: bool,
    use_minute_bars: bool,
    index_quote_interval_sec: float | None = None,
) -> dict | None:
    """One paper tick. A locked database rolls back and returns None.

    Index quotes are refreshed first when the market is open and the 5-minute
    interval has elapsed. That refresh commits on its own, so a later locked
    tick does not drop the quotes. The failed tick commits nothing else. The
    next call runs the same cycle, including the 12:30 ET fill deadline and
    the 15:55 ET flatten.
    """
    try:
        _refresh_index_quotes_quietly(conn, interval_sec=index_quote_interval_sec)
        _pull_ia_results_quietly(conn)
        result = run_paper_tick(
            conn,
            session_date_et=session_date_et,
            starting_cash=starting_cash,
            force_complete=force_complete,
            use_minute_bars=use_minute_bars,
        )
        conn.commit()
        return result
    except sqlite3.OperationalError as exc:
        if not db_error_is_locked(exc):
            raise
        _rollback_quietly(conn)
        print(DB_BUSY_SKIP_LINE, flush=True)
        return None


def _print_tick(result: dict, *, json_out: bool) -> None:
    # launchd redirects stdout to a file. Without flush the tick line stays
    # in the block buffer and paper-worker.out.log looks frozen for hours.
    if json_out:
        print(json.dumps(result, indent=2, default=str), flush=True)
        return
    sig = result.get("signal") or {}
    bal = result.get("balances") or {}
    g = bal.get("gate_approved") or {}
    a = bal.get("all_signals") or {}
    print(
        f"[paper-worker] {result.get('session_date_et')} "
        f"ticker={sig.get('ticker') or '-'} "
        f"allow_trade={sig.get('allow_trade')} "
        f"gate_eq=${float(g.get('equity') or 0):.2f} "
        f"all_eq=${float(a.get('equity') or 0):.2f} "
        f"ok={result.get('ok')}",
        flush=True,
    )


def run_paper_worker_loop(
    conn: sqlite3.Connection,
    *,
    once: bool,
    loop: bool,
    interval: int,
    session_date_et: str | None,
    starting_cash: float,
    force_complete: bool,
    use_minute_bars: bool,
    json_out: bool,
    sleep: Callable[[float], None] = time.sleep,
    max_cycles: int | None = None,
    index_quote_interval_sec: float | None = None,
) -> None:
    """Run ticks until --once, or forever when --loop is set.

    ``max_cycles`` stops a test early. The LaunchAgent leaves it unset.
    ``index_quote_interval_sec`` is the SPY/DIA/QQQ refresh spacing. None
    uses ``INDEX_QUOTE_REFRESH_SEC`` or 300.
    """
    cycles = 0
    while True:
        result = run_tick_or_skip(
            conn,
            session_date_et=session_date_et,
            starting_cash=starting_cash,
            force_complete=force_complete,
            use_minute_bars=use_minute_bars,
            index_quote_interval_sec=index_quote_interval_sec,
        )
        if result is not None:
            _print_tick(result, json_out=json_out)
        cycles += 1
        if once or not loop:
            return
        if max_cycles is not None and cycles >= max_cycles:
            return
        sleep(max(interval, 15))


def main() -> int:
    parser = argparse.ArgumentParser(description="Paper execution worker (no broker)")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument(
        "--index-quote-interval",
        type=int,
        default=None,
        help=(
            "Seconds between SPY/DIA/QQQ Finnhub refreshes during regular "
            "NYSE hours (default 300, or INDEX_QUOTE_REFRESH_SEC)"
        ),
    )
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--date", type=str, default=None, help="ET session date YYYY-MM-DD")
    parser.add_argument(
        "--force-complete",
        action="store_true",
        help="Treat day as complete (EOD/backfill) using all available 5m bars",
    )
    parser.add_argument("--starting-cash", type=float, default=15_000.0)
    parser.add_argument("--status-only", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--use-1m",
        dest="use_1m",
        action="store_true",
        default=True,
        help="When a 5m fill bar is ambiguous, look up 1-minute bars (default)",
    )
    parser.add_argument(
        "--no-1m",
        dest="use_1m",
        action="store_false",
        help="Do not fetch 1-minute bars; ambiguous 5m bars use the conservative rule",
    )
    args = parser.parse_args()
    if not args.once and not args.loop and not args.status_only:
        args.once = True

    db_path = init_db(args.db)
    conn = connect(db_path, timeout=PAPER_WORKER_BUSY_TIMEOUT_SEC)
    try:
        if args.status_only:
            payload = paper_status_payload(conn)
            if args.json:
                print(json.dumps(payload, indent=2, default=str))
            else:
                sb = payload["scoreboard"]
                print(
                    f"[paper] day={payload['session_date_et']} "
                    f"gate_eq=${payload['balances']['gate_approved']['equity']:.2f} "
                    f"all_eq=${payload['balances']['all_signals']['equity']:.2f} "
                    f"fills={sb['arms']['gate_approved']['fills']} "
                    f"pass={sb['paper_pass']}"
                )
            return 0

        run_paper_worker_loop(
            conn,
            once=args.once,
            loop=args.loop,
            interval=args.interval,
            session_date_et=args.date,
            starting_cash=args.starting_cash,
            force_complete=args.force_complete,
            use_minute_bars=args.use_1m,
            json_out=args.json,
            index_quote_interval_sec=args.index_quote_interval,
        )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
