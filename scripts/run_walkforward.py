#!/usr/bin/env python3
"""Replay ranked names with honest fills and print a measurement report.

Does not change any strategy threshold. Uses a stored rank snapshot or the
point-in-time screener for each date, then 5-minute bars (Massive/Polygon
when a key is set, otherwise yfinance).

  PYTHONPATH=src python3 scripts/run_walkforward.py --since 2026-10-20 --until 2026-10-21
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.close_report import build_ranked_top20_for_date  # noqa: E402
from investment_agent.db import connect, init_db  # noqa: E402
from investment_agent.period_screener import list_trading_dates  # noqa: E402
from investment_agent.pullback_entry import compute_pullback_trade_plan  # noqa: E402
from investment_agent.dashboard.readouts import persist_walkforward_report  # noqa: E402
from investment_agent.walkforward import (  # noqa: E402
    fetch_session_bars,
    replay_names,
    summarize_replay,
)


def _names_for_day(conn, day: str) -> list[dict]:
    ranked = build_ranked_top20_for_date(conn, day)
    names = []
    for index, row in enumerate(ranked[:20], start=1):
        plan = compute_pullback_trade_plan(
            session_open=float(row.get("session_open") or row.get("open") or 0),
            avg_range_pct=float(row.get("avg_range_pct") or 0),
            deploy_dollar=15_000,
        )
        if not plan:
            names.append({"rank": index, "ticker": row.get("ticker")})
            continue
        names.append(
            {
                "rank": row.get("rank") or index,
                "ticker": row.get("ticker"),
                "limit_buy": plan["limit_buy_price"],
                "limit_sell": plan["limit_sell_price"],
                "stop": plan["stop_price"],
                "shares": plan["shares"],
            }
        )
    return names


def main() -> int:
    parser = argparse.ArgumentParser(description="Walk-forward measurement replay")
    parser.add_argument("--since", default="2026-10-20")
    parser.add_argument("--until", default=None)
    parser.add_argument("--db", type=Path, default=None)
    args = parser.parse_args()
    conn = connect(init_db(args.db))
    try:
        until = args.until or args.since
        days = [d for d in list_trading_dates(conn, count=120, end_date=until) if d >= args.since]
        rows = []
        for day in days:
            rows.extend(
                replay_names(
                    day,
                    _names_for_day(conn, day),
                    lambda ticker, session, _day=day: fetch_session_bars(ticker, session),
                )
            )
        summary = summarize_replay(rows)
        persist_walkforward_report(conn, summary)
        conn.commit()
        print(json.dumps(summary, indent=2))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
