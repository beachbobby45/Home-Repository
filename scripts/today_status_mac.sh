#!/bin/bash
# Today's status so far — paper books, day gate, #1 pick, fills, ops health (Mac).
#
# Usage:
#   cd ~/Home-Repository
#   ./scripts/today_status_mac.sh
#
# Optional:
#   ./scripts/today_status_mac.sh --json    # raw API dump

set -euo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT="$(cd "$PWD" && pwd)"
# shellcheck disable=SC1091
source "$ROOT/scripts/_resolve_python_env.sh" 2>/dev/null || true
PY="${PY:-$ROOT/.venv/bin/python3}"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONNOUSERSITE=1

BASE="${DASHBOARD_URL:-http://127.0.0.1:8080}"
JSON_ONLY=0
FORCE_REFRESH=0
for arg in "$@"; do
  case "$arg" in
    --json|-j) JSON_ONLY=1 ;;
    --refresh|-r) FORCE_REFRESH=1 ;;
  esac
done

HTTP=$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 3 "$BASE/api/health" 2>/dev/null || echo "000")
if [[ "$HTTP" != "200" ]]; then
  echo "Dashboard not responding at $BASE (HTTP $HTTP)"
  echo "Try: ./scripts/hard_restart_dashboard_mac.sh"
  exit 1
fi

if [[ "$JSON_ONLY" -eq 1 ]]; then
  echo "=== /api/paper/status ==="
  curl -s --connect-timeout 5 "$BASE/api/paper/status" | "$PY" -m json.tool
  echo ""
  echo "=== /api/trading-day/status ==="
  curl -s --connect-timeout 8 "$BASE/api/trading-day/status" | "$PY" -m json.tool
  echo ""
  echo "=== /api/ops/health ==="
  curl -s --connect-timeout 8 "$BASE/api/ops/health" | "$PY" -m json.tool
  exit 0
fi

echo "=== Today so far ($(date '+%a %b %d %Y %I:%M %p %Z')) ==="
echo "Dashboard: $BASE"
echo ""

export FORCE_REFRESH
"$PY" - <<'PY'
import json
import os
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

BASE = "http://127.0.0.1:8080"
ET = ZoneInfo("America/New_York")
PT = ZoneInfo("America/Los_Angeles")
FORCE_REFRESH = os.environ.get("FORCE_REFRESH", "0").strip() in {"1", "true", "yes"}


def get(path: str, timeout: float = 12.0) -> dict:
    req = urllib.request.Request(f"{BASE}{path}", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def money(x) -> str:
    try:
        return f"${float(x):,.2f}"
    except (TypeError, ValueError):
        return "—"


def trading_day_local() -> dict:
    """Fallback when dashboard /api/trading-day/status is slow or stuck."""
    from investment_agent.db import connect, init_db
    from investment_agent.trading_day import build_trading_day_status

    conn = connect(init_db())
    try:
        return build_trading_day_status(conn)
    finally:
        conn.close()


now_et = datetime.now(ET)
now_pt = datetime.now(PT)
print(f"Clock: {now_et.strftime('%Y-%m-%d %H:%M ET')} · {now_pt.strftime('%H:%M PT')}")
print()

# --- Paper ---
try:
    paper = get("/api/paper/status")
except Exception as e:
    print(f"paper/status FAILED: {e}")
    paper = {}

day = paper.get("session_date_et") or "—"
print(f"Session (ET): {day}")
print(f"Mode: {paper.get('execution_mode', '—')} · allocation={paper.get('allocation_mode', '—')}")
if paper.get("kill_switch_active"):
    print("KILL SWITCH: ACTIVE — no new automated entries")
else:
    print("Kill switch: off")

bals = paper.get("balances") or {}
today = paper.get("today") or {}
for name in ("gate_approved", "all_signals"):
    bal = bals.get(name) or {}
    log = today.get(name) or {}
    label = "Gate" if name == "gate_approved" else "All-signals"
    print(
        f"{label}: equity={money(bal.get('equity'))} "
        f"settled={money(bal.get('settled_cash'))} "
        f"unsettled={money(bal.get('unsettled_cash'))}"
    )
    if log:
        filled = "YES" if log.get("filled") else "no"
        ticker = log.get("ticker") or "—"
        status = log.get("status") or "—"
        pnl = log.get("net_pnl")
        pnl_s = money(pnl) if pnl is not None else "—"
        print(
            f"  today: status={status} ticker={ticker} filled={filled} "
            f"net={pnl_s} exit={log.get('exit_reason') or '—'}"
        )
    else:
        print("  today: (no session log yet)")

sb = paper.get("scoreboard") or {}
arms = sb.get("arms") or {}
gate = arms.get("gate_approved") or {}
print(
    f"Scoreboard (gate): fills={gate.get('fills', 0)} "
    f"total_net={money(gate.get('total_net_pnl'))} "
    f"paper_pass={'YES' if sb.get('paper_pass') else 'not yet'}"
)
print()

# --- Trading day / MA ---
td_path = "/api/trading-day/status?refresh=1" if FORCE_REFRESH else "/api/trading-day/status"
td_source = "api"
try:
    td = get(td_path, timeout=20.0)
except Exception as e:
    print(f"trading-day/status API slow/failed ({e}) — using local DB build…")
    try:
        td = trading_day_local()
        td_source = "local"
    except Exception as e2:
        print(f"local trading-day build FAILED: {e2}")
        td = {}
        td_source = "none"

print(f"Day verdict: {td.get('verdict') or '—'} — {td.get('headline') or ''}  [{td_source}]")
if td.get("detail"):
    print(f"  {td['detail']}")
pick = td.get("top_pick") or {}
if pick:
    print(
        f"#1 pick: {pick.get('ticker')} · "
        f"buy {money(pick.get('limit_buy_price') or pick.get('entry_price'))} · "
        f"sell {money(pick.get('limit_sell_price') or pick.get('target_price'))} · "
        f"stop {money(pick.get('stop_price'))}"
    )
    if pick.get("limit_fill_deadline_et"):
        print(f"  fill deadline: {pick.get('limit_fill_deadline_et')} ET")
else:
    print("#1 pick: none")
    skipped = td.get("skipped_not_tradable") or []
    for row in skipped[:3]:
        print(f"  skipped {row.get('ticker')}: {row.get('reason') or row.get('verdict')}")

try:
    ma = get("/api/trading-day/market-activity", timeout=15.0)
    print(
        f"Market activity: band={ma.get('band') or ma.get('label') or '—'} "
        f"score={ma.get('score') if ma.get('score') is not None else ma.get('ma_score', '—')} "
        f"allow_trade={ma.get('allow_trade')}"
    )
except Exception as e:
    print(f"market-activity: unavailable ({e})")
print()

# --- Ops health ---
try:
    ops = get("/api/ops/health")
except Exception as e:
    print(f"ops/health FAILED: {e}")
    ops = {}

failed = ops.get("failed") or []
print(
    f"Ops health: {'OK' if ops.get('ok') else 'NEEDS ATTENTION'}"
    + (f" — failed: {', '.join(failed)}" if failed else "")
)
checks = ops.get("checks") or []
if isinstance(checks, list):
    for c in checks:
        if not isinstance(c, dict):
            continue
        mark = "OK" if c.get("ok") else "FAIL"
        print(f"  [{mark}] {c.get('name')}: {c.get('detail') or ''}")

print()
print("Dashboard: http://127.0.0.1:8080")
print("Re-run:    ./scripts/today_status_mac.sh")
print("JSON dump: ./scripts/today_status_mac.sh --json")
PY
