#!/bin/bash
# Non-interactive ingest for LaunchAgent schedule (logs to ~/Library/Logs/investment-agent/).
# Usage: ./scripts/run_ingest_scheduled_mac.sh morning|afterclose
#
# Python steps use scripts/_resolve_python_env.sh ($PY). Under launchd, bare
# python3 is macOS /usr/bin/python3 (3.8 on Bob's Mac) and cannot import zoneinfo.
# A screener or overnight-funnel failure is logged and does not skip the daily close.

set -euo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT="$PWD"
MODE="${1:-morning}"
LOG_DIR="$HOME/Library/Logs/investment-agent"
LOG_FILE="$LOG_DIR/ingest.log"

mkdir -p "$LOG_DIR"
exec >>"$LOG_FILE" 2>&1

echo ""
echo "======== $(date '+%Y-%m-%d %H:%M:%S %Z') — scheduled ingest ($MODE) ========"

# shellcheck disable=SC1091
source "$ROOT/scripts/_resolve_python_env.sh"
echo "Python: $PY ($("$PY" --version 2>&1))"

if [[ ! -x "$ROOT/scripts/run_ingest_mac.sh" ]]; then
  chmod +x "$ROOT/scripts/run_ingest_mac.sh" 2>/dev/null || true
fi

FAILED=0

case "$MODE" in
  morning)
    morning_rc=0
    "$ROOT/scripts/run_ingest_mac.sh" --incremental || morning_rc=$?
    if [[ "$morning_rc" -ne 0 ]]; then
      echo "ERROR: morning ingest exited $morning_rc"
      FAILED=1
    fi
    ;;
  afterclose)
    ingest_rc=0
    "$ROOT/scripts/run_ingest_mac.sh" --after-close || ingest_rc=$?
    if [[ "$ingest_rc" -ne 0 ]]; then
      echo "ERROR: after-close ingest exited $ingest_rc"
      FAILED=1
    else
      echo "── scheduled screener after ingest ──"
      screener_rc=0
      "$PY" "$ROOT/scripts/run_period_screener.py" --days 14 --save || screener_rc=$?
      if [[ "$screener_rc" -ne 0 ]]; then
        echo "ERROR: scheduled screener exited $screener_rc"
        FAILED=1
      fi
      echo "── scheduled overnight funnel ──"
      funnel_rc=0
      PYTHONNOUSERSITE=1 "$PY" "$ROOT/scripts/run_overnight_funnel.py" --universe r1000 || funnel_rc=$?
      if [[ "$funnel_rc" -ne 0 ]]; then
        echo "ERROR: scheduled overnight funnel exited $funnel_rc"
        FAILED=1
      fi
      echo "── scheduled mtf shadow ──"
      mtf_rc=0
      PYTHONNOUSERSITE=1 "$PY" "$ROOT/scripts/run_mtf_shadow.py" || mtf_rc=$?
      if [[ "$mtf_rc" -ne 0 ]]; then
        echo "ERROR: scheduled mtf shadow exited $mtf_rc"
        FAILED=1
      fi
      echo "── scheduled daily close ──"
      close_rc=0
      "$PY" "$ROOT/scripts/run_daily_close.py" --daily || close_rc=$?
      if [[ "$close_rc" -ne 0 ]]; then
        echo "ERROR: scheduled daily close exited $close_rc"
        FAILED=1
      fi
    fi
    ;;
  *)
    echo "ERROR: unknown mode $MODE (use morning or afterclose)"
    exit 1
    ;;
esac

if [[ "$FAILED" -ne 0 ]]; then
  echo "======== finished with errors $(date '+%Y-%m-%d %H:%M:%S %Z') ========"
  exit 1
fi

echo "======== finished $(date '+%Y-%m-%d %H:%M:%S %Z') ========"
