#!/usr/bin/env python3
"""Quote-only Finnhub refresh. Exits 0 outside market hours and when the DB is locked.

The Mac LaunchAgent runs this through scripts/run_quote_refresh_mac.sh.
One shot, then exit. It does not loop.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.quote_refresh import execute_quote_refresh


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Quote-only Finnhub refresh (market hours)")
    parser.add_argument("--db", type=Path, default=None)
    args = parser.parse_args(argv)
    return execute_quote_refresh(db_path=args.db)


if __name__ == "__main__":
    raise SystemExit(main())
