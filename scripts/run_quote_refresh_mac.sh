#!/bin/bash
# Quote-only Finnhub refresh for the 15-minute LaunchAgent.
#
# Uses the project interpreter ($PY from scripts/_resolve_python_env.sh).
# The Python entrypoint exits immediately outside 9:30–16:00 ET on an
# NYSE trading day, and exits 0 when the database is locked.
#
# Usage: ./scripts/run_quote_refresh_mac.sh

set -euo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT="$PWD"
# shellcheck disable=SC1091
source "$ROOT/scripts/_resolve_python_env.sh"

PYTHONNOUSERSITE=1 "$PY" "$ROOT/scripts/run_quote_refresh.py"
