"""Nightly path-order counterfactuals for the approved book and near-misses.

Results are stored in ``near_miss_counterfactuals`` only. They do not write
``paper_orders``, and they do not move ``gate_approved`` or ``all_signals``.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from investment_agent.execution.paper_ledger import (
    ACCOUNT_ALL,
    ACCOUNT_GATE,
    get_paper_balance,
)
from investment_agent.execution.paper_sim import (
    FILL_MODE_TRADE_THROUGH,
    SLIPPAGE_BPS_PER_SIDE,
    _adverse_price,
    _entry_hit,
    _gaps_through_stop,
    _stop_hit,
    _target_hit,
)
from investment_agent.finance import regulatory_sell_fee
from investment_agent.pullback_entry import LIMIT_FILL_DEADLINE, compute_pullback_trade_plan
from investment_agent.strategy import MAX_STOP_RISK_DOLLARS, STOP_PCT, TARGET_PCT

ET = ZoneInfo("America/New_York")
ENTRY_START = time(10, 0)
FLATTEN_AT = time(15, 55)

COUNTERFACTUAL_SQL = """
CREATE TABLE IF NOT EXISTS near_miss_counterfactuals (
  id INTEGER PRIMARY KEY,
  session_date_et TEXT NOT NULL,
  ticker TEXT NOT NULL,
  cohort TEXT NOT NULL,
  rank INTEGER,
  status TEXT NOT NULL,
  path_verified INTEGER NOT NULL DEFAULT 0,
  filled INTEGER NOT NULL DEFAULT 0,
  entry_price REAL,
  exit_price REAL,
  exit_reason TEXT,
  shares INTEGER,
  net_pnl REAL,
  entry_ts TEXT,
  exit_ts TEXT,
  bar_interval TEXT,
  detail TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(session_date_et, ticker)
);
"""


def select_counterfactual_bars(
    minute_bars: list[dict] | None,
    five_minute_bars: list[dict] | None,
) -> tuple[list[dict], str]:
    """Prefer 1-minute bars and fall back to 5-minute bars."""
    if minute_bars:
        return list(minute_bars), "1m"
    if five_minute_bars:
        return list(five_minute_bars), "5m"
    return [], "none"


def ensure_counterfactual_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(COUNTERFACTUAL_SQL)


def _now() -> str:
    return datetime.now(ET).replace(microsecond=0).isoformat()


def _bar_dt(bar: dict) -> datetime | None:
    ts = bar.get("ts")
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ET)
    return dt.astimezone(ET)


def _ordered_bars(bars: list[dict] | None, session_date: str | None) -> list[dict]:
    chosen = []
    for bar in bars or []:
        if bar.get("interpolated"):
            continue
        dt = _bar_dt(bar)
        if dt is None:
            continue
        if session_date and dt.date().isoformat() != session_date[:10]:
            continue
        minutes = dt.hour * 60 + dt.minute
        if minutes < 9 * 60 + 30 or minutes >= 16 * 60:
            continue
        try:
            low = float(bar["low"])
            high = float(bar["high"])
            open_ = float(bar["open"])
        except (KeyError, TypeError, ValueError):
            continue
        if low <= 0 or high < low:
            continue
        chosen.append({**bar, "open": open_, "high": high, "low": low, "_dt": dt})
    chosen.sort(key=lambda bar: bar["_dt"])
    return chosen


def _shares_for(buy: float, stop: float, notional: float) -> int:
    risk = float(buy) - float(stop)
    if buy <= 0 or risk <= 0 or notional <= 0:
        return 0
    by_cash = int(float(notional) / float(buy))
    by_risk = int(float(MAX_STOP_RISK_DOLLARS) / risk)
    return max(0, min(by_cash, by_risk))


def bracket_from_open(
    session_open: float,
    avg_range_pct: float,
    *,
    notional: float = 15_000.0,
) -> dict[str, Any]:
    plan = compute_pullback_trade_plan(
        session_open=session_open,
        avg_range_pct=avg_range_pct,
        deploy_dollar=notional,
    )
    if not plan:
        return {}
    buy = float(plan["limit_buy_price"])
    stop = float(plan["stop_price"])
    target = float(plan["target_price"])
    shares = _shares_for(buy, stop, notional)
    return {
        "buy": buy,
        "stop": stop,
        "target": target,
        "shares": shares,
        "stop_pct": STOP_PCT,
        "target_pct": TARGET_PCT,
    }


def simulate_path_order(
    bars: list[dict] | None,
    *,
    buy: float,
    target: float,
    stop: float,
    session_date: str | None = None,
    notional: float = 15_000.0,
    fill_mode: str = FILL_MODE_TRADE_THROUGH,
    assume_complete: bool = True,
) -> dict[str, Any]:
    """Walk bars in time. Entry is a pullback from above before 12:30 ET.

    A same-bar stop and target is a stop. A target touch on the fill bar
    itself is not a win. Exit scans start after the fill.
    """
    ordered = _ordered_bars(bars, session_date)
    base = {
        "status": "no_bars",
        "path_verified": False,
        "filled": False,
        "entry_price": None,
        "exit_price": None,
        "exit_reason": None,
        "shares": 0,
        "net_pnl": 0.0,
        "entry_ts": None,
        "exit_ts": None,
        "detail": "no bars",
        "buy": float(buy),
        "target": float(target),
        "stop": float(stop),
    }
    if not ordered:
        return base
    shares = _shares_for(float(buy), float(stop), notional)
    if shares < 1:
        return {**base, "status": "no_size", "detail": "share size below 1 under the $50 cap"}

    entry_idx = None
    saw_gap_open = False
    saw_buy_after_deadline = False
    for index, bar in enumerate(ordered):
        when: datetime = bar["_dt"]
        clock = when.time()
        if float(bar["open"]) > float(target):
            saw_gap_open = True
        if clock < ENTRY_START:
            continue
        if clock <= LIMIT_FILL_DEADLINE:
            if _entry_hit(bar, float(buy), fill_mode, require_from_above=True):
                entry_idx = index
                break
        else:
            if _entry_hit(bar, float(buy), fill_mode, require_from_above=True):
                saw_buy_after_deadline = True
            break

    if entry_idx is None:
        if saw_buy_after_deadline:
            status = "no_fill_expired"
            detail = "buy level traded only after 12:30 ET"
        elif saw_gap_open:
            status = "no_fill_gapped_past_entry"
            detail = "price gapped above the target without a pullback to the buy"
        else:
            status = "no_fill_expired"
            detail = "buy level was not traded by 12:30 ET"
        return {**base, "status": status, "shares": shares, "detail": detail}

    entry_bar = ordered[entry_idx]
    entry_px = _adverse_price(float(buy), "buy", SLIPPAGE_BPS_PER_SIDE)
    exit_raw = None
    exit_reason = None
    exit_bar = None
    # The fill bar can stop out. A target-only touch on that bar is not a win.
    if _stop_hit(entry_bar, float(stop), fill_mode) or _gaps_through_stop(entry_bar, float(stop), fill_mode):
        if _gaps_through_stop(entry_bar, float(stop), fill_mode):
            exit_raw = float(entry_bar["open"])
        else:
            exit_raw = float(stop)
        exit_reason = "stop"
        exit_bar = entry_bar
    else:
        later = ordered[entry_idx + 1 :]
        flatten_bar = next((bar for bar in later if bar["_dt"].time() >= FLATTEN_AT), None)
        if flatten_bar is None and assume_complete and later and later[-1]["_dt"].time() >= time(15, 0):
            flatten_bar = later[-1]
        scan = later
        if flatten_bar is not None:
            scan = [bar for bar in later if bar["_dt"] <= flatten_bar["_dt"]]
        for bar in scan:
            stop_hit = _stop_hit(bar, float(stop), fill_mode) or _gaps_through_stop(
                bar, float(stop), fill_mode
            )
            target_hit = _target_hit(bar, float(target), fill_mode)
            if stop_hit:
                exit_raw = float(bar["open"]) if _gaps_through_stop(bar, float(stop), fill_mode) else float(stop)
                exit_reason = "stop"
                exit_bar = bar
                break
            if target_hit:
                exit_raw = float(target)
                exit_reason = "target"
                exit_bar = bar
                break
            if flatten_bar is not None and bar is flatten_bar:
                exit_raw = float(bar.get("close") or bar["open"])
                exit_reason = "eod_flatten"
                exit_bar = bar
                break
        if exit_bar is None and flatten_bar is not None:
            exit_raw = float(flatten_bar.get("close") or flatten_bar["open"])
            exit_reason = "eod_flatten"
            exit_bar = flatten_bar

    if exit_bar is None or exit_raw is None or exit_reason is None:
        return {
            **base,
            "status": "open_incomplete",
            "filled": True,
            "path_verified": False,
            "shares": shares,
            "entry_price": entry_px,
            "entry_ts": entry_bar["_dt"].isoformat(),
            "detail": "filled, session still open",
        }

    exit_px = _adverse_price(float(exit_raw), "sell", SLIPPAGE_BPS_PER_SIDE)
    session = session_date or entry_bar["_dt"].date().isoformat()
    fee = regulatory_sell_fee(shares, shares * exit_px, session_date=session)
    net = round(shares * (exit_px - entry_px) - fee, 2)
    return {
        "status": exit_reason,
        "path_verified": True,
        "filled": True,
        "entry_price": entry_px,
        "exit_price": exit_px,
        "exit_reason": exit_reason,
        "shares": shares,
        "net_pnl": net,
        "entry_ts": entry_bar["_dt"].isoformat(),
        "exit_ts": exit_bar["_dt"].isoformat(),
        "detail": f"{exit_reason} after a pullback fill",
        "buy": float(buy),
        "target": float(target),
        "stop": float(stop),
        "stop_risk_dollars": round(shares * (float(buy) - float(stop)), 2),
    }


def _ledger_fingerprint(conn: sqlite3.Connection) -> dict[str, Any]:
    out = {}
    for name in (ACCOUNT_GATE, ACCOUNT_ALL):
        try:
            bal = get_paper_balance(conn, name)
        except AssertionError:
            continue
        fills = conn.execute(
            "SELECT COUNT(*) AS n FROM paper_fills WHERE account_name = ?",
            (name,),
        ).fetchone()
        out[name] = {
            "settled_cash": bal.get("settled_cash"),
            "unsettled_cash": bal.get("unsettled_cash"),
            "equity": bal.get("equity"),
            "fills": int(fills["n"] if fills else 0),
        }
    return out


def run_near_miss_counterfactuals(
    conn: sqlite3.Connection,
    session_date: str,
    cohorts: list[dict],
    bars_by_ticker: dict[str, list[dict]] | None = None,
    *,
    bar_interval_by_ticker: dict[str, str] | None = None,
    notional: float = 15_000.0,
) -> dict[str, Any]:
    """Simulate the session for active names and near-misses. No auto-swap."""
    ensure_counterfactual_schema(conn)
    day = session_date[:10]
    bars_by_ticker = bars_by_ticker or {}
    intervals = bar_interval_by_ticker or {}
    before = _ledger_fingerprint(conn)
    results = []
    now = _now()
    for raw in cohorts:
        ticker = str(raw.get("ticker") or "").upper()
        if not ticker:
            continue
        cohort = str(raw.get("cohort") or "near_miss")
        rank = raw.get("rank")
        bars = bars_by_ticker.get(ticker) or []
        interval = intervals.get(ticker)
        sim = None
        if raw.get("buy") and raw.get("target") and raw.get("stop"):
            buy = float(raw["buy"])
            target = float(raw["target"])
            stop = float(raw["stop"])
        else:
            bracket = bracket_from_open(
                float(raw.get("session_open") or raw.get("last_close") or 0),
                float(raw.get("avg_range_pct") or 0),
                notional=notional,
            )
            if not bracket:
                sim = {
                    "status": "no_bracket",
                    "path_verified": False,
                    "filled": False,
                    "net_pnl": 0.0,
                    "shares": 0,
                    "entry_price": None,
                    "exit_price": None,
                    "exit_reason": None,
                    "entry_ts": None,
                    "exit_ts": None,
                    "detail": "missing session open or range",
                }
                buy = target = stop = None
            else:
                buy = float(bracket["buy"])
                target = float(bracket["target"])
                stop = float(bracket["stop"])
                sim = None
        if not bars:
            sim = {
                "status": "no_bars",
                "path_verified": False,
                "filled": False,
                "net_pnl": 0.0,
                "shares": 0,
                "entry_price": None,
                "exit_price": None,
                "exit_reason": None,
                "entry_ts": None,
                "exit_ts": None,
                "detail": "no intraday bars",
            }
        elif sim is None and buy is not None and target is not None and stop is not None:
            sim = simulate_path_order(
                bars,
                buy=buy,
                target=target,
                stop=stop,
                session_date=day,
                notional=notional,
            )
        assert sim is not None
        conn.execute(
            """
            INSERT INTO near_miss_counterfactuals (
              session_date_et, ticker, cohort, rank, status, path_verified, filled,
              entry_price, exit_price, exit_reason, shares, net_pnl, entry_ts, exit_ts,
              bar_interval, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_date_et, ticker) DO UPDATE SET
              cohort = excluded.cohort,
              rank = excluded.rank,
              status = excluded.status,
              path_verified = excluded.path_verified,
              filled = excluded.filled,
              entry_price = excluded.entry_price,
              exit_price = excluded.exit_price,
              exit_reason = excluded.exit_reason,
              shares = excluded.shares,
              net_pnl = excluded.net_pnl,
              entry_ts = excluded.entry_ts,
              exit_ts = excluded.exit_ts,
              bar_interval = excluded.bar_interval,
              detail = excluded.detail,
              created_at = excluded.created_at
            """,
            (
                day,
                ticker,
                cohort,
                rank,
                sim["status"],
                1 if sim.get("path_verified") else 0,
                1 if sim.get("filled") else 0,
                sim.get("entry_price"),
                sim.get("exit_price"),
                sim.get("exit_reason"),
                sim.get("shares"),
                sim.get("net_pnl") or 0.0,
                sim.get("entry_ts"),
                sim.get("exit_ts"),
                interval,
                sim.get("detail"),
                now,
            ),
        )
        results.append({"ticker": ticker, "cohort": cohort, "rank": rank, **sim})
    after = _ledger_fingerprint(conn)
    return {
        "ok": True,
        "session_date_et": day,
        "count": len(results),
        "results": results,
        "isolated_from_paper_books": before == after,
        "auto_swap": False,
    }


def list_counterfactuals(
    conn: sqlite3.Connection,
    *,
    session_date: str | None = None,
    ticker: str | None = None,
) -> list[dict[str, Any]]:
    ensure_counterfactual_schema(conn)
    sql = "SELECT * FROM near_miss_counterfactuals WHERE 1=1"
    params: list[Any] = []
    if session_date:
        sql += " AND session_date_et = ?"
        params.append(session_date[:10])
    if ticker:
        sql += " AND ticker = ?"
        params.append(ticker.upper())
    sql += " ORDER BY session_date_et, rank IS NULL, rank, ticker"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]
