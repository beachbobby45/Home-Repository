#!/bin/bash
# Morning precheck — before you place limit orders (~6:30–9:30 AM local).
# 1) Optional incremental ingest (skip if after-close EOD ran last night)
# 2) Re-run screener + build Trade tab candidates
# Does NOT replace Step 3 — run ./scripts/run_refresh_live_mac.sh right before you buy.
#
# Usage:
#   ./scripts/run_morning_prep_mac.sh
#   ./scripts/run_morning_prep_mac.sh --with-ingest   # force incremental ingest first

set -euo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT="$PWD"
# shellcheck disable=SC1091
source "$ROOT/scripts/_resolve_python_env.sh"

WITH_INGEST=0
for arg in "$@"; do
  case "$arg" in
    --with-ingest) WITH_INGEST=1 ;;
  esac
done

echo ""
echo "  AI Investment Agent — morning prep"
echo "  Folder: $ROOT"
echo "  Python: $PY ($("$PY" --version 2>&1))"
echo ""

if [[ "$WITH_INGEST" -eq 1 ]]; then
  echo "── Incremental ingest ──"
  chmod +x "$ROOT/scripts/run_ingest_mac.sh" 2>/dev/null || true
  "$ROOT/scripts/run_ingest_mac.sh" --incremental
  echo ""
fi

echo "── Prepare today's trades (screener + candidates + Special Watch) ──"
PYTHONNOUSERSITE=1 "$PY" - <<'PY'
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path("src").resolve()))
try:
    import pandas  # noqa: F401
    import numpy  # noqa: F401
except ImportError as exc:
    print(f"ERROR: pandas/numpy: {exc}")
    print("Fix: double-click scripts/Fix Ingest Python.command")
    sys.exit(1)
from investment_agent.db import connect, init_db
from investment_agent.daily_rhythm import build_trading_candidates
from investment_agent.close_report import save_rank_snapshot
from investment_agent.overnight_funnel import ensure_special_watch_for_morning
from investment_agent.period_screener import (
    build_ranked_candidates,
    date_range_for_period,
    list_trading_dates,
    run_period_screener,
    save_screener_run,
)
from investment_agent.screen_actions import ACTION_PERIOD_SCREENER, record_screen_action
from investment_agent.account import build_dashboard_summary, set_day_gate_mode, get_day_gate_mode
from investment_agent.trading_day import build_trading_day_status, today_et_str
from investment_agent.watchlist import sync_special_watch_into_consideration

conn = connect(init_db())
try:
    # v1 paper defaults: produce day-gate + Special Watch in consideration pool.
    # Thresholds stay produce ≥50 / flip 45 / preserve ≥60. This only selects the mode.
    if get_day_gate_mode(conn) != "produce":
        set_day_gate_mode(conn, "produce")
    sw_sync = sync_special_watch_into_consideration(conn, "datacenter_us")
    # Always union Tony's Special Watch into the morning pre-market assessment.
    assessment = ensure_special_watch_for_morning(conn, refresh_if_missing=True)
    special = assessment["special_watch"]
    summary = build_dashboard_summary(conn)
    deploy = float(summary.tradable_cash or 10000)
    start, end = date_range_for_period(14, conn=conn)
    trading_dates = list_trading_dates(conn, count=14)
    result = run_period_screener(
        conn, start_date=start, end_date=end, tradable_cash=deploy,
        min_days_screened=1, trading_dates=trading_dates, requested_trading_days=14,
    )
    save_screener_run(conn, result)
    record_screen_action(conn, ACTION_PERIOD_SCREENER, detail=f"Morning prep · {len(result.get('candidates', []))} candidates")
    # Freeze today's top-20 so ops health / close reports see a rank snapshot.
    day = today_et_str()
    ranked = build_ranked_candidates(
        conn, period_days=14, require_opportunity_floor=True
    ).get("ranked", [])[:20]
    save_rank_snapshot(conn, day, ranked)
    candidates = build_trading_candidates(conn, limit=15, period_days=14)
    status = build_trading_day_status(conn)
    conn.commit()
    handoff = assessment.get("handoff") or {}
    print(json.dumps({
        "candidate_count": len(candidates),
        "rank_snapshot_date": day,
        "rank_snapshot_count": len(ranked),
        "top_pick": (status.get("top_pick") or {}).get("ticker"),
        "verdict": status.get("verdict"),
        "headline": status.get("headline"),
        "day_gate_mode": get_day_gate_mode(conn),
        "special_watch_sync": sw_sync,
        "morning_assessment_count": len(assessment["tickers"]),
        "special_watch_preset": assessment["special_watch_preset"],
        "special_watch_count": len(special),
        "special_watch_included": assessment["special_watch_included"],
        "overnight_shortlist_size": handoff.get("shortlist_size"),
        "overnight_stale": handoff.get("stale"),
        "assessment_sample": assessment["tickers"][:12],
    }, indent=2))
finally:
    conn.close()
PY

echo ""
echo "Next: open dashboard → Trade tab → Refresh live before buy"
echo "Or:  ./scripts/run_refresh_live_mac.sh"
echo "Note: Tony Special Watch (datacenter_us) is always in morning assessment."
echo ""
