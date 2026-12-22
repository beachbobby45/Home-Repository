"""Run one paper session tick: settle cash, propose/arm, dual-arm 5m sim, log."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from investment_agent.account import get_day_gate_mode
from investment_agent.backtest import _group_bars_by_date
from investment_agent.execution.market_calendar import is_trading_day, next_trading_day
from investment_agent.execution.armed_plan import (
    AllocationMode,
    ArmedPlan,
    PlanStatus,
    get_armed_plan_for_session,
    set_armed_plan_status,
)
from investment_agent.execution.ops_audit import (
    LEDGER_SOURCE_PAPER,
    get_ledger_source,
    log_paper_day_complete,
    set_ledger_source,
)
from investment_agent.execution.paper_ledger import (
    ACCOUNT_ALL,
    ACCOUNT_GATE,
    PAPER_ACCOUNTS,
    PAPER_STARTING_CASH,
    apply_round_trip,
    ensure_paper_accounts,
    ensure_paper_schema,
    get_paper_balance,
    get_session_log,
    list_session_logs,
    paper_scoreboard,
    settle_due_cash,
    upsert_session_log,
)
from investment_agent.execution.paper_shadow import (
    merge_closeout_payload,
    candidates_from_selection,
    closeout_unfilled,
    finalize_stuck_shadow_ranks,
    ledger_fingerprint,
    record_shadow_session,
    session_entry_window_closed,
    shadow_rank_report,
    stored_trade_levels,
)
from investment_agent.execution.paper_sim import (
    ENTRY_TYPE_OPENING_DRIVE,
    ENTRY_TYPE_STANDARD,
    resolve_fill_mode,
    simulate_round_trip_5m,
)
from investment_agent.execution.pdt_guard import can_open_day_trade, record_day_trade
from investment_agent.execution.propose import get_allocation_mode, propose_armed_plan
from investment_agent.finance import DEFAULT_BUY_FEE, DEFAULT_SELL_FEE
from investment_agent.notify import notify_paper_buy, notify_paper_sell
from investment_agent.providers.yfinance_bars import get_intraday_bars
from investment_agent.pullback_entry import LIMIT_FILL_DEADLINE
from investment_agent.execution.settled_cash import (
    deployable_cash,
    release_reservation,
    reserve_pending_buy,
)
from investment_agent.risk_engine import (
    RISK_DAILY_LOSS_LIMIT_PCT,
    RISK_WEEKLY_LOSS_LIMIT_PCT,
    is_kill_switch_active,
)
from investment_agent.strategy import MAX_STOP_RISK_DOLLARS, max_shares_for_stop_risk
from investment_agent.trading_day import today_et_str

ET = ZoneInfo("America/New_York")

# Terminal day outcomes (do not reopen).
_FINAL_STATUSES = frozenset(
    {"complete", "skipped_gate", "skipped_cap", "skipped_cash", "no_signal"}
)
# Soft holding state while morning prep / ranks are still catching up.
_WAITING_SIGNAL = "waiting_signal"
_PROPOSE_FAILED = "propose_failed"
_NO_5M_BARS = "no_5m_bars"
_WAITING_FOR_BARS = "waiting_for_bars"


def _before_fill_deadline(as_of_et: datetime | None) -> bool:
    now = as_of_et or datetime.now(ET)
    if now.tzinfo is None:
        now = now.replace(tzinfo=ET)
    else:
        now = now.astimezone(ET)
    return now.timetz().replace(tzinfo=None) <= LIMIT_FILL_DEADLINE


def _is_retryable_no_signal(existing: dict[str, Any] | None) -> bool:
    """True when an early propose miss should be retried after prep catches up."""
    if not existing:
        return False
    status = existing.get("status")
    if status == _WAITING_SIGNAL:
        return True
    if status != "no_signal":
        return False
    scenario = (existing.get("scenario") or "").strip()
    detail = (existing.get("detail") or "").lower()
    return scenario in {_PROPOSE_FAILED, "no_top_pick"} or "no top pick" in detail


def _is_retryable_empty_bars(existing: dict[str, Any] | None) -> bool:
    """True when a premature no-bars finalize should reopen before the fill deadline."""
    if not existing:
        return False
    scenario = (existing.get("scenario") or "").strip()
    detail = (existing.get("detail") or "").lower()
    if scenario in {_NO_5M_BARS, _WAITING_FOR_BARS}:
        return True
    return "no 5m bars" in detail


def _is_retryable_gate_blocked(existing: dict[str, Any] | None) -> bool:
    """True when an early day-gate NO should be re-checked (not 'day over')."""
    if not existing:
        return False
    if (existing.get("status") or "").strip() != "skipped_gate":
        return False
    if existing.get("filled"):
        return False
    scenario = (existing.get("scenario") or "").strip()
    detail = (existing.get("detail") or "").lower()
    return scenario == "gate_blocked" or "allow_trade=false" in detail


def _session_already_final(
    existing: dict[str, Any] | None,
    *,
    signal_ok: bool,
    as_of_et: datetime | None,
    force_complete: bool,
) -> bool:
    """Block re-entry only for true finals — not premature no_signal / no_bars / gate NO."""
    if not existing:
        return False
    status = existing.get("status")
    if status == _WAITING_SIGNAL:
        return False
    if status not in _FINAL_STATUSES:
        return False
    # Early propose failures must not lock the day before fill deadline when a pick appears later.
    if (
        _is_retryable_no_signal(existing)
        and signal_ok
        and (force_complete or _before_fill_deadline(as_of_et))
    ):
        return False
    # Overnight / empty Yahoo feed must not burn an unlocked gate day.
    if (
        _is_retryable_empty_bars(existing)
        and signal_ok
        and not force_complete
        and _before_fill_deadline(as_of_et)
    ):
        return False
    # Early MA/day-gate NO is "not yet" until 12:30 ET — re-evaluate each worker tick
    # when a tradeable pick exists (may still rewrite skipped_gate if still blocked).
    if (
        _is_retryable_gate_blocked(existing)
        and signal_ok
        and not force_complete
        and _before_fill_deadline(as_of_et)
    ):
        return False
    return True


def _resize_shares_for_cash(
    deploy_target: float,
    limit_buy: float,
    settled: float,
    *,
    stop: float | None = None,
    max_stop_risk_dollars: float = MAX_STOP_RISK_DOLLARS,
) -> tuple[int, float]:
    """Shares affordable from settled cash after buy fee, capped at max stop-risk $."""
    budget = min(deploy_target, settled) - DEFAULT_BUY_FEE
    if budget <= 0 or limit_buy <= 0:
        return 0, 0.0
    shares = int(budget / limit_buy)
    risk_cap = max_shares_for_stop_risk(
        limit_buy,
        stop=stop,
        max_risk_dollars=max_stop_risk_dollars,
    )
    if risk_cap >= 0:
        shares = min(shares, risk_cap)
    deploy = shares * limit_buy + DEFAULT_BUY_FEE if shares else 0.0
    return shares, deploy


def _should_preserve_on_propose_fail(existing: dict[str, Any] | None) -> bool:
    """Keep skipped_gate / in-progress ticker rows when a later re-propose is empty."""
    if not existing:
        return False
    status = (existing.get("status") or "").strip()
    ticker = (existing.get("ticker") or "").strip()
    if not ticker:
        return False
    if status == "skipped_gate":
        return True
    if status == "in_progress":
        return True
    return False


def _signal_from_armed_plan(
    conn: sqlite3.Connection,
    plan: ArmedPlan,
    *,
    session_date_et: str,
    allocation_mode: AllocationMode | str | None,
    day_gate_mode: str | None = None,
) -> dict[str, Any] | None:
    """Reuse a complete stored plan when live re-propose returns empty."""
    status_val = (
        plan.status.value if isinstance(plan.status, PlanStatus) else str(plan.status or "")
    )
    if status_val in {"cancelled", "expired", "rejected", "flat"}:
        return None
    if not plan.legs:
        return None
    leg = plan.legs[0]
    if (
        not leg.ticker
        or leg.limit_buy is None
        or leg.limit_sell is None
        or leg.stop is None
        or leg.shares is None
    ):
        return None
    mode_out = (
        allocation_mode.value
        if isinstance(allocation_mode, AllocationMode)
        else allocation_mode
    ) or (
        plan.allocation_mode.value
        if isinstance(plan.allocation_mode, AllocationMode)
        else plan.allocation_mode
    )
    # Prefer latest MA eval so a stale overnight allow_trade cannot force a fill.
    allow_trade = plan.allow_trade
    ma_score = plan.ma_score
    try:
        from investment_agent.market_activity import list_recent_evaluations

        recent = list_recent_evaluations(conn, session_date_et[:10], limit=1)
        if recent:
            allow_trade = bool(recent[0].get("allow_trade"))
            ma_score = recent[0].get("score", ma_score)
    except Exception:  # noqa: BLE001 — keep stored plan flags if MA table missing
        pass
    return {
        "ok": True,
        "session_date_et": session_date_et,
        "plan": plan.to_payload(),
        "pdt": {
            "allowed": True,
            "cap": plan.pdt_cap,
            "used": plan.pdt_used,
            "reason": None,
        },
        "ticker": leg.ticker,
        "limit_buy": leg.limit_buy,
        "limit_sell": leg.limit_sell,
        "stop": leg.stop,
        "shares": leg.shares,
        "deploy": leg.deploy,
        "allow_trade": allow_trade,
        "ma_score": ma_score,
        "day_gate_mode": plan.day_gate_mode or day_gate_mode,
        "extreme_panic_pause": plan.extreme_panic_pause,
        "panic_reason": plan.panic_reason,
        "allocation_mode": mode_out,
        "selection": plan.selection_audit,
        "from_existing_plan": True,
    }


def _plan_signal(
    conn: sqlite3.Connection,
    session_date_et: str,
    *,
    allocation_mode: AllocationMode | str | None = None,
    persist_plan: bool = True,
    as_of_et: datetime | None = None,
    bars_5m_by_ticker: dict[str, list[dict]] | None = None,
) -> dict[str, Any]:
    proposed = propose_armed_plan(
        conn,
        session_date_et=session_date_et,
        replace_existing=True,
        persist=persist_plan,
        allocation_mode=allocation_mode,
        as_of_et=as_of_et,
        bars_5m_by_ticker=bars_5m_by_ticker,
    )
    if not proposed.get("ok"):
        existing_plan = (
            get_armed_plan_for_session(conn, session_date_et) if persist_plan else None
        )
        if existing_plan is not None:
            reused = _signal_from_armed_plan(
                conn,
                existing_plan,
                session_date_et=session_date_et,
                allocation_mode=allocation_mode,
                day_gate_mode=get_day_gate_mode(conn),
            )
            if reused is not None:
                return reused
        reason = proposed.get("rejection_reason") or proposed.get("error")
        return {
            "ok": False,
            "error": reason,
            "rejection_reason": proposed.get("rejection_reason") or reason,
            "session_date_et": session_date_et,
            "allocation_mode": (
                allocation_mode.value
                if isinstance(allocation_mode, AllocationMode)
                else allocation_mode
            ),
            "selection": proposed.get("selection"),
            "market_closed": bool(proposed.get("market_closed")),
        }
    plan = proposed["plan"]
    # Auto-arm for paper when ops slot free (no human veto in paper mode)
    pdt = proposed.get("pdt") or {}
    if (
        persist_plan
        and pdt.get("allowed")
        and plan.get("status") == PlanStatus.PROPOSED.value
    ):
        set_armed_plan_status(conn, plan["plan_uuid"], PlanStatus.ARMED)
        plan["status"] = PlanStatus.ARMED.value
    leg = (plan.get("legs") or [{}])[0]
    return {
        "ok": True,
        "session_date_et": session_date_et,
        "plan": plan,
        "pdt": pdt,
        "ticker": leg.get("ticker"),
        "limit_buy": leg.get("limit_buy"),
        "limit_sell": leg.get("limit_sell"),
        "stop": leg.get("stop"),
        "shares": leg.get("shares"),
        "deploy": leg.get("deploy"),
        "allow_trade": plan.get("allow_trade"),
        "ma_score": plan.get("ma_score"),
        "day_gate_mode": plan.get("day_gate_mode") or get_day_gate_mode(conn),
        "extreme_panic_pause": plan.get("extreme_panic_pause"),
        "panic_reason": plan.get("panic_reason"),
        "allocation_mode": plan.get("allocation_mode"),
        "selection": proposed.get("selection") or plan.get("selection_audit"),
    }


def _fetch_day_bars(ticker: str, session_date_et: str, *, lookback_days: int = 10) -> list[dict]:
    try:
        raw = get_intraday_bars(ticker, lookback_days=lookback_days, interval="5m")
    except Exception as exc:  # noqa: BLE001
        return []
    by_date = _group_bars_by_date(raw)
    return list(by_date.get(session_date_et[:10], []))


def _fetch_minute_bars(ticker: str, session_date_et: str) -> list[dict]:
    """1-minute bars for same-bar resolution. Missing data falls back to 5m rules."""
    try:
        raw = get_intraday_bars(ticker, lookback_days=7, interval="1m")
    except Exception:  # noqa: BLE001 — Yahoo 1m is optional
        return []
    by_date = _group_bars_by_date(raw)
    return list(by_date.get(session_date_et[:10], []))


def _loss_halt(
    conn: sqlite3.Connection,
    account_name: str,
    session_date: str,
    equity: float,
) -> dict[str, Any] | None:
    """Hard-stop new entries when the book has hit the daily 2% or weekly 5% loss."""
    from investment_agent.execution.pdt_guard import week_monday_et

    week_start = week_monday_et(session_date).isoformat()
    logs = list_session_logs(conn, account_name=account_name, since=week_start, limit=30)
    today_net = 0.0
    week_net = 0.0
    for row in logs:
        if not row.get("filled") or row.get("net_pnl") is None:
            continue
        net = float(row["net_pnl"])
        week_net += net
        if str(row.get("session_date_et") or "")[:10] == session_date[:10]:
            today_net += net
    daily_limit = float(equity) * RISK_DAILY_LOSS_LIMIT_PCT / 100.0
    weekly_limit = float(equity) * RISK_WEEKLY_LOSS_LIMIT_PCT / 100.0
    if today_net <= -daily_limit:
        return {
            "scenario": "daily_loss_halt",
            "detail": (
                f"Daily loss ${today_net:.2f} hit −${daily_limit:.2f} "
                f"({RISK_DAILY_LOSS_LIMIT_PCT:.1f}%); new entries stopped"
            ),
        }
    if week_net <= -weekly_limit:
        return {
            "scenario": "weekly_loss_halt",
            "detail": (
                f"Weekly loss ${week_net:.2f} hit −${weekly_limit:.2f} "
                f"({RISK_WEEKLY_LOSS_LIMIT_PCT:.1f}%); new entries stopped"
            ),
        }
    return None


def _signal_entry_type(signal: dict[str, Any]) -> str:
    """Opening Drive is an explicit entry type; everything else is the 10:00 window."""
    explicit = str(signal.get("entry_type") or "").strip().lower()
    if explicit == ENTRY_TYPE_OPENING_DRIVE:
        return ENTRY_TYPE_OPENING_DRIVE
    if signal.get("opening_drive_eligible"):
        return ENTRY_TYPE_OPENING_DRIVE
    drive = signal.get("opening_drive")
    if isinstance(drive, dict) and drive.get("eligible_early_entry"):
        return ENTRY_TYPE_OPENING_DRIVE
    return ENTRY_TYPE_STANDARD


def _gate_book_blocked(signal: dict[str, Any]) -> bool:
    """Gate book skips on the legacy hard veto, or on extreme panic in context_only."""
    from investment_agent.market_activity import blocks_new_proposals

    mode = signal.get("day_gate_mode")
    return blocks_new_proposals(
        {
            "day_gate_mode": mode,
            "allow_trade": signal.get("allow_trade"),
            "extreme_panic_pause": signal.get("extreme_panic_pause"),
            "score": signal.get("ma_score"),
        },
        None if mode is None else str(mode),
    )


def _gate_block_detail(signal: dict[str, Any]) -> str:
    if signal.get("extreme_panic_pause") and str(signal.get("day_gate_mode") or "") == "context_only":
        reason = signal.get("panic_reason") or "extreme tape"
        return f"PANIC PAUSE — {reason} — gate_approved book skips"
    return "allow_trade=false — gate_approved book skips"


def _opening_drive_tape_blocked(signal: dict[str, Any], as_of_et: datetime | None) -> bool:
    from investment_agent.opening_drive import context_only_opening_drive_blocked

    return context_only_opening_drive_blocked(
        {
            "day_gate_mode": signal.get("day_gate_mode"),
            "allow_trade": signal.get("allow_trade"),
            "score": signal.get("ma_score"),
            "extreme_panic_pause": signal.get("extreme_panic_pause"),
        },
        as_of_et,
    )


def _process_arm(
    conn: sqlite3.Connection,
    *,
    account_name: str,
    signal: dict[str, Any],
    day_bars: list[dict],
    as_of_et: datetime | None,
    force_complete: bool,
    minute_bars: list[dict] | None = None,
) -> dict[str, Any]:
    day = signal["session_date_et"][:10]
    existing = get_session_log(conn, day, account_name)
    if _session_already_final(
        existing,
        signal_ok=bool(signal.get("ticker") and signal.get("limit_buy") is not None),
        as_of_et=as_of_et,
        force_complete=force_complete,
    ):
        return {"account_name": account_name, "skipped": True, "reason": "already_final", "log": existing}

    settle_due_cash(conn, session_date_et=day, account_name=account_name)
    bal = get_paper_balance(conn, account_name)
    allow = signal.get("allow_trade")
    ticker = signal.get("ticker")

    base = {
        "session_date_et": day,
        "account_name": account_name,
        "ticker": ticker,
        "allow_trade": allow,
        "ma_score": signal.get("ma_score"),
        "day_gate_mode": signal.get("day_gate_mode"),
        "settled_cash_before": float(bal["settled_cash"]),
    }

    if not ticker or signal.get("limit_buy") is None:
        row = {
            **base,
            "status": "no_signal",
            "scenario": "no_top_pick",
            "filled": False,
            "net_pnl": 0.0,
            "settled_cash_after": float(bal["settled_cash"]),
            "equity_after": float(bal["equity"]),
            "detail": signal.get("error") or "No tradeable signal",
        }
        upsert_session_log(conn, row)
        return {"account_name": account_name, "log": row}

    if account_name == ACCOUNT_GATE and _gate_book_blocked(signal):
        row = {
            **base,
            "status": "skipped_gate",
            "scenario": "gate_blocked",
            "filled": False,
            "net_pnl": 0.0,
            "settled_cash_after": float(bal["settled_cash"]),
            "equity_after": float(bal["equity"]),
            "detail": _gate_block_detail(signal),
        }
        upsert_session_log(conn, row)
        return {"account_name": account_name, "log": row}

    if _opening_drive_tape_blocked(signal, as_of_et):
        row = {
            **base,
            "status": "skipped_gate",
            "scenario": "gate_blocked",
            "filled": False,
            "net_pnl": 0.0,
            "settled_cash_after": float(bal["settled_cash"]),
            "equity_after": float(bal["equity"]),
            "detail": (
                f"opening drive requires MA ≥45 "
                f"(MA {signal.get('ma_score')})"
            ),
        }
        upsert_session_log(conn, row)
        return {"account_name": account_name, "log": row}

    if account_name == ACCOUNT_GATE:
        gate = can_open_day_trade(conn, equity=float(bal["equity"]), session_date=day)
        if not gate["allowed"]:
            row = {
                **base,
                "status": "skipped_cap",
                "scenario": gate.get("reason"),
                "filled": False,
                "net_pnl": 0.0,
                "settled_cash_after": float(bal["settled_cash"]),
                "equity_after": float(bal["equity"]),
                "detail": f"Ops gate: {gate.get('reason')} ({gate['used']}/{gate['cap']})",
            }
            upsert_session_log(conn, row)
            return {"account_name": account_name, "log": row}

    from investment_agent.execution.scaling_policy import (
        load_previous_slots,
        resolve_slots,
        slot_budgets,
    )

    if account_name == ACCOUNT_GATE:
        scale = resolve_slots(conn, float(bal["settled_cash"]))
    else:
        slots_now = load_previous_slots(conn)
        scale = {
            "slots": slots_now,
            "budgets": slot_budgets(float(bal["settled_cash"]), slots_now),
        }
    cash_for_entry = min(deployable_cash(conn, account_name), float(scale["budgets"][0]))
    if not (existing and existing.get("filled")):
        halt = _loss_halt(conn, account_name, day, float(bal["equity"]))
        if halt is not None:
            row = {
                **base,
                "status": "skipped_halt",
                "scenario": halt["scenario"],
                "filled": False,
                "net_pnl": 0.0,
                "settled_cash_after": float(bal["settled_cash"]),
                "equity_after": float(bal["equity"]),
                "detail": halt["detail"],
            }
            upsert_session_log(conn, row)
            return {"account_name": account_name, "log": row}
    shares, deploy = _resize_shares_for_cash(
        float(signal.get("deploy") or 0),
        float(signal["limit_buy"]),
        cash_for_entry,
        stop=float(signal["stop"]) if signal.get("stop") is not None else None,
    )
    if shares < 1:
        row = {
            **base,
            "status": "skipped_cash",
            "scenario": "insufficient_settled",
            "filled": False,
            "shares": 0,
            "deploy": deploy,
            "net_pnl": 0.0,
            "settled_cash_after": float(bal["settled_cash"]),
            "equity_after": float(bal["equity"]),
            "detail": f"Settled ${bal['settled_cash']:.2f} cannot fund a share",
        }
        upsert_session_log(conn, row)
        return {"account_name": account_name, "log": row}

    sim_as_of = None if force_complete else as_of_et
    fill_mode = resolve_fill_mode()
    sim = simulate_round_trip_5m(
        day_bars,
        buy=float(signal["limit_buy"]),
        sell=float(signal["limit_sell"]),
        stop=float(signal["stop"]),
        shares=shares,
        buy_fee=DEFAULT_BUY_FEE,
        sell_fee=DEFAULT_SELL_FEE,
        as_of_et=sim_as_of,
        fill_mode=fill_mode,
        entry_type=_signal_entry_type(signal),
        minute_bars=minute_bars,
        session_date=day,
    )

    prev_filled = bool(existing and existing.get("filled"))
    prev_complete = bool(existing and existing.get("status") == "complete")
    # Email only the primary (gate) book so Tony gets one buy + one sell per day.
    notify_arm = account_name == ACCOUNT_GATE

    if not sim.get("complete"):
        row = {
            **base,
            "status": "in_progress",
            "scenario": sim.get("scenario"),
            "filled": bool(sim.get("filled")),
            "fill_ts": sim.get("fill_ts"),
            "entry_price": sim.get("entry_price") or float(signal["limit_buy"]),
            "shares": shares,
            "deploy": deploy,
            "detail": sim.get("detail"),
            "settled_cash_after": float(bal["settled_cash"]),
            "equity_after": float(bal["equity"]),
            "payload_json": {
                **sim,
                "limit_buy": float(signal["limit_buy"]),
                "limit_sell": float(signal["limit_sell"]),
                "stop": float(signal["stop"]),
            },
        }
        upsert_session_log(conn, row)
        if row["filled"]:
            reserve_pending_buy(
                conn,
                account_name=account_name,
                session_date_et=day,
                amount=float(shares) * float(row["entry_price"]),
            )
        notify_out = None
        if notify_arm and row["filled"] and not prev_filled:
            notify_out = notify_paper_buy(
                session_date_et=day,
                ticker=str(ticker),
                shares=shares,
                entry_price=float(row["entry_price"]),
                deploy=float(deploy),
                fill_ts=row.get("fill_ts"),
                account_name=account_name,
            )
        return {
            "account_name": account_name,
            "log": row,
            "in_progress": True,
            "notify": notify_out,
        }

    if not sim.get("filled"):
        row = {
            **base,
            "status": "complete",
            "scenario": sim.get("scenario"),
            "filled": False,
            "shares": shares,
            "deploy": deploy,
            "net_pnl": float(sim.get("net_pnl") or 0.0),
            "settled_cash_after": float(bal["settled_cash"]),
            "equity_after": float(bal["equity"]),
            "detail": sim.get("detail"),
            "payload_json": sim,
        }
        upsert_session_log(conn, row)
        return {"account_name": account_name, "log": row}

    # Apply round trip once (idempotent: skip if already complete with fill)
    if existing and existing.get("filled") and existing.get("status") == "complete":
        return {"account_name": account_name, "skipped": True, "reason": "already_filled", "log": existing}

    release_reservation(conn, account_name=account_name, session_date_et=day)
    applied = apply_round_trip(
        conn,
        account_name=account_name,
        session_date_et=day,
        ticker=str(ticker),
        shares=shares,
        entry_price=float(sim["entry_price"]),
        exit_price=float(sim["exit_price"]),
        buy_fee=float(sim.get("buy_fee", DEFAULT_BUY_FEE)),
        sell_fee=float(sim.get("sell_fee", DEFAULT_SELL_FEE)),
        fill_ts=sim.get("fill_ts"),
        exit_ts=sim.get("exit_ts"),
    )
    # Record day trade once per session (gate book owns the ops counter)
    if account_name == ACCOUNT_GATE:
        try:
            record_day_trade(
                conn,
                session_date=day,
                ticker=str(ticker),
                equity_at_trade=float(applied["equity_after"]),
                notes="paper_gate_approved",
            )
        except ValueError:
            pass

    row = {
        **base,
        "status": "complete",
        "scenario": sim.get("scenario"),
        "filled": True,
        "fill_ts": sim.get("fill_ts"),
        "exit_ts": sim.get("exit_ts"),
        "exit_reason": sim.get("exit_reason"),
        "entry_price": float(sim["entry_price"]),
        "exit_price": float(sim["exit_price"]),
        "shares": shares,
        "deploy": deploy,
        "net_pnl": applied["net_pnl"],
        "settled_cash_after": applied["settled_after"],
        "equity_after": applied["equity_after"],
        "detail": sim.get("detail"),
        "payload_json": {**sim, "ledger": applied},
    }
    upsert_session_log(conn, row)
    notify_out: dict[str, Any] | None = None
    if notify_arm and not prev_complete:
        notes: dict[str, Any] = {}
        if not prev_filled:
            notes["buy"] = notify_paper_buy(
                session_date_et=day,
                ticker=str(ticker),
                shares=shares,
                entry_price=float(row["entry_price"]),
                deploy=float(deploy),
                fill_ts=row.get("fill_ts"),
                account_name=account_name,
            )
        notes["sell"] = notify_paper_sell(
            session_date_et=day,
            ticker=str(ticker),
            shares=shares,
            entry_price=float(row["entry_price"]),
            exit_price=float(row["exit_price"]),
            net_pnl=float(row["net_pnl"]),
            exit_reason=row.get("exit_reason") or sim.get("scenario"),
            exit_ts=row.get("exit_ts"),
            account_name=account_name,
        )
        notify_out = notes
    return {
        "account_name": account_name,
        "log": row,
        "applied": applied,
        "notify": notify_out,
    }


def finalize_stuck_session_logs(
    conn: sqlite3.Connection,
    *,
    today: str,
    as_of_et: datetime | None,
    force_complete: bool = False,
    bars_for: Callable[[str, str], list[dict]] | None = None,
) -> dict[str, Any]:
    """Close unfilled session rows once their entry window is over.

    ``all_signals`` proposes with ``persist_plan=False``. A later empty
    re-propose used to preserve ``in_progress`` forever. This pass finishes
    those rows, and the same statuses left on earlier sessions. It does not
    update filled rows and does not move cash.
    """
    ensure_paper_schema(conn)
    before = ledger_fingerprint(conn)
    now = datetime.now(ET).replace(microsecond=0).isoformat()
    finalized: list[dict[str, Any]] = []
    rows = [
        dict(row)
        for row in conn.execute(
            """
            SELECT * FROM paper_session_logs
            WHERE COALESCE(filled, 0) = 0
              AND status IN ('in_progress', 'waiting_signal')
            ORDER BY session_date_et, account_name
            """
        )
    ]
    for row in rows:
        status = str(row.get("status") or "").strip()
        if status not in {"in_progress", "waiting_signal"} or row.get("filled"):
            continue
        day = str(row.get("session_date_et") or "")[:10]
        if not session_entry_window_closed(
            day,
            today=today,
            as_of_et=as_of_et,
            force_complete=force_complete,
        ):
            continue
        levels = stored_trade_levels(row)
        ticker = str(row.get("ticker") or "").upper()
        bars: list[dict] = []
        if levels is not None and ticker and bars_for is not None:
            bars = list(bars_for(ticker, day) or [])
        if levels is None:
            closeout = closeout_unfilled(
                bars=None,
                buy=None,
                sell=None,
                stop=None,
                shares=None,
                entry_type=None,
                session_date=day,
            )
        else:
            buy, sell, stop, entry_type, shares = levels
            closeout = closeout_unfilled(
                bars=bars,
                buy=buy,
                sell=sell,
                stop=stop,
                shares=shares,
                entry_type=entry_type,
                session_date=day,
            )
        payload = merge_closeout_payload(row, closeout)
        cur = conn.execute(
            """
            UPDATE paper_session_logs
            SET status = ?,
                scenario = ?,
                filled = 0,
                net_pnl = ?,
                detail = ?,
                payload_json = ?,
                updated_at = ?
            WHERE id = ?
              AND COALESCE(filled, 0) = 0
              AND status IN ('in_progress', 'waiting_signal')
            """,
            (
                closeout["status"],
                closeout["scenario"],
                closeout["net_pnl"],
                closeout["detail"],
                payload,
                now,
                int(row["id"]),
            ),
        )
        if cur.rowcount != 1:
            continue
        finalized.append(
            {
                "id": int(row["id"]),
                "session_date_et": day,
                "account_name": row.get("account_name"),
                "ticker": ticker or None,
                "scenario": closeout["scenario"],
                "resimulated": bool(closeout.get("resimulated")),
            }
        )
    after = ledger_fingerprint(conn)
    return {
        "ok": True,
        "finalized": finalized,
        "capital_unchanged": before == after,
    }


def _run_e4_shadow(
    conn: sqlite3.Connection,
    *,
    session_date_et: str,
    as_of_et: datetime,
    force_complete: bool,
    force: bool = False,
) -> dict[str, Any]:
    """Isolated E4 paper shadow. A failure here does not change the other books."""
    try:
        from investment_agent.e4_trend_shadow import run_e4_trend_shadow_for_session

        return run_e4_trend_shadow_for_session(
            conn,
            session_date_et=session_date_et,
            as_of_et=as_of_et,
            force_complete=force_complete,
            force=force,
        )
    except Exception as exc:  # noqa: BLE001 — shadow must not break the live paper tick
        return {
            "ok": False,
            "skipped": True,
            "reason": "e4_shadow_failed",
            "detail": type(exc).__name__,
            "account": "e4_trend_shadow",
        }


def _e4_status(conn: sqlite3.Connection) -> dict[str, Any]:
    try:
        from investment_agent.e4_trend_shadow import e4_report

        return e4_report(conn)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "account": "e4_trend_shadow", "detail": type(exc).__name__}


def run_paper_tick(
    conn: sqlite3.Connection,
    *,
    session_date_et: str | None = None,
    starting_cash: float = PAPER_STARTING_CASH,
    force_complete: bool = False,
    lookback_days: int = 10,
    use_minute_bars: bool = False,
) -> dict[str, Any]:
    """One worker cycle for the paper books."""
    ensure_paper_accounts(conn, starting_cash=starting_cash)
    # Paper worker owns Account $ display until RH is wired.
    if get_ledger_source(conn) != LEDGER_SOURCE_PAPER:
        set_ledger_source(conn, LEDGER_SOURCE_PAPER)
    day = (session_date_et or today_et_str())[:10]
    as_of = datetime.now(ET)

    def _bars_for_session(ticker: str, session_date: str) -> list[dict]:
        if not ticker:
            return []
        return _fetch_day_bars(
            str(ticker).upper(),
            session_date[:10],
            lookback_days=lookback_days,
        )

    def _sweep_stuck() -> dict[str, Any]:
        # Past sessions, and today's leftovers after 12:30 ET. Filled rows stay.
        shadow_closed = finalize_stuck_shadow_ranks(
            conn,
            today=day,
            as_of_et=as_of,
            force_complete=force_complete,
            bars_for=_bars_for_session,
        )
        sessions_closed = finalize_stuck_session_logs(
            conn,
            today=day,
            as_of_et=as_of,
            force_complete=force_complete,
            bars_for=_bars_for_session,
        )
        return {"shadow": shadow_closed, "sessions": sessions_closed}

    try:
        day_date = date.fromisoformat(day)
    except ValueError:
        day_date = None
    if day_date is not None and not is_trading_day(day_date):
        nxt = next_trading_day(day_date)
        # Weekends and NYSE holidays get no pick and no session row.
        # The next open session is the date a pick belongs to.
        return {
            "ok": True,
            "skipped": True,
            "reason": "market_closed",
            "session_date_et": day,
            "next_trading_day": nxt.isoformat(),
            "detail": (
                f"Market closed on {day}. Picks target the next trading day "
                f"{nxt.isoformat()}. No pick or session row was written."
            ),
            "signal": None,
            "arms": [],
            "balances": {n: get_paper_balance(conn, n) for n in PAPER_ACCOUNTS},
            "stuck_rows": _sweep_stuck(),
        }
    settle_due_cash(conn, session_date_et=day)

    if is_kill_switch_active(conn):
        return {
            "ok": False,
            "session_date_et": day,
            "error": "kill_switch_active",
            "balances": {n: get_paper_balance(conn, n) for n in PAPER_ACCOUNTS},
            "stuck_rows": _sweep_stuck(),
        }

    primary_mode = get_allocation_mode(conn)
    # Shadow book: always #1-only selection for comparison when primary is top-3.
    shadow_mode = (
        AllocationMode.SINGLE_TOP1
        if primary_mode == AllocationMode.BEST_TRADABLE_TOP3
        else primary_mode
    )

    primary_signal = _plan_signal(
        conn,
        day,
        allocation_mode=primary_mode,
        persist_plan=True,
        as_of_et=as_of,
    )
    # Shadow propose must not overwrite the primary armed plan row.
    shadow_signal = _plan_signal(
        conn,
        day,
        allocation_mode=shadow_mode,
        persist_plan=False,
        as_of_et=as_of,
    )

    bars_cache: dict[str, list[dict]] = {}
    minute_cache: dict[str, list[dict]] = {}

    def _bars_for(ticker: str | None) -> list[dict]:
        if not ticker:
            return []
        key = str(ticker).upper()
        if key not in bars_cache:
            bars_cache[key] = _fetch_day_bars(key, day, lookback_days=lookback_days)
        return bars_cache[key]

    def _minutes_for(ticker: str | None) -> list[dict] | None:
        if not use_minute_bars or not ticker:
            return None
        key = str(ticker).upper()
        if key not in minute_cache:
            minute_cache[key] = _fetch_minute_bars(key, day)
        return minute_cache[key]

    results = []
    for name in PAPER_ACCOUNTS:
        signal = primary_signal if name == ACCOUNT_GATE else shadow_signal
        existing = get_session_log(conn, day, name)
        if not signal.get("ok"):
            # Do not finalize the day before ranks/prep catch up — worker often
            # ticks at midnight while morning prep is at 4:00 PT / ~7:00 ET.
            if _session_already_final(
                existing,
                signal_ok=False,
                as_of_et=as_of,
                force_complete=force_complete,
            ):
                results.append(
                    {"account_name": name, "skipped": True, "reason": "already_final", "log": existing}
                )
                continue
            # Never let an empty re-propose wipe skipped_gate / in_progress with a ticker.
            if _should_preserve_on_propose_fail(existing):
                results.append(
                    {
                        "account_name": name,
                        "skipped": True,
                        "reason": "preserve_existing_on_propose_fail",
                        "log": existing,
                    }
                )
                continue
            waiting = _before_fill_deadline(as_of) and not force_complete
            row = {
                "session_date_et": day,
                "account_name": name,
                "status": _WAITING_SIGNAL if waiting else "no_signal",
                "scenario": "propose_failed",
                "filled": False,
                "net_pnl": 0.0,
                "detail": signal.get("rejection_reason")
                or signal.get("error")
                or (
                    "Waiting for morning prep / top pick"
                    if waiting
                    else "No top pick available to propose"
                ),
                "settled_cash_before": get_paper_balance(conn, name)["settled_cash"],
                "settled_cash_after": get_paper_balance(conn, name)["settled_cash"],
                "equity_after": get_paper_balance(conn, name)["equity"],
            }
            upsert_session_log(conn, row)
            results.append({"account_name": name, "log": row})
            continue
        results.append(
            _process_arm(
                conn,
                account_name=name,
                signal=signal,
                day_bars=_bars_for(signal.get("ticker")),
                as_of_et=as_of,
                force_complete=force_complete,
                minute_bars=_minutes_for(signal.get("ticker")),
            )
        )

    shadow = record_shadow_session(
        conn,
        session_date_et=day,
        names=candidates_from_selection(primary_signal.get("selection")),
        bars_for=_bars_for,
        minute_bars_for=_minutes_for if use_minute_bars else None,
        as_of_et=None if force_complete else as_of,
    )

    # Idempotent PAPER audit once the gate arm reaches a true final status for the day
    gate_log = get_session_log(conn, day, ACCOUNT_GATE) or {}
    audit_id = None
    if gate_log.get("status") in _FINAL_STATUSES and gate_log.get("status") != _WAITING_SIGNAL:
        audit_id = log_paper_day_complete(
            conn,
            session_date_et=day,
            gate_log=gate_log,
            arms=[{
                "account_name": r.get("account_name"),
                "status": (r.get("log") or {}).get("status"),
                "skipped": r.get("skipped"),
            } for r in results],
        )

    second_leg = None
    from investment_agent.execution.scaling_policy import load_previous_slots, maybe_second_leg

    if load_previous_slots(conn) >= 2:
        scored = candidates_from_selection(primary_signal.get("selection"))
        rank2 = next((row for row in scored if int(row.get("rank") or 0) == 2), None)
        gate_done = get_session_log(conn, day, ACCOUNT_GATE) or {}
        if rank2 and gate_done.get("filled") and gate_done.get("entry_price"):
            second_leg = maybe_second_leg(
                conn,
                session_date=day,
                account_name=ACCOUNT_GATE,
                candidate=rank2,
                bars=_bars_for(rank2.get("ticker")),
                settled_before=float(gate_done.get("settled_cash_before") or 0),
                first_buy_cost=float(gate_done["shares"] or 0) * float(gate_done["entry_price"]),
            )

    return {
        "ok": True,
        "session_date_et": day,
        "signal": {
            "ticker": primary_signal.get("ticker"),
            "allow_trade": primary_signal.get("allow_trade"),
            "ma_score": primary_signal.get("ma_score"),
            "error": primary_signal.get("error"),
            "allocation_mode": primary_signal.get("allocation_mode") or primary_mode.value,
            "selection": primary_signal.get("selection"),
        },
        "shadow_signal": {
            "ticker": shadow_signal.get("ticker"),
            "allocation_mode": shadow_signal.get("allocation_mode") or shadow_mode.value,
            "error": shadow_signal.get("error"),
            "selection": shadow_signal.get("selection"),
        },
        "arms": results,
        "balances": {n: get_paper_balance(conn, n) for n in PAPER_ACCOUNTS},
        "scoreboard": paper_scoreboard(conn),
        "paper_audit_id": audit_id,
        "fill_mode": resolve_fill_mode(),
        "shadow_ranks": shadow,
        "second_leg": second_leg,
        "stuck_rows": _sweep_stuck(),
        "e4_trend_shadow": _run_e4_shadow(
            conn,
            session_date_et=day,
            as_of_et=as_of,
            force_complete=force_complete,
        ),
    }


def paper_status_payload(conn: sqlite3.Connection) -> dict[str, Any]:
    ensure_paper_accounts(conn)
    day = today_et_str()
    mode = get_allocation_mode(conn)
    return {
        "ok": True,
        "execution_mode": "paper",
        "session_date_et": day,
        "fill_mode": resolve_fill_mode(),
        "allocation_mode": mode.value,
        "shadow_allocation_mode": (
            AllocationMode.SINGLE_TOP1.value
            if mode == AllocationMode.BEST_TRADABLE_TOP3
            else mode.value
        ),
        "balances": {n: get_paper_balance(conn, n) for n in PAPER_ACCOUNTS},
        "today": {
            n: get_session_log(conn, day, n) for n in PAPER_ACCOUNTS
        },
        "scoreboard": paper_scoreboard(conn),
        "shadow_ranks": shadow_rank_report(conn),
        "kill_switch_active": is_kill_switch_active(conn),
        "e4_trend_shadow": _e4_status(conn),
    }
