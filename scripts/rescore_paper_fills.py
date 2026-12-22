#!/usr/bin/env python3
"""Re-score stored paper fills under honest fill rules and print old vs new.

The checkout does not contain the Mac paper database (``data/`` is gitignored).
Point ``--db`` at that file when you have it. Bars are read from each log's
``payload_json.bars`` unless ``--fetch`` loads Yahoo 5m (and 1m) history.

Usage:
  PYTHONPATH=src python3 scripts/rescore_paper_fills.py
  PYTHONPATH=src python3 scripts/rescore_paper_fills.py --db data/agent.db --fetch
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.backtest import _group_bars_by_date  # noqa: E402
from investment_agent.db import connect, init_db  # noqa: E402
from investment_agent.dashboard.readouts import persist_honest_rescore  # noqa: E402
from investment_agent.execution.paper_rescore import rescore_logged_fills  # noqa: E402
from investment_agent.providers.yfinance_bars import get_intraday_bars  # noqa: E402


def _loader(interval: str, lookback_days: int):
    cache: dict[str, dict[str, list[dict]]] = {}

    def load(ticker: str, session_date: str) -> list[dict] | None:
        key = ticker.upper()
        if key not in cache:
            try:
                raw = get_intraday_bars(key, lookback_days=lookback_days, interval=interval)
                cache[key] = _group_bars_by_date(raw)
            except Exception as exc:  # noqa: BLE001
                print(f"[rescore] {interval} fetch failed for {key}: {exc}", file=sys.stderr)
                cache[key] = {}
        bars = cache[key].get(session_date[:10])
        return list(bars) if bars else None

    return load


def main() -> int:
    parser = argparse.ArgumentParser(description="Re-score paper fills under honest rules")
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--account", default="gate_approved")
    parser.add_argument("--since", default=None)
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="Load Yahoo 5m (60d) and 1m (7d) bars when the log has none",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    conn = connect(init_db(args.db))
    try:
        summary = rescore_logged_fills(
            conn,
            bars_for=_loader("5m", 60) if args.fetch else None,
            minute_bars_for=_loader("1m", 7) if args.fetch else None,
            account_name=args.account,
            since=args.since,
        )
        # Dashboard reads this later. The GET route does not write it.
        if persist_honest_rescore(conn, summary):
            conn.commit()
    finally:
        conn.close()

    if args.json:
        print(json.dumps(summary, indent=2, default=str))
    else:
        compact = {k: v for k, v in summary.items() if k != "rows"}
        print(json.dumps(compact, indent=2, default=str))
        print("")
        print(
            f"Stored same-bar target wins: {summary['same_bar_target_wins_stored']} → "
            f"honest: {summary['same_bar_target_wins_new']}"
        )
        print(
            f"Stored net ${summary['stored']['total_net_pnl']:.2f} "
            f"({summary['stored']['wins']} wins / {summary['stored']['fills']} fills) → "
            f"honest net ${summary['honest']['total_net_pnl']:.2f} "
            f"({summary['honest']['wins']} wins / {summary['honest']['fills']} fills)"
        )
        if summary["fills_missing_bars"]:
            print(
                f"{summary['fills_missing_bars']} fill(s) had no 5m bars "
                "(pass --fetch or store bars on the log payload)."
            )
        if summary["fills_stored"] == 0:
            print("No stored paper fills in this database.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
