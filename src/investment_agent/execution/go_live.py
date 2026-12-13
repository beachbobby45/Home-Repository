"""Stricter paper → live bar. Thresholds inside the strategy are not changed here.

Bob's bar (Dec 2026):

- at least 50 filled trades, with progress shown toward 100
- 90% one-sided lower bound on expectancy above 0
- 90% Wilson lower bound on win rate above the break-even rate implied by
  the actual average win and average loss (about 33.3% when winners are 2× losers)
- profit factor at least 1.3
- gate book beats the rebuilt random control at p < 0.10
- max drawdown on the equity path at most 10%
- week-ending principal has a positive slope
- ops statuses stay on the known list and the kill switch is off
- calendar date on or after 2027-01-04
- Bob's written go stored in app setting ``bob_written_go``
"""

from __future__ import annotations

import math
import sqlite3
from datetime import date, datetime
from typing import Any

from investment_agent.account import get_setting
from investment_agent.execution.paper_ledger import ACCOUNT_GATE, list_session_logs
from investment_agent.risk_engine import is_kill_switch_active

EARLIEST_LIVE_DATE = date(2027, 1, 4)
MIN_FILLS = 50
FILL_PROGRESS_TARGET = 100
MIN_PROFIT_FACTOR = 1.3
MAX_DRAWDOWN_PCT = 10.0
MAX_CONTROL_P_VALUE = 0.10
# One-sided 90% normal critical value.
Z_90 = 1.2815515655446004
WRITTEN_GO_KEY = "bob_written_go"
OPS_STATUSES = frozenset(
    {
        "complete",
        "skipped_gate",
        "skipped_cash",
        "skipped_cap",
        "skipped_halt",
        "no_signal",
        "in_progress",
        "waiting_signal",
    }
)


def _stdev(values: list[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    return math.sqrt(sum((value - mean) ** 2 for value in values) / (n - 1))


def expectancy_lower_bound(nets: list[float]) -> float | None:
    """One-sided 90% lower bound on the mean, normal approximation."""
    n = len(nets)
    if n < 2:
        return None
    mean = sum(nets) / n
    return mean - Z_90 * _stdev(nets) / math.sqrt(n)


def wilson_lower(wins: int, n: int, z: float = Z_90) -> float | None:
    if n <= 0:
        return None
    p = wins / n
    denom = 1.0 + z * z / n
    center = p + z * z / (2.0 * n)
    margin = z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n))
    return (center - margin) / denom


def break_even_win_rate(nets: list[float]) -> float | None:
    wins = [net for net in nets if net > 0]
    losses = [abs(net) for net in nets if net < 0]
    if not wins or not losses:
        return None
    avg_win = sum(wins) / len(wins)
    avg_loss = sum(losses) / len(losses)
    if avg_win + avg_loss <= 0:
        return None
    return avg_loss / (avg_win + avg_loss)


def profit_factor(nets: list[float]) -> float | None:
    wins = sum(net for net in nets if net > 0)
    losses = abs(sum(net for net in nets if net < 0))
    if losses == 0:
        return None if wins <= 0 else math.inf
    return wins / losses


def path_drawdown_pct(starting: float, nets_in_order: list[float]) -> float:
    equity = float(starting)
    peak = equity
    worst = 0.0
    for net in nets_in_order:
        equity += float(net)
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / peak * 100.0)
    return worst


def weekly_growth_slope(starting: float, dated_nets: list[tuple[str, float]]) -> float | None:
    """OLS slope of week-ending equity. None when fewer than two weeks exist."""
    if not dated_nets:
        return None
    equity = float(starting)
    week_end: dict[str, float] = {}
    for day, net in sorted(dated_nets):
        equity += float(net)
        week = datetime.fromisoformat(day[:10]).isocalendar()
        week_end[f"{week.year}-{week.week:02d}"] = equity
    points = list(week_end.values())
    if len(points) < 2:
        return None
    xs = list(range(len(points)))
    x_mean = sum(xs) / len(xs)
    y_mean = sum(points) / len(points)
    denom = sum((x - x_mean) ** 2 for x in xs)
    if denom == 0:
        return 0.0
    numer = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, points))
    return numer / denom


def assess_go_live(
    conn: sqlite3.Connection,
    *,
    since: str = "2026-10-20",
    until: str | None = None,
    as_of: date | None = None,
    starting_cash: float | None = None,
) -> dict[str, Any]:
    """Return each go-live check and whether the whole bar passes."""
    today = as_of or date.today()
    until_s = (until or today.isoformat())[:10]
    logs = [
        row
        for row in list_session_logs(conn, account_name=ACCOUNT_GATE, since=since, limit=500)
        if str(row.get("session_date_et") or "") <= until_s
    ]
    fills = [row for row in logs if row.get("filled") and row.get("net_pnl") is not None]
    fills.sort(key=lambda row: str(row.get("session_date_et") or ""))
    nets = [float(row["net_pnl"]) for row in fills]
    dated = [(str(row["session_date_et"]), float(row["net_pnl"])) for row in fills]
    wins = sum(1 for net in nets if net > 0)
    n = len(nets)
    exp_lb = expectancy_lower_bound(nets)
    be = break_even_win_rate(nets)
    wr_lb = wilson_lower(wins, n)
    pf = profit_factor(nets)
    if starting_cash is None:
        row = conn.execute(
            "SELECT starting_cash FROM paper_accounts WHERE name = ?",
            (ACCOUNT_GATE,),
        ).fetchone()
        starting_cash = float(row["starting_cash"]) if row else 15_000.0
    dd = path_drawdown_pct(starting_cash, nets)
    slope = weekly_growth_slope(starting_cash, dated)

    from investment_agent.execution.random_control import get_random_control_summary

    control = get_random_control_summary(conn) or {}
    p_value = control.get("p_value")
    try:
        p_value_f = None if p_value is None else float(p_value)
    except (TypeError, ValueError):
        p_value_f = None
    control_ok = (
        p_value_f is not None
        and p_value_f < MAX_CONTROL_P_VALUE
        and control.get("beats_random") is True
    )
    written = get_setting(conn, WRITTEN_GO_KEY, "").strip()
    dirty = [row for row in logs if (row.get("status") or "") not in OPS_STATUSES]
    kill = is_kill_switch_active(conn)

    checks = {
        "fills_min_50": n >= MIN_FILLS,
        "expectancy_lb_positive": exp_lb is not None and exp_lb > 0,
        "win_rate_lb_above_breakeven": wr_lb is not None and be is not None and wr_lb > be,
        "profit_factor": pf is not None and pf >= MIN_PROFIT_FACTOR,
        "beats_random_p10": control_ok,
        "drawdown": dd <= MAX_DRAWDOWN_PCT,
        "weekly_growth": slope is not None and slope > 0,
        "ops_clean": not dirty and not kill,
        "earliest_live_date": today >= EARLIEST_LIVE_DATE,
        "written_go": bool(written),
    }
    blocking = [name for name, ok in checks.items() if not ok]
    return {
        "paper_pass": not blocking,
        "blocking": blocking,
        "checks": checks,
        "fills": {
            "have": n,
            "minimum": MIN_FILLS,
            "progress_target": FILL_PROGRESS_TARGET,
            "toward_100": min(n, FILL_PROGRESS_TARGET),
        },
        "expectancy_per_fill": (sum(nets) / n) if n else None,
        "expectancy_lower_90": None if exp_lb is None else round(exp_lb, 4),
        "win_rate": (wins / n) if n else None,
        "win_rate_lower_90": None if wr_lb is None else round(wr_lb, 4),
        "break_even_win_rate": None if be is None else round(be, 4),
        "profit_factor": None if pf is None or math.isinf(pf) else round(pf, 4),
        "profit_factor_infinite": bool(pf is not None and math.isinf(pf)),
        "drawdown_pct": round(dd, 2),
        "weekly_equity_slope": None if slope is None else round(slope, 4),
        "random_control_p_value": p_value_f,
        "earliest_live_date": EARLIEST_LIVE_DATE.isoformat(),
        "as_of": today.isoformat(),
        "written_go": bool(written),
        "ops_dirty_sessions": len(dirty),
        "kill_switch": kill,
        "headline": "PASS" if not blocking else f"Not yet · {blocking[0].replace('_', ' ')}",
    }
