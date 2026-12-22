#!/bin/bash
# Double-click after close — overnight score → morning shortlist.

cd "$(dirname "$0")/.." || exit 1
ROOT="$PWD"

echo ""
echo "  AI Investment Agent — Overnight funnel"
echo "  Folder: $ROOT"
echo ""

chmod +x "$ROOT/scripts/run_overnight_funnel_mac.sh" 2>/dev/null || true
"$ROOT/scripts/run_overnight_funnel_mac.sh"
STATUS=$?

echo ""
if [[ $STATUS -eq 0 ]]; then
  echo "Overnight funnel done. Tomorrow: Morning Prep (Special Watch is included)."
else
  echo "Overnight funnel exited with code $STATUS."
fi

read -r -p "Press Enter to close this window…"
exit $STATUS
