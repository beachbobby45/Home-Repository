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
from investment_agent.execution.go_live import MIN_FILLS, assess_go_live
from investment_agent.execution.paper_ledger import (
    ACCOUNT_ALL,
    ACCOUNT_GATE,
    PAPER_STARTING_CASH,
    get_paper_balance,
    list_session_logs,
)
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


WALKFORWARD_REPORT_KEY = "paper_walkforward_report"
WALKFORWARD_COMMAND = (
    "PYTHONPATH=src python3 scripts/run_walkforward.py --since 2026-10-20"
)


def cap_limited_max_win(
    *,
    entry: float | None = None,
    stop: float | None = None,
    target: float | None = None,
    daily_goal: float | None = None,
) -> dict[str, Any]:
    """Dollar win the $50 stop-risk cap allows. Does not change the cap.

    At a 1.50% target and a 0.75% stop the reward is twice the risk, so the
    structural ceiling is $100 before whole-share rounding.
    """
    from investment_agent.strategy import (
        MAX_STOP_RISK_DOLLARS,
        STOP_PCT,
        TARGET_PCT,
        max_shares_for_stop_risk,
    )

    cap = float(MAX_STOP_RISK_DOLLARS)
    shares: int | None = None
    if entry is not None and float(entry) > 0:
        shares = max_shares_for_stop_risk(
            float(entry),
            stop=None if stop is None else float(stop),
        )
        sell = float(target) if target is not None else float(entry) * (1.0 + TARGET_PCT / 100.0)
        max_win = round(shares * max(sell - float(entry), 0.0), 2)
    else:
        max_win = round(cap * (TARGET_PCT / STOP_PCT), 2)
    goal = None if daily_goal is None else float(daily_goal)
    unreachable = goal is not None and max_win + 1e-9 < goal
    label = f"Max win ≈ ${max_win:,.2f} (stop-risk cap ${cap:.0f})"
    return {
        "shares_at_cap": shares,
        "max_win": max_win,
        "stop_risk_cap": cap,
        "daily_goal": goal,
        "goal_unreachable": unreachable,
        "label": label,
        "flag": (
            None
            if goal is None or not unreachable
            else f"${goal:,.2f} is unreachable under the cap."
        ),
    }


def persist_walkforward_report(conn: sqlite3.Connection, summary: dict[str, Any]) -> None:
    """Save a walk-forward summary. The review GET only reads it."""
    compact = {k: v for k, v in summary.items() if k != "rows"}
    compact["saved"] = True
    set_setting(conn, WALKFORWARD_REPORT_KEY, json.dumps(compact, default=str))


def walkforward_report(conn: sqlite3.Connection) -> dict[str, Any]:
    raw = get_setting(conn, WALKFORWARD_REPORT_KEY, "")
    if not raw:
        return {
            "ok": True,
            "available": False,
            "status": "not run yet",
            "command": WALKFORWARD_COMMAND,
            "note": "No walk-forward report is stored yet.",
        }
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        return {
            "ok": True,
            "available": False,
            "status": "not run yet",
            "command": WALKFORWARD_COMMAND,
            "note": "The stored walk-forward report could not be read.",
        }
    data["ok"] = True
    data["available"] = True
    data["status"] = "stored"
    data["command"] = WALKFORWARD_COMMAND
    return data


def _json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _rank_names(conn: sqlite3.Connection, day: str) -> list[str]:
    rows = _rows(
        conn,
        "SELECT ranked_json FROM rank_snapshots WHERE snapshot_date = ?",
        (day,),
    )
    if not rows:
        return []
    try:
        ranked = json.loads(rows[0]["ranked_json"])
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(ranked, list):
        return []
    names = []
    for item in ranked:
        if isinstance(item, dict) and item.get("ticker"):
            names.append(str(item["ticker"]).upper())
    return names


_GENERIC_PROPOSE = {
    "propose_failed",
    "no top pick available to propose",
    "no top pick",
    "waiting for morning prep / top pick",
}


def _generic_propose_detail(detail: str) -> bool:
    text = detail.strip().lower()
    if not text:
        return True
    if text in _GENERIC_PROPOSE:
        return True
    return text.startswith("waiting for morning")


def why_no_fill(conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
    """Display reason for an unfilled paper session. Does not rewrite the log."""
    from datetime import date

    from investment_agent.execution.market_calendar import is_trading_day

    scenario = str(row.get("scenario") or "")
    detail = str(row.get("detail") or "")
    status = str(row.get("status") or "")
    exit_reason = str(row.get("exit_reason") or "")
    day = str(row.get("session_date_et") or "")[:10]
    out = {
        "filled": bool(row.get("filled")),
        "stored_scenario": scenario or None,
        "stored_status": status or None,
        "stored_detail": detail or None,
        "why_no_fill": None,
        "why_no_fill_note": None,
    }
    if out["filled"]:
        return out
    try:
        closed = bool(day) and not is_trading_day(date.fromisoformat(day))
    except ValueError:
        closed = False
    if closed:
        out["why_no_fill"] = "market closed"
        out["why_no_fill_note"] = "Weekend or NYSE holiday. The session log was not changed."
        return out
    blob = " ".join([status, scenario, exit_reason, detail]).lower()
    if "propose_failed" in blob or "no top pick" in blob or scenario == "no_top_pick":
        names = _rank_names(conn, day)
        ticker = str(row.get("ticker") or "").upper()
        if ticker and ticker not in names:
            names = [ticker, *names]
        if not _generic_propose_detail(detail):
            # The log already has the Risk Engine rule, the R:R, or the gate.
            out["why_no_fill"] = detail.strip()
            if names:
                out["why_no_fill_note"] = (
                    f"Rank snapshot lists {', '.join(names[:3])}. "
                    "The session log was not rewritten."
                )
            return out
        note = None
        if names:
            said = detail or scenario or "propose_failed"
            note = (
                f"Log says {said}. Rank snapshot lists {', '.join(names[:3])}. "
                "The session log was not rewritten."
            )
        out["why_no_fill"] = "propose_failed"
        out["why_no_fill_note"] = note
        return out
    if "gate_blocked" in blob or status == "skipped_gate" or "allow_trade=false" in blob:
        out["why_no_fill"] = "gate blocked"
        out["why_no_fill_note"] = detail or None
        return out
    if any(token in blob for token in ("daily_loss_halt", "weekly_loss_halt", "skipped_halt", "risk reject")):
        out["why_no_fill"] = "risk reject"
        out["why_no_fill_note"] = detail or None
        return out
    if any(token in blob for token in ("no_fill_by_1130", "no_fill_opening_drive", "deadline")):
        out["why_no_fill"] = "deadline passed"
        out["why_no_fill_note"] = detail or None
        return out
    if "waiting_for_fill" in blob or "not touched" in blob or "not traded through" in blob:
        out["why_no_fill"] = "limit not reached"
        out["why_no_fill_note"] = detail or None
        return out
    out["why_no_fill"] = scenario or status or "—"
    out["why_no_fill_note"] = detail or None
    return out


def annotate_session_row(conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
    annotated = dict(row)
    annotated.update(why_no_fill(conn, row))
    return annotated


def _latest_eval_day(conn: sqlite3.Connection) -> str | None:
    for sql in (
        "SELECT session_date_et FROM market_activity_evaluations ORDER BY captured_at DESC LIMIT 1",
        "SELECT session_date_et FROM confirmation_evaluations ORDER BY captured_at DESC LIMIT 1",
        "SELECT session_date_et FROM armed_plans ORDER BY session_date_et DESC LIMIT 1",
    ):
        found = _rows(conn, sql)
        if found and found[0]["session_date_et"]:
            return str(found[0]["session_date_et"])[:10]
    return None


def top3_why(conn: sqlite3.Connection, *, session_date: str | None = None) -> dict[str, Any]:
    """Top-3 gates and the pick automation recorded. Stored rows only."""
    day = (session_date or _latest_eval_day(conn) or "")[:10]
    if not day:
        return {
            "ok": True,
            "available": False,
            "status": "no stored picks",
            "session_date_et": None,
            "rows": [],
            "selected": None,
            "all_day_blocked": False,
        }
    ma_rows = _rows(
        conn,
        """
        SELECT score, band, allow_trade, summary
        FROM market_activity_evaluations
        WHERE session_date_et = ?
        ORDER BY captured_at DESC LIMIT 1
        """,
        (day,),
    )
    market = None
    if ma_rows:
        market = {
            "score": int(ma_rows[0]["score"]),
            "band": ma_rows[0]["band"],
            "allow_trade": bool(ma_rows[0]["allow_trade"]),
            "summary": ma_rows[0]["summary"],
        }
    confirmations: dict[int, dict[str, Any]] = {}
    for row in _rows(
        conn,
        """
        SELECT ticker, rank, score, passes, blocked_by_day, summary, components_json, captured_at
        FROM confirmation_evaluations
        WHERE session_date_et = ?
        ORDER BY captured_at DESC
        """,
        (day,),
    ):
        rank = int(row["rank"])
        if rank not in confirmations:
            confirmations[rank] = {
                "ticker": str(row["ticker"]).upper(),
                "rank": rank,
                "confirmation_score": int(row["score"]),
                "confirmation_passes": bool(row["passes"]),
                "blocked_by_day": bool(row["blocked_by_day"]),
                "summary": row["summary"],
                "components": _json_obj(row["components_json"]),
            }
    proposals: dict[str, dict[str, Any]] = {}
    for row in _rows(
        conn,
        """
        SELECT ticker, opportunity_score, factor_scores_json
        FROM trade_proposals
        WHERE session_date_et = ?
        ORDER BY opportunity_score DESC
        """,
        (day,),
    ):
        ticker = str(row["ticker"]).upper()
        if ticker not in proposals:
            proposals[ticker] = {
                "opportunity_score": row["opportunity_score"],
                "factor_scores": _json_obj(row["factor_scores_json"]),
            }
    plan_row = _rows(
        conn,
        """
        SELECT notes, payload_json, allow_trade, ma_score, status
        FROM armed_plans
        WHERE session_date_et = ?
        ORDER BY updated_at DESC LIMIT 1
        """,
        (day,),
    )
    selection = None
    notes = None
    if plan_row:
        payload = _json_obj(plan_row[0]["payload_json"])
        selection = payload.get("selection_audit") if isinstance(payload.get("selection_audit"), dict) else None
        notes = plan_row[0]["notes"] or (selection or {}).get("reason")
    scored = {}
    if selection:
        for item in selection.get("scored") or []:
            if isinstance(item, dict) and item.get("ticker"):
                scored[str(item["ticker"]).upper()] = item
    if confirmations:
        ranks = sorted(confirmations)[:3]
    else:
        ranks = scored_rank(scored)[:3]
    day_blocked = bool(market and not market["allow_trade"])
    rows_out = []
    for rank in ranks:
        conf = confirmations.get(rank) or {}
        ticker = conf.get("ticker") or _ticker_at_rank(scored, rank)
        opp = proposals.get(ticker or "") or {}
        score_row = scored.get(ticker or "") or {}
        blocked = bool(conf.get("blocked_by_day")) or day_blocked
        ma_pass = None if market is None else bool(market["allow_trade"]) and not blocked
        conf_pass = None if "confirmation_passes" not in conf else bool(conf["confirmation_passes"]) and not blocked
        rows_out.append(
            {
                "rank": rank,
                "ticker": ticker,
                "opportunity_score": opp.get("opportunity_score"),
                "factor_scores": opp.get("factor_scores") or None,
                "best_tradable_score": score_row.get("composite"),
                "gates": {
                    "market_activity": {
                        "result": "—" if ma_pass is None else ("PASS" if ma_pass else "FAIL"),
                        "detail": None if market is None else f"Market Activity {market['score']}",
                    },
                    "confirmation": {
                        "result": "—" if conf_pass is None else ("PASS" if conf_pass else "FAIL"),
                        "detail": (
                            None
                            if conf.get("confirmation_score") is None
                            else f"score {conf.get('confirmation_score')}"
                        ),
                    },
                    "tradability": {
                        "result": "FAIL" if blocked else "—",
                        "detail": "day blocked" if blocked else "not stored on this snapshot",
                    },
                    "risk": {
                        "result": "—",
                        "detail": "not stored on this snapshot",
                    },
                },
                "blocked_by_day": blocked,
            }
        )
    named = [row for row in rows_out if row.get("ticker")]
    all_blocked = bool(named) and all(row["blocked_by_day"] for row in named) and day_blocked
    winner = (selection or {}).get("winner") if selection else None
    selected_ticker = None
    if isinstance(winner, dict) and winner.get("ticker") and not all_blocked:
        selected_ticker = str(winner["ticker"]).upper()
    why = notes
    if all_blocked and market:
        tickers = ", ".join(row["ticker"] for row in named if row.get("ticker"))
        why = (
            f"All three are day-blocked ({tickers}). "
            f"Market Activity {market['score']} does not allow a trade."
        )
        selected_ticker = None
    return {
        "ok": True,
        "available": bool(named or market or notes),
        "status": "day blocked" if all_blocked else ("stored" if named or notes else "no stored picks"),
        "session_date_et": day,
        "market_activity": market,
        "all_day_blocked": all_blocked,
        "selected_ticker": selected_ticker,
        "why": why,
        "rows": rows_out,
    }


def scored_rank(scored: dict[str, dict[str, Any]]) -> list[int]:
    ranks = []
    for item in scored.values():
        try:
            ranks.append(int(item.get("rank") or 0))
        except (TypeError, ValueError):
            continue
    return sorted(rank for rank in ranks if rank > 0)


MA_ATTRIBUTION_SPLIT = 50


def _attribution_bucket(rows: list[dict[str, Any]]) -> dict[str, Any]:
    signals = [row for row in rows if str(row.get("ticker") or "").strip()]
    trades = []
    for row in signals:
        if not row.get("filled") or row.get("net_pnl") is None:
            continue
        try:
            net = float(row["net_pnl"])
        except (TypeError, ValueError):
            continue
        trades.append(net)
    wins = [net for net in trades if net > 0]
    count = len(trades)
    return {
        "signals": len(signals),
        "count": count,
        "wins": len(wins),
        "win_rate": None if count == 0 else round(len(wins) / count, 4),
        "net_pnl": round(sum(trades), 2) if trades else 0.0,
        "expectancy": None if count == 0 else round(sum(trades) / count, 2),
    }


def market_activity_attribution(conn: sqlite3.Connection) -> dict[str, Any]:
    """Paper gate-book results split at MA 50. Read-only.

    A signal is a session row that named a ticker. A trade is a filled signal
    with a net P&L. Win rate and expectancy use filled trades.
    """
    rows = _rows(
        conn,
        """
        SELECT ticker, ma_score, filled, net_pnl, account_name
        FROM paper_session_logs
        WHERE account_name = ?
          AND ma_score IS NOT NULL
        """,
        (ACCOUNT_GATE,),
    )
    below: list[dict[str, Any]] = []
    at_or_above: list[dict[str, Any]] = []
    for row in rows:
        try:
            score = float(row["ma_score"])
        except (TypeError, ValueError):
            continue
        item = {
            "ticker": row["ticker"],
            "filled": bool(row["filled"]),
            "net_pnl": row["net_pnl"],
        }
        if score < MA_ATTRIBUTION_SPLIT:
            below.append(item)
        else:
            at_or_above.append(item)
    return {
        "ok": True,
        "account_name": ACCOUNT_GATE,
        "split": MA_ATTRIBUTION_SPLIT,
        "below_50": _attribution_bucket(below),
        "at_or_above_50": _attribution_bucket(at_or_above),
        "note": (
            "Filled paper trades on the gate book, split by the Market Activity "
            "score stored on the session. MA below 50 versus MA at or above 50."
        ),
    }


FALLING_KNIFE_LABEL = "Skipped falling knife"
FALLING_KNIFE_TOOLTIP = (
    "The pullback-from-above guard protected the $50 stop-risk cap "
    "by skipping a fill that opened below the limit buy."
)
_FALLING_KNIFE_DETAIL = "opened at or below the limit"
REVIEW_FILL_BAR = MIN_FILLS
_REVIEW_BOOKS = (
    (ACCOUNT_GATE, "Gate Approved"),
    (ACCOUNT_ALL, "All Signals"),
    ("e4_trend_shadow", "Green Breather (E4)"),
)


def _esc(text: object) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _dollars(amount: float) -> str:
    return f"${abs(float(amount)):,.2f}"


def _signed_money(amount: float) -> str:
    value = float(amount)
    if value > 0:
        return f"+{_dollars(value)}"
    if value < 0:
        return f"−{_dollars(value)}"
    return _dollars(0.0)


def _payload_dict(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def session_skipped_falling_knife(row: dict[str, Any] | None) -> bool:
    """True when a stored session skipped a bar that opened at or below the limit."""
    if not row:
        return False
    flag = _payload_dict(row.get("payload_json")).get("skipped_falling_knife")
    if flag is True or flag == 1:
        return True
    return _FALLING_KNIFE_DETAIL in str(row.get("detail") or "")


def falling_knife_status(conn: sqlite3.Connection) -> dict[str, Any]:
    """Ops pill for the latest gate or all-signals session. Read-only."""
    inactive = {
        "active": False,
        "label": FALLING_KNIFE_LABEL,
        "tooltip": FALLING_KNIFE_TOOLTIP,
        "detail": "",
        "accounts": [],
        "session_date_et": None,
    }
    rows: list[dict[str, Any]] = []
    for name in (ACCOUNT_GATE, ACCOUNT_ALL):
        found = list_session_logs(conn, account_name=name, limit=1)
        if found:
            rows.append(found[0])
    if not rows:
        return inactive
    latest = max(str(row.get("session_date_et") or "")[:10] for row in rows)
    hits = [
        row
        for row in rows
        if str(row.get("session_date_et") or "")[:10] == latest
        and session_skipped_falling_knife(row)
    ]
    inactive["session_date_et"] = latest or None
    if not hits:
        return inactive
    accounts = [str(row.get("account_name") or "") for row in hits]
    tickers: list[str] = []
    for row in hits:
        ticker = str(row.get("ticker") or "").upper()
        if ticker and ticker not in tickers:
            tickers.append(ticker)
    detail = FALLING_KNIFE_TOOLTIP
    if tickers:
        detail = f"{FALLING_KNIFE_TOOLTIP} {', '.join(tickers)}."
    return {
        "active": True,
        "label": FALLING_KNIFE_LABEL,
        "tooltip": FALLING_KNIFE_TOOLTIP,
        "detail": detail,
        "accounts": accounts,
        "session_date_et": latest or None,
    }


def _is_counted_fill(row: dict[str, Any]) -> bool:
    return bool(row.get("filled")) and row.get("net_pnl") is not None


def _path_drawdown(starting: float, nets: list[float]) -> tuple[float | None, float | None]:
    if not nets:
        return None, None
    equity = float(starting)
    peak = equity
    worst_dollars = 0.0
    worst_pct = 0.0
    for net in nets:
        equity += float(net)
        if equity > peak:
            peak = equity
        drop = peak - equity
        if drop > worst_dollars:
            worst_dollars = drop
            worst_pct = (drop / peak * 100.0) if peak > 0 else 0.0
    return round(worst_pct, 2), round(worst_dollars, 2)


def _drawdown_from_curve(
    starting: float, curve: list[dict[str, Any]]
) -> tuple[float | None, float | None]:
    points = [point for point in curve if point.get("label") != "start"]
    if not points:
        return None, None
    peak = float(starting)
    worst_dollars = 0.0
    worst_pct = 0.0
    for point in points:
        equity = float(point["equity"])
        if equity > peak:
            peak = equity
        drop = peak - equity
        if drop > worst_dollars:
            worst_dollars = drop
            worst_pct = (drop / peak * 100.0) if peak > 0 else 0.0
    return round(worst_pct, 2), round(worst_dollars, 2)


def _starting_cash(conn: sqlite3.Connection, account_name: str, default: float) -> float:
    row = conn.execute(
        "SELECT starting_cash FROM paper_accounts WHERE name = ?",
        (account_name,),
    ).fetchone()
    if row is None or row["starting_cash"] is None:
        return float(default)
    return float(row["starting_cash"])


def _book_card(
    *,
    account: str,
    title: str,
    starting: float,
    equity: float,
    fills: int,
    win_rate: float | None,
    drawdown_pct: float | None,
    drawdown_dollars: float | None,
) -> dict[str, Any]:
    net = round(float(equity) - float(starting), 2)
    if net > 0:
        pnl_class = "up"
    elif net < 0:
        pnl_class = "down"
    else:
        pnl_class = "flat"
    if fills <= 0 or win_rate is None:
        win_text = "—"
        win_rate_out = None
    else:
        win_rate_out = round(float(win_rate), 4)
        win_text = f"{win_rate_out * 100:.1f}%"
    if fills <= 0 or drawdown_pct is None or drawdown_dollars is None:
        drawdown_text = "—"
        drawdown_pct_out = None
        drawdown_dollars_out = None
    else:
        drawdown_pct_out = round(float(drawdown_pct), 2)
        drawdown_dollars_out = round(float(drawdown_dollars), 2)
        dollar = (
            _dollars(0.0)
            if drawdown_dollars_out == 0
            else f"−{_dollars(drawdown_dollars_out)}"
        )
        drawdown_text = f"{drawdown_pct_out:.2f}% · {dollar}"
    return {
        "account": account,
        "title": title,
        "starting_cash": round(float(starting), 2),
        "equity": round(float(equity), 2),
        "net_pnl": net,
        "fills": int(fills),
        "fill_target": REVIEW_FILL_BAR,
        "win_rate": win_rate_out,
        "max_drawdown_pct": drawdown_pct_out,
        "max_drawdown_dollars": drawdown_dollars_out,
        "balance_text": _dollars(equity),
        "net_pnl_text": _signed_money(net),
        "fills_text": f"{int(fills)} / {REVIEW_FILL_BAR} fills",
        "win_rate_text": win_text,
        "drawdown_text": drawdown_text,
        "pnl_class": pnl_class,
    }


def _ledger_book(conn: sqlite3.Connection, account: str, title: str) -> dict[str, Any]:
    try:
        equity = float(get_paper_balance(conn, account)["equity"])
    except Exception:
        equity = float(PAPER_STARTING_CASH)
    starting = _starting_cash(conn, account, PAPER_STARTING_CASH)
    logs = list_session_logs(conn, account_name=account, limit=500)
    fills = [row for row in logs if _is_counted_fill(row)]
    fills.sort(key=lambda row: str(row.get("session_date_et") or ""))
    nets = [float(row["net_pnl"]) for row in fills]
    wins = sum(1 for net in nets if net > 0)
    win_rate = None if not nets else wins / len(nets)
    drawdown_pct, drawdown_dollars = _path_drawdown(starting, nets)
    return _book_card(
        account=account,
        title=title,
        starting=starting,
        equity=equity,
        fills=len(fills),
        win_rate=win_rate,
        drawdown_pct=drawdown_pct,
        drawdown_dollars=drawdown_dollars,
    )


def _e4_book(conn: sqlite3.Connection) -> dict[str, Any]:
    from investment_agent.e4_trend_shadow import E4_STARTING_CASH, e4_report

    starting = float(E4_STARTING_CASH)
    try:
        report = e4_report(conn)
    except Exception:
        report = {}
    balance = report.get("balance") if isinstance(report.get("balance"), dict) else None
    if balance is not None and balance.get("equity") is not None:
        equity = float(balance["equity"])
    else:
        equity = float(report.get("equity") or starting)
    stored_start = report.get("starting_equity")
    if stored_start is not None:
        starting = float(stored_start)
    fills = int(report.get("trades") or 0)
    win_rate = None if fills <= 0 else report.get("win_rate")
    if fills <= 0:
        drawdown_pct, drawdown_dollars = None, None
    else:
        drawdown_pct, drawdown_dollars = _drawdown_from_curve(
            starting, list(report.get("curve") or [])
        )
    return _book_card(
        account="e4_trend_shadow",
        title="Green Breather (E4)",
        starting=starting,
        equity=equity,
        fills=fills,
        win_rate=None if win_rate is None else float(win_rate),
        drawdown_pct=drawdown_pct,
        drawdown_dollars=drawdown_dollars,
    )


def review_book_scoreboard(conn: sqlite3.Connection) -> dict[str, Any]:
    """Three-book glance for the Review tab. Reads the ledgers. Does not trade."""
    books = [
        _ledger_book(conn, account, title)
        for account, title in _REVIEW_BOOKS
        if account != "e4_trend_shadow"
    ]
    books.append(_e4_book(conn))
    return {
        "ok": True,
        "paper_only": True,
        "execution_live": 0,
        "starting_cash": PAPER_STARTING_CASH,
        "fill_target": REVIEW_FILL_BAR,
        "books": books,
    }


def render_review_scoreboard_html(payload: dict[str, Any]) -> str:
    """Dark-theme card strip. Numbers come from ``review_book_scoreboard``."""
    cards: list[str] = []
    for book in payload.get("books") or []:
        cards.append(
            "<article class=\"scoreboard-card\" data-book=\"{account}\">"
            "<h3 class=\"scoreboard-title\">{title}</h3>"
            "<p class=\"scoreboard-balance\">{balance}"
            "<span class=\"scoreboard-pnl {pnl_class}\">{net}</span></p>"
            "<p class=\"scoreboard-line\"><span>Fills</span><strong>{fills}</strong></p>"
            "<p class=\"scoreboard-line\"><span>Win rate</span><strong>{win}</strong></p>"
            "<p class=\"scoreboard-line\"><span>Worst drawdown</span><strong>{dd}</strong></p>"
            "</article>".format(
                account=_esc(book.get("account") or ""),
                title=_esc(book.get("title") or ""),
                balance=_esc(book.get("balance_text") or "—"),
                pnl_class=_esc(book.get("pnl_class") or "flat"),
                net=_esc(book.get("net_pnl_text") or "—"),
                fills=_esc(book.get("fills_text") or "—"),
                win=_esc(book.get("win_rate_text") or "—"),
                dd=_esc(book.get("drawdown_text") or "—"),
            )
        )
    return "".join(cards)


def _ticker_at_rank(scored: dict[str, dict[str, Any]], rank: int) -> str | None:
    for ticker, item in scored.items():
        try:
            if int(item.get("rank") or 0) == rank:
                return ticker
        except (TypeError, ValueError):
            continue
    return None
