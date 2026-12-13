#!/usr/bin/env python3
"""Paper ledger worker — no order placement. Dual arms: gate_approved + all_signals.

Each loop also fast-forwards the read-only ia-results clone and loads
account_snapshot.json when it is present. A missing repo is a warning.


Usage:
  PYTHONPATH=src .venv/bin/python3 scripts/run_paper_worker.py --once
  PYTHONPATH=src .venv/bin/python3 scripts/run_paper_worker.py --loop --interval 60
  PYTHONPATH=src .venv/bin/python3 scripts/run_paper_worker.py --once --force-complete --date 2026-10-17
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import connect, init_db
from investment_agent.execution.paper_runner import paper_status_payload, run_paper_tick


def _pull_ia_results_quietly(conn) -> None:
    """Read-only mirror refresh. Never raises and never places an order."""
    try:
        from investment_agent.broker.ia_snapshot import pull_and_load_ia_results

        mirrored = pull_and_load_ia_results(conn)
        if mirrored.get("ok"):
            conn.commit()
            return
        print(
            f"[paper-worker] ia-results: {mirrored.get('warning') or mirrored.get('reason') or 'not loaded'}",
            flush=True,
        )
    except Exception as exc:
        print(f"[paper-worker] ia-results warning: {type(exc).__name__}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Paper execution worker (no broker)")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--interval", type=int, default=60)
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
    conn = connect(db_path)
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

        while True:
            _pull_ia_results_quietly(conn)
            result = run_paper_tick(
                conn,
                session_date_et=args.date,
                starting_cash=args.starting_cash,
                force_complete=args.force_complete,
                use_minute_bars=args.use_1m,
            )
            conn.commit()
            if args.json:
                print(json.dumps(result, indent=2, default=str))
            else:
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
                    f"ok={result.get('ok')}"
                )
            if args.once or not args.loop:
                break
            time.sleep(max(args.interval, 15))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
