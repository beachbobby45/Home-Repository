#!/usr/bin/env python3
"""Compare stored 6-part and 8-part Market Activity scores.

Reads market_activity_evaluations. Does not recompute, write, or change a
threshold. VWAP history is only as long as the 5-minute bars that were
available when the row was stored (yfinance keeps about 60 days).

  PYTHONPATH=src python3 scripts/market_activity_shadow_compare.py
  PYTHONPATH=src python3 scripts/market_activity_shadow_compare.py --db /path/to/agent.db
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import DEFAULT_DB_PATH  # noqa: E402
from investment_agent.market_activity import (  # noqa: E402
    VWAP_HISTORY_NOTE,
    format_shadow_report,
    shadow_compare,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare stored gate and full Market Activity scores.")
    parser.add_argument(
        "--db",
        default=None,
        help="SQLite database. Defaults to data/agent.db. Read-only; missing file is not created.",
    )
    args = parser.parse_args(argv)
    path = Path(args.db) if args.db else DEFAULT_DB_PATH
    if not path.is_file():
        print("No stored market-activity history: database is not on disk.")
        print(VWAP_HISTORY_NOTE)
        print("Sessions whose day-gate verdict would differ: 0")
        return 0
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        print(format_shadow_report(shadow_compare(conn)))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
