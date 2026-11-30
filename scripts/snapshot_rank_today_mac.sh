#!/bin/bash
# Freeze today's top-20 rank snapshot (fixes ops "rank_snapshot_today" FAIL).
# Usage: ./scripts/snapshot_rank_today_mac.sh

set -euo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT="$(cd "$PWD" && pwd)"
# shellcheck disable=SC1091
source "$ROOT/scripts/_resolve_python_env.sh" 2>/dev/null || true
PY="${PY:-$ROOT/.venv/bin/python3}"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONNOUSERSITE=1

"$PY" - <<'PY'
import json
from investment_agent.close_report import save_rank_snapshot
from investment_agent.db import connect, init_db
from investment_agent.period_screener import build_ranked_candidates
from investment_agent.trading_day import today_et_str

conn = connect(init_db())
day = today_et_str()
ranked = build_ranked_candidates(
    conn, period_days=14, require_opportunity_floor=True
).get("ranked", [])[:20]
save_rank_snapshot(conn, day, ranked)
conn.commit()
print(json.dumps({
    "ok": True,
    "snapshot_date": day,
    "count": len(ranked),
    "top3": [r.get("ticker") for r in ranked[:3]],
}, indent=2))
conn.close()
PY
