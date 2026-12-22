#!/bin/bash
# Install the 15-minute quote-only LaunchAgent (Mac local wall clock).
#
# Weekdays only (launchd Weekday 1–5). Every 15 minutes from 9:30 through
# 16:00 ET. Does not change the intraday rhythm plists.
#
# Default (ET wall clock — Mac timezone America/New_York):
#   9:30, 9:45, 10:00, …, 16:00
#
# Pacific (--pacific) — Bob's Mac on America/Los_Angeles (ET−3):
#   6:30, 6:45, 7:00, …, 13:00
#
# Usage:
#   ./scripts/install_quote_refresh_mac.sh
#   ./scripts/install_quote_refresh_mac.sh --pacific
#   ./scripts/install_quote_refresh_mac.sh --print-plist [--pacific]

set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(cd "$PWD" && pwd)"
QUOTE_SCRIPT="$ROOT/scripts/run_quote_refresh_mac.sh"
LABEL="com.investment-agent.quotes15m"
PLIST_PATH="${HOME}/Library/LaunchAgents/${LABEL}.plist"
LOG_DIR="${HOME}/Library/Logs/investment-agent"

PACIFIC=0
PRINT_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --pacific|--pt|--PST|--PDT) PACIFIC=1 ;;
    --print-plist) PRINT_ONLY=1 ;;
    -h|--help)
      echo "Usage: $0 [--pacific] [--print-plist]"
      exit 0
      ;;
    *)
      echo "Unknown argument: $arg" >&2
      echo "Usage: $0 [--pacific] [--print-plist]" >&2
      exit 1
      ;;
  esac
done

quote_slots_et() {
  local hour minute
  for hour in 9 10 11 12 13 14 15 16; do
    for minute in 0 15 30 45; do
      if [[ "$hour" -eq 9 && "$minute" -lt 30 ]]; then
        continue
      fi
      if [[ "$hour" -eq 16 && "$minute" -gt 0 ]]; then
        continue
      fi
      printf '%s %s\n' "$hour" "$minute"
    done
  done
}

INTERVALS=""
while read -r slot_hour slot_minute; do
  hour="$slot_hour"
  minute="$slot_minute"
  if [[ "$PACIFIC" -eq 1 ]]; then
    hour=$((10#$hour - 3))
    if [[ "$hour" -lt 0 ]]; then
      echo "ERROR: invalid Pacific hour for ${slot_hour}:${slot_minute}" >&2
      exit 1
    fi
  fi
  for day in 1 2 3 4 5; do
    INTERVALS+="    <dict>
      <key>Weekday</key><integer>${day}</integer>
      <key>Hour</key><integer>${hour}</integer>
      <key>Minute</key><integer>${minute}</integer>
    </dict>
"
  done
done < <(quote_slots_et)

render_plist() {
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>WorkingDirectory</key>
  <string>${ROOT}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONPATH</key>
    <string>${ROOT}/src</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${QUOTE_SCRIPT}</string>
  </array>
  <key>StartCalendarInterval</key>
  <array>
${INTERVALS}  </array>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/quotes15m.out.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/quotes15m.err.log</string>
</dict>
</plist>
EOF
}

if [[ "$PRINT_ONLY" -eq 1 ]]; then
  render_plist
  exit 0
fi

if [[ ! -f "$ROOT/.env" ]]; then
  echo "ERROR: .env missing — add FINNHUB_API_KEY first."
  exit 1
fi

chmod +x "$QUOTE_SCRIPT" 2>/dev/null || true
mkdir -p "$LOG_DIR" "$HOME/Library/LaunchAgents"

launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || true
render_plist > "$PLIST_PATH"
launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"
launchctl enable "gui/$(id -u)/${LABEL}"

echo ""
if [[ "$PACIFIC" -eq 1 ]]; then
  echo "Quote refresh LaunchAgent installed for Pacific wall clock (ET−3)."
  echo "  ${LABEL}"
  echo "  Monday–Friday, every 15 minutes, 6:30–13:00 PT"
else
  echo "Quote refresh LaunchAgent installed for Eastern wall clock."
  echo "  ${LABEL}"
  echo "  Monday–Friday, every 15 minutes, 9:30–16:00 ET"
  echo "On a Pacific Mac, re-run: $0 --pacific"
fi
echo "Logs: ${LOG_DIR}/quotes15m.out.log"
echo "      ${LOG_DIR}/quotes15m.err.log"
echo "The intraday rhythm agents are unchanged."
echo ""
