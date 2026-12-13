"""Display-only dashboard readouts. Reads the ledger and cached settings.

Nothing in this module places an order, changes a threshold, or writes the
database. Callers that persist a rescore (the rescore script) use
``persist_honest_rescore`` explicitly. GET routes must not call it.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from investment_agent.account import get_setting, set_setting
from investment_agent.execution.go_live import assess_go_live
from investment_agent.execution.paper_ledger import ACCOUNT_GATE
from investment_agent.execution.paper_rescore import rescore_logged_fills
from investment_agent.execution.random_control import get_random_control_summary
from investment_agent.execution.scaling_policy import (
    SCALE_DOWN_SETTLED,
    SCALE_UP_SETTLED,
    decide_slots,
    load_previous_slots,
    slot_budgets,
)
from investment_agent.execution.settled_cash import settled_buy_allowed
from investment_agent.growth_projection import PAPER_HISTORY_START

HONEST_RESCORE_KEY = "paper_honest_rescore"
PAPER_WINDOW_SINCE = "2026-10-20"
STORED_PNL_NOTE = (
    "Stored paper P&L includes untrusted same-bar wins. "
    "Honest numbers drop a same-bar target unless 1-minute bars confirm it."
)
RESCORE_COMMAND = (
    "PYTHONPATH=src python3 scripts/rescore_paper_fills.py --db data/agent.db"
)
RANDOM_CONTROL_COMMAND = "PYTHONPATH=src python3 scripts/run_random_pick_control.py"


def persist_honest_rescore(conn: sqlite3.Connection, summary: dict[str, Any]) -> bool:
    """Save a compact rescore so the dashboard can show it without fetching bars.

    The rescore script calls this. A dashboard GET must not.
    An empty run does not overwrite a previous result.
    """
    stored_n = int((summary.get("stored") or {}).get("fills") or summary.get("fills_stored") or 0)
    rescored_n = int(summary.get("fills_rescored") or 0)
    if stored_n <= 0 and rescored_n <= 0:
        return False
    same_old = int(summary.get("same_bar_target_wins_stored") or 0)
    same_new = int(summary.get("same_bar_target_wins_new") or 0)
    compact = {
        "ok": True,
        "available": rescored_n > 0,
        "status": "rescored" if rescored_n > 0 else "not yet rescored",
        "account_name": summary.get("account_name") or ACCOUNT_GATE,
        "fills_stored": int(summary.get("fills_stored") or 0),
        "fills_rescored": rescored_n,
        "fills_missing_bars": int(summary.get("fills_missing_bars") or 0),
        "same_bar_target_wins_stored": same_old,
        "same_bar_target_wins_new": same_new,
        "voided_same_bar_wins": max(same_old - same_new, 0),
        "stored": summary.get("stored") or {},
        "honest": summary.get("honest") or {},
        "policy": summary.get("policy"),
        "note": STORED_PNL_NOTE,
    }
    set_setting(conn, HONEST_RESCORE_KEY, json.dumps(compact))
    return True


def _load_cached_rescore(conn: sqlite3.Connection) -> dict[str, Any] | None:
    raw = get_setting(conn, HONEST_RESCORE_KEY, "")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _cache_usable(cached: dict[str, Any] | None) -> bool:
    if not cached or not cached.get("available"):
        return False
    stored = cached.get("stored")
    honest = cached.get("honest")
    return isinstance(stored, dict) and isinstance(honest, dict)


def _format_rescore(payload: dict[str, Any], *, source: str) -> dict[str, Any]:
    same_old = int(payload.get("same_bar_target_wins_stored") or 0)
    same_new = int(payload.get("same_bar_target_wins_new") or 0)
    voided = payload.get("voided_same_bar_wins")
    if voided is None:
        voided = max(same_old - same_new, 0)
    available = bool(payload.get("available", int(payload.get("fills_rescored") or 0) > 0))
    status = payload.get("status") or ("rescored" if available else "not yet rescored")
    return {
        "ok": True,
        "available": available,
        "status": status if available else "not yet rescored",
        "source": source,
        "account_name": payload.get("account_name") or ACCOUNT_GATE,
        "stored": payload.get("stored") or {},
        "honest": payload.get("honest") if available else None,
        "voided_same_bar_wins": int(voided) if available else None,
        "same_bar_target_wins_stored": same_old,
        "same_bar_target_wins_new": same_new if available else None,
        "fills_stored": payload.get("fills_stored"),
        "fills_rescored": payload.get("fills_rescored"),
        "fills_missing_bars": payload.get("fills_missing_bars"),
        "note": STORED_PNL_NOTE,
        "command": RESCORE_COMMAND,
    }


def honest_vs_stored(conn: sqlite3.Connection) -> dict[str, Any]:
    """Stored vs honest paper results. No bar fetch and no database write.

    Uses the rescore the script saved, otherwise rescores from bars already
    stored on the session log. Without either, the honest side is
    ``not yet rescored``.
    """
    cached = _load_cached_rescore(conn)
    if _cache_usable(cached):
        return _format_rescore(cached, source="cached")

    live = rescore_logged_fills(conn, account_name=ACCOUNT_GATE, since=PAPER_WINDOW_SINCE)
    if int(live.get("fills_rescored") or 0) > 0:
        shaped = dict(live)
        shaped["available"] = True
        shaped["status"] = "rescored"
        return _format_rescore(shaped, source="stored_bars")

    stored = live.get("stored") or {"fills": 0, "wins": 0, "total_net_pnl": 0.0}
    return {
        "ok": True,
        "available": False,
        "status": "not yet rescored",
        "source": None,
        "account_name": ACCOUNT_GATE,
        "stored": stored,
        "honest": None,
        "voided_same_bar_wins": None,
        "same_bar_target_wins_stored": live.get("same_bar_target_wins_stored"),
        "same_bar_target_wins_new": None,
        "fills_stored": live.get("fills_stored"),
        "fills_rescored": 0,
        "fills_missing_bars": live.get("fills_missing_bars"),
        "note": STORED_PNL_NOTE,
        "command": RESCORE_COMMAND,
    }


def _pass_fail(ok: bool) -> str:
    return "PASS" if ok else "FAIL"


def _money(value: float | None, *, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"${float(value):,.{digits}f}"


def _rate(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:.1f}%"


def _fills_value(report: dict[str, Any], compared: dict[str, Any]) -> str:
    """Stored go-live count, with the honest fill count beside it."""
    fills = report.get("fills") or {}
    have = fills.get("have", 0)
    honest = compared.get("honest") if compared.get("available") else None
    if isinstance(honest, dict) and honest.get("fills") is not None:
        honest_bit = f"{honest.get('fills')} honest"
    else:
        honest_bit = "honest not yet rescored"
    return (
        f"{have} stored / {honest_bit} / {fills.get('minimum', 50)}"
        f" · {fills.get('toward_100', 0)} toward {fills.get('progress_target', 100)}"
    )


def go_live_checklist(conn: sqlite3.Connection) -> dict[str, Any]:
    """Each go-live criterion with its live value and PASS or FAIL.

    Reads ``assess_go_live``. Does not change the bar. The fill row shows the
    stored count the gate uses and the honest count when a rescore exists.
    """
    report = assess_go_live(conn, since=PAPER_WINDOW_SINCE)
    checks = report.get("checks") or {}
    pf = report.get("profit_factor")
    if report.get("profit_factor_infinite"):
        pf_text = "infinite"
    elif pf is None:
        pf_text = "—"
    else:
        pf_text = f"{float(pf):.2f}"
    p_value = report.get("random_control_p_value")
    p_text = "—" if p_value is None else f"{float(p_value):.2f}"
    slope = report.get("weekly_equity_slope")
    slope_text = "—" if slope is None else f"{float(slope):,.2f} / week"
    rows = [
        {
            "id": "fills_min_50",
            "label": "Fills vs 50 (toward 100)",
            "value": _fills_value(report, honest_vs_stored(conn)),
            "result": _pass_fail(bool(checks.get("fills_min_50"))),
        },
        {
            "id": "expectancy_lb_positive",
            "label": "90% CI lower bound on expectancy > 0",
            "value": _money(report.get("expectancy_lower_90"), digits=4),
            "result": _pass_fail(bool(checks.get("expectancy_lb_positive"))),
        },
        {
            "id": "win_rate_lb_above_breakeven",
            "label": "Win rate 90% lower bound vs break-even",
            "value": (
                f"{_rate(report.get('win_rate_lower_90'))} vs "
                f"{_rate(report.get('break_even_win_rate'))} break-even"
            ),
            "result": _pass_fail(bool(checks.get("win_rate_lb_above_breakeven"))),
        },
        {
            "id": "profit_factor",
            "label": "Profit factor ≥ 1.3",
            "value": pf_text,
            "result": _pass_fail(bool(checks.get("profit_factor"))),
        },
        {
            "id": "beats_random_p10",
            "label": "Beats random p < 0.10",
            "value": f"p={p_text}",
            "result": _pass_fail(bool(checks.get("beats_random_p10"))),
        },
        {
            "id": "drawdown",
            "label": "Drawdown ≤ 10%",
            "value": f"{float(report.get('drawdown_pct') or 0):.2f}%",
            "result": _pass_fail(bool(checks.get("drawdown"))),
        },
        {
            "id": "weekly_growth",
            "label": "Week-over-week principal",
            "value": slope_text,
            "result": _pass_fail(bool(checks.get("weekly_growth"))),
        },
        {
            "id": "ops_clean",
            "label": "Clean ops",
            "value": (
                f"{report.get('ops_dirty_sessions', 0)} unknown statuses · "
                f"kill switch {'ON' if report.get('kill_switch') else 'OFF'}"
            ),
            "result": _pass_fail(bool(checks.get("ops_clean"))),
        },
        {
            "id": "earliest_live_date",
            "label": "Date ≥ 2027-01-04",
            "value": f"{report.get('as_of')} (earliest {report.get('earliest_live_date')})",
            "result": _pass_fail(bool(checks.get("earliest_live_date"))),
        },
        {
            "id": "written_go",
            "label": "Bob's written go",
            "value": "on file" if report.get("written_go") else "not on file",
            "result": _pass_fail(bool(checks.get("written_go"))),
        },
    ]
    return {
        "ok": True,
        "paper_pass": bool(report.get("paper_pass")),
        "headline": report.get("headline"),
        "as_of": report.get("as_of"),
        "criteria": rows,
    }


def _rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    try:
        return list(conn.execute(sql, params).fetchall())
    except sqlite3.OperationalError:
        return []


def settled_cash_readout(
    conn: sqlite3.Connection,
    *,
    account_name: str = ACCOUNT_GATE,
) -> dict[str, Any]:
    """Settled vs unsettled cash, T+1 release dates, and the scaling state.

    Does not reserve cash, settle rows, or store the slot count.
    """
    balance_rows = _rows(
        conn,
        """
        SELECT settled_cash, unsettled_cash, equity
        FROM paper_balances WHERE account_name = ?
        """,
        (account_name,),
    )
    if balance_rows:
        settled = float(balance_rows[0]["settled_cash"])
        unsettled = float(balance_rows[0]["unsettled_cash"])
        equity = float(balance_rows[0]["equity"])
    else:
        settled = unsettled = equity = 0.0
    reserved_rows = _rows(
        conn,
        """
        SELECT COALESCE(SUM(amount), 0) AS n
        FROM paper_cash_reservations
        WHERE account_name = ? AND released_at IS NULL
        """,
        (account_name,),
    )
    reserved = float(reserved_rows[0]["n"]) if reserved_rows else 0.0
    deployable = round(max(settled - reserved, 0.0), 2)
    releases = [
        {
            "amount": round(float(row["amount"]), 2),
            "from_session_date_et": row["from_session_date_et"],
            "settle_on_et": row["settle_on_et"],
        }
        for row in _rows(
            conn,
            """
            SELECT amount, from_session_date_et, settle_on_et
            FROM paper_unsettled
            WHERE account_name = ? AND settled_at IS NULL
            ORDER BY settle_on_et
            """,
            (account_name,),
        )
    ]
    previous = load_previous_slots(conn)
    slots = decide_slots(settled, previous)
    budgets = slot_budgets(settled, slots)
    if deployable <= 0:
        trades = 0
    elif slots <= 1:
        trades = 1
    else:
        needed = sum(budgets)
        trades = 2 if deployable + 1e-9 >= needed else 1
    gate = settled_buy_allowed(settled=settled, reserved=reserved, order_cost=deployable or 0.01)
    return {
        "ok": True,
        "account_name": account_name,
        "settled_cash": round(settled, 2),
        "unsettled_cash": round(unsettled, 2),
        "equity": round(equity, 2),
        "reserved_cash": round(reserved, 2),
        "deployable_cash": deployable,
        "releases": releases,
        "trades_fundable": trades,
        "scaling": {
            "slots": slots,
            "previous_slots": previous,
            "label": "two positions" if slots >= 2 else "one position",
            "budgets": budgets,
            "scale_up_settled": SCALE_UP_SETTLED,
            "scale_down_settled": SCALE_DOWN_SETTLED,
            "note": (
                "Under $25,000 settled the book takes one position. "
                "At $25,000 or more it may take two, split 60/40. "
                "It drops back to one only after settled cash falls below $22,500. "
                "The second buy cannot use the first trade's same-day proceeds."
            ),
        },
        "note": (
            "Unsettled sale proceeds release on the next NYSE session (T+1). "
            "They cannot fund a trade until that date. "
            f"Settled cash can fund {trades} trade(s) today."
        ),
        "regulatory_note": gate["regulatory_note"],
    }


def random_control_strip(conn: sqlite3.Connection) -> dict[str, Any]:
    """Strategy vs the stored random-control summary. Does not rerun the bootstrap."""
    summary = get_random_control_summary(conn)
    if not summary:
        return {
            "ok": True,
            "available": False,
            "status": "not run yet",
            "command": RANDOM_CONTROL_COMMAND,
            "note": "No stored random-control summary yet.",
        }
    gate = summary.get("gate_book") or summary.get("top1") or {}
    ranks = summary.get("ranks_2_20") or summary.get("random") or {}
    universe = summary.get("liquid_universe") or {}
    return {
        "ok": True,
        "available": True,
        "status": "stored",
        "gate_expectancy": gate.get("expectancy") if gate.get("expectancy") is not None else gate.get("expectancy_per_fill"),
        "gate_fills": gate.get("fills"),
        "gate_total_net": gate.get("total_net_pnl"),
        "control_expectancy": ranks.get("expectancy"),
        "control_fills": ranks.get("fills"),
        "control_no_fills": ranks.get("no_fills"),
        "universe_expectancy": universe.get("expectancy"),
        "universe_p_value": summary.get("p_value_liquid_universe"),
        "p_value": summary.get("p_value"),
        "beats_random": summary.get("beats_random"),
        "draws": summary.get("draws"),
        "note": summary.get("note")
        or "Expectancy is filled trades only. No-fills are not entered as $0.",
        "command": RANDOM_CONTROL_COMMAND,
    }


def paper_end_2026(conn: sqlite3.Connection) -> dict[str, Any]:
    """2026 paper-year end on the stored basis and, when rescored, the honest basis.

    Begin stays the historical $5,000. Neither figure transfers to 2027 Begin.
    """
    compared = honest_vs_stored(conn)
    begin = float(PAPER_HISTORY_START)
    stored_net = float((compared.get("stored") or {}).get("total_net_pnl") or 0.0)
    stored_end = round(begin + stored_net, 2)
    honest_block = compared.get("honest") if compared.get("available") else None
    if isinstance(honest_block, dict) and honest_block.get("total_net_pnl") is not None:
        honest_net = float(honest_block["total_net_pnl"])
        honest_end = round(begin + honest_net, 2)
    else:
        honest_net = None
        honest_end = None
    return {
        "ok": True,
        "year": 2026,
        "begin": begin,
        "stored_net": round(stored_net, 2),
        "stored_end": stored_end,
        "honest_net": None if honest_net is None else round(honest_net, 2),
        "honest_end": honest_end,
        "honest_status": compared.get("status"),
        "available": bool(compared.get("available")),
        "note": (
            "2026 Remaining is the $5,000 paper begin plus trading P&L. "
            "It does not transfer to 2027 Begin, which stays $15,000."
        ),
    }
