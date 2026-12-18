#!/bin/bash
# Overnight larger-universe research funnel → morning shortlist.
# Run after US cash close (ideal 16:15–23:00 ET), after after-close ingest.
#
# Usage:
#   ./scripts/run_overnight_funnel_mac.sh
#   ./scripts/run_overnight_funnel_mac.sh --universe r1000
#   ./scripts/run_overnight_funnel_mac.sh --with-eod
#   ./scripts/run_overnight_funnel_mac.sh --load-r1000 --with-eod --universe r1000

set -euo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT="$PWD"
# shellcheck disable=SC1091
source "$ROOT/scripts/_resolve_python_env.sh"

WITH_EOD=0
LOAD_R1000=0
FUNNEL_ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --with-eod)
      WITH_EOD=1
      shift
      ;;
    --load-r1000)
      LOAD_R1000=1
      shift
      ;;
    --universe)
      FUNNEL_ARGS+=(--universe "$2")
      shift 2
      ;;
    *)
      FUNNEL_ARGS+=("$1")
      shift
      ;;
  esac
done

echo ""
echo "  AI Investment Agent — overnight funnel"
echo "  Folder: $ROOT"
echo "  Python: $PY ($("$PY" --version 2>&1))"
echo ""

if [[ "$LOAD_R1000" -eq 1 ]]; then
  echo "── Load r1000 preset into watchlist (union) ──"
  PYTHONNOUSERSITE=1 "$PY" "$ROOT/scripts/manage_watchlist.py" load-preset r1000
  echo ""
fi

if [[ "$WITH_EOD" -eq 1 ]]; then
  echo "── End-of-day ingest + screener first ──"
  chmod +x "$ROOT/scripts/run_end_of_day_mac.sh" 2>/dev/null || true
  "$ROOT/scripts/run_end_of_day_mac.sh" --skip-report
  echo ""
fi

echo "── Overnight score → morning shortlist (Special Watch forced) ──"
# bash 3.2 (macOS) safe empty-array expand
PYTHONNOUSERSITE=1 "$PY" "$ROOT/scripts/run_overnight_funnel.py" ${FUNNEL_ARGS[@]+"${FUNNEL_ARGS[@]}"}

echo ""
echo "Handoff: data/overnight_shortlist.json"
echo "Morning: ./scripts/run_morning_prep_mac.sh"
echo "  (always unions Tony Special Watch = datacenter_us into pre-market assessment)"
echo ""
