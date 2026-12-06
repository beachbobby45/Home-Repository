#!/usr/bin/env python3
"""Overnight research funnel → morning shortlist handoff (Phase 1–2).

Typical Mac flow (after US cash close):
  1) Load expanded universe (optional): manage_watchlist.py load-preset r1000
  2) After-close ingest: ./scripts/run_end_of_day_mac.sh
  3) This job: ./scripts/run_overnight_funnel_mac.sh

Morning:
  ./scripts/run_morning_prep_mac.sh  # unions Tony's Special Watch into assessment
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import connect, init_db
from investment_agent.overnight_funnel import (
    DEFAULT_SHORTLIST_SIZE,
    SPECIAL_WATCH_PRESET,
    handoff_path,
    run_overnight_funnel,
)
from investment_agent.screen_actions import ACTION_OVERNIGHT_FUNNEL, record_screen_action


def main() -> None:
    parser = argparse.ArgumentParser(description="Overnight universe funnel → AM shortlist")
    parser.add_argument(
        "--universe",
        default=None,
        help="Preset to score (default: active watchlist). Use r1000 for Phase B.",
    )
    parser.add_argument(
        "--shortlist-size",
        type=int,
        default=DEFAULT_SHORTLIST_SIZE,
        help="Morning shortlist target (20–50, default 30)",
    )
    parser.add_argument(
        "--adv-min",
        type=float,
        default=None,
        help="Stage 0 ADV$ floor (default: $2M Phase A / $5M for r1000)",
    )
    parser.add_argument(
        "--no-swing-prefilter",
        action="store_true",
        help="Skip 1.5–5%% Stage 0b swing pre-filter",
    )
    parser.add_argument(
        "--special-watch",
        default=SPECIAL_WATCH_PRESET,
        help=f"Tony Special Watch preset (default: {SPECIAL_WATCH_PRESET})",
    )
    parser.add_argument(
        "--no-force-special-watch",
        action="store_true",
        help="Do not force Special Watch into shortlist (not recommended)",
    )
    parser.add_argument("--db", type=Path, default=None, help="SQLite path")
    parser.add_argument("--json", action="store_true", help="Print full handoff JSON")
    args = parser.parse_args()

    size = max(20, min(int(args.shortlist_size), 50))
    conn = connect(init_db(args.db) if args.db else init_db())
    try:
        handoff = run_overnight_funnel(
            conn,
            universe_preset=args.universe,
            shortlist_size=size,
            adv_min=args.adv_min,
            apply_swing_prefilter=not args.no_swing_prefilter,
            special_watch_preset=args.special_watch,
            force_special_watch=not args.no_force_special_watch,
            persist=True,
            db_path=args.db,
        )
        record_screen_action(
            conn,
            ACTION_OVERNIGHT_FUNNEL,
            detail=(
                f"shortlist={handoff['shortlist_size']} "
                f"special={handoff['special_watch_on_shortlist']} "
                f"plan_complete={handoff['plan_complete_count']}"
            ),
        )
        conn.commit()
    finally:
        conn.close()

    path = handoff_path(args.db)
    if args.json:
        print(json.dumps(handoff, indent=2))
    else:
        print(
            json.dumps(
                {
                    "ok": True,
                    "session_date_et": handoff["session_date_et"],
                    "universe_size": handoff["universe_size"],
                    "stage0_eligible": handoff["stage0"]["tradeable_eligible"],
                    "research_count": handoff["research_count"],
                    "plan_complete_count": handoff["plan_complete_count"],
                    "shortlist_size": handoff["shortlist_size"],
                    "special_watch_preset": handoff["special_watch_preset"],
                    "special_watch_on_shortlist": handoff["special_watch_on_shortlist"],
                    "forced_special_watch_count": handoff["forced_special_watch_count"],
                    "handoff_path": str(path),
                    "top": [
                        r["ticker"]
                        for r in handoff["shortlist"]
                        if not r.get("regime_only")
                    ][:10],
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
