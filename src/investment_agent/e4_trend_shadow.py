"""E4 Higher-Low Trend ("Green Breather") paper shadow book.

Isolated from ``gate_approved`` and ``all_signals``. Paper fills only.
Entry is the next 5-minute bar's open after a green confirmation. Stop 1.00%,
target 1.50%, whole shares capped so planned stop risk is at most $50.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, time
from typing import Any, Callable
from zoneinfo import ZoneInfo

from investment_agent.account import get_setting, set_setting
from investment_agent.execution.market_calendar import next_trading_day
from investment_agent.execution.paper_ledger import (
    ACCOUNT_ALL,
    ACCOUNT_GATE,
    PAPER_STARTING_CASH,
    ensure_paper_schema,
    get_paper_balance,
    upsert_session_log,
)
from investment_agent.execution.paper_sim import SLIPPAGE_BPS_PER_SIDE, _adverse_price, _stop_hit
from investment_agent.finance import regulatory_sell_fee

ET = ZoneInfo("America/New_York")

ACCOUNT_E4 = "e4_trend_shadow"
E4_UNIVERSE_KEY = "e4_trend_shadow_universe"
E4_STARTING_CASH = PAPER_STARTING_CASH
E4_STOP_PCT = 1.00
E4_TARGET_PCT = 1.50
E4_MAX_STOP_RISK = 50.0
E4_MAX_TRADES = 2
E4_MAX_CONCURRENT = 2
E4_ENTRY_START = time(10, 0)
E4_ENTRY_END = time(12, 30)
E4_FLATTEN = time(15, 55)
E4_MIN_REWARD_RISK = 1.5
E4_MARKET_CLOSE = time(16, 0)
E4_TERMINAL_STATUSES = frozenset({"complete", "no_signal"})

E4_SQL = """
CREATE TABLE IF NOT EXISTS e4_shadow_trades (
  id INTEGER PRIMARY KEY,
  session_date_et TEXT NOT NULL,
  ticker TEXT NOT NULL,
  entry_ts TEXT,
  exit_ts TEXT,
  entry_price REAL,
  exit_price REAL,
  stop_price REAL,
  target_price REAL,
  shares INTEGER,
  exit_reason TEXT,
  net_pnl REAL,
  planned_risk_dollars REAL,
  reward_risk REAL,
  signal_json TEXT,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_e4_trades_session
  ON e4_shadow_trades(session_date_et, ticker);

CREATE TABLE IF NOT EXISTS e4_session_universes (
  session_date_et TEXT PRIMARY KEY,
  tickers_json TEXT NOT NULL,
  locked_at TEXT NOT NULL
);
"""


def ensure_e4_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(E4_SQL)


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


def _prepare_bars(bars: list[dict] | None, session_date: str) -> list[dict]:
    chosen = []
    for bar in bars or []:
        if bar.get("interpolated"):
            continue
        dt = _bar_dt(bar)
        if dt is None or dt.date().isoformat() != session_date[:10]:
            continue
        minutes = dt.hour * 60 + dt.minute
        if minutes < 9 * 60 + 30 or minutes >= 16 * 60:
            continue
        try:
            open_ = float(bar["open"])
            high = float(bar["high"])
            low = float(bar["low"])
            close = float(bar["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if min(open_, high, low, close) <= 0 or high < low:
            continue
        volume = bar.get("volume")
        try:
            vol = float(volume) if volume is not None else 0.0
        except (TypeError, ValueError):
            vol = 0.0
        chosen.append(
            {
                "ts": dt.isoformat(),
                "_dt": dt,
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": vol if vol > 0 else 1.0,
            }
        )
    chosen.sort(key=lambda bar: bar["_dt"])
    cum_pv = 0.0
    cum_v = 0.0
    for bar in chosen:
        typical = (bar["high"] + bar["low"] + bar["close"]) / 3.0
        cum_pv += typical * bar["volume"]
        cum_v += bar["volume"]
        bar["vwap"] = cum_pv / cum_v if cum_v else typical
    return chosen


def find_e4_signals(bars: list[dict], *, session_open: float | None = None) -> list[dict[str, Any]]:
    """Green-on-day, above a rising VWAP, 1–2 red 5m bars, green close through the prior high.

    The next bar contributes its timestamp and open only.
    """
    if len(bars) < 3:
        return []
    opened = float(session_open if session_open is not None else bars[0]["open"])
    signals = []
    for index in range(1, len(bars) - 1):
        bar = bars[index]
        clock = bar["_dt"].time()
        if clock < E4_ENTRY_START or clock > E4_ENTRY_END:
            continue
        nxt = bars[index + 1]
        if nxt["_dt"] <= bar["_dt"] or nxt["_dt"].time() > E4_ENTRY_END:
            continue
        if float(bar["close"]) <= float(bar["open"]):
            continue
        if float(bar["close"]) <= opened:
            continue
        vwap = float(bar["vwap"])
        prev_vwap = float(bars[index - 1]["vwap"])
        if float(bar["close"]) <= vwap or vwap <= prev_vwap:
            continue
        reds = 0
        cursor = index - 1
        while cursor >= 0 and reds < 3:
            prev = bars[cursor]
            if float(prev["close"]) < float(prev["open"]):
                reds += 1
                cursor -= 1
            else:
                break
        if reds < 1 or reds > 2:
            continue
        prior_red = bars[index - 1]
        if float(bar["close"]) <= float(prior_red["high"]):
            continue
        signals.append(
            {
                "confirmation_index": index,
                "entry_index": index + 1,
                "entry_ts": nxt["_dt"].isoformat(),
                "entry_open": float(nxt["open"]),
                "confirmation_ts": bar["_dt"].isoformat(),
                "session_open": opened,
                "vwap": vwap,
                "red_bars": reds,
            }
        )
    return signals


def _shares(entry: float, stop: float, notional: float) -> int:
    risk = float(entry) - float(stop)
    if entry <= 0 or risk <= 0 or notional <= 0:
        return 0
    by_cash = int(float(notional) / float(entry))
    by_risk = int(E4_MAX_STOP_RISK / risk)
    return max(0, min(by_cash, by_risk))


def _reward_risk(entry: float, stop: float, target: float) -> float:
    risk = float(entry) - float(stop)
    reward = float(target) - float(entry)
    if risk <= 0:
        return 0.0
    return reward / risk


def _exit_on_bar(bar: dict, *, stop: float, target: float, allow_target: bool, flatten: bool) -> tuple[float, str] | None:
    stop_hit = _stop_hit(bar, stop, "trade_through") or float(bar["open"]) < float(stop)
    target_hit = float(bar["high"]) > float(target)
    if stop_hit:
        raw = float(bar["open"]) if float(bar["open"]) < float(stop) else float(stop)
        return raw, "stop"
    if allow_target and target_hit:
        return float(target), "target"
    if flatten:
        return float(bar["close"]), "eod_flatten"
    return None


def simulate_e4_session(
    bars_by_ticker: dict[str, list[dict]],
    tickers: list[str],
    *,
    session_date: str,
    settled_cash: float,
    flatten_open: bool = True,
    max_trades: int = E4_MAX_TRADES,
    max_concurrent: int = E4_MAX_CONCURRENT,
) -> list[dict[str, Any]]:
    """Walk the session in time. At most two entries and two open positions."""
    prepared: dict[str, list[dict]] = {}
    signals: list[dict[str, Any]] = []
    for ticker in tickers:
        symbol = str(ticker).upper()
        bars = _prepare_bars(bars_by_ticker.get(symbol) or bars_by_ticker.get(ticker), session_date)
        if not bars:
            continue
        prepared[symbol] = bars
        for signal in find_e4_signals(bars):
            signal = {**signal, "ticker": symbol}
            signals.append(signal)
    by_entry = {(item["ticker"], item["entry_index"]): item for item in signals}
    events: list[tuple[datetime, str, int]] = []
    for symbol, bars in prepared.items():
        for index, bar in enumerate(bars):
            events.append((bar["_dt"], symbol, index))
    events.sort(key=lambda item: (item[0], tickers.index(item[1]) if item[1] in tickers else 99, item[1]))

    settled = float(settled_cash)
    reserved = 0.0
    open_positions: dict[str, dict[str, Any]] = {}
    closed: list[dict[str, Any]] = []
    entries = 0

    def _close(pos: dict[str, Any], raw: float, reason: str, bar: dict) -> None:
        nonlocal settled, reserved
        exit_px = _adverse_price(raw, "sell", SLIPPAGE_BPS_PER_SIDE)
        fee = regulatory_sell_fee(
            int(pos["shares"]),
            int(pos["shares"]) * exit_px,
            session_date=session_date,
        )
        net = round(int(pos["shares"]) * (exit_px - float(pos["entry_price"])) - fee, 2)
        reserved -= float(pos["cost"])
        settled -= float(pos["cost"])
        closed.append(
            {
                **pos,
                "exit_price": exit_px,
                "exit_ts": bar["_dt"].isoformat(),
                "exit_reason": reason,
                "net_pnl": net,
                "sell_fee": fee,
            }
        )
        del open_positions[pos["ticker"]]

    for _dt, symbol, index in events:
        bar = prepared[symbol][index]
        pos = open_positions.get(symbol)
        if pos is not None and pos["entry_index"] < index:
            flatten = bool(bar["_dt"].time() >= E4_FLATTEN)
            decision = _exit_on_bar(
                bar,
                stop=float(pos["stop_price"]),
                target=float(pos["target_price"]),
                allow_target=True,
                flatten=flatten,
            )
            if decision is None and flatten_open and index == len(prepared[symbol]) - 1 and bar["_dt"].time() >= time(15, 0):
                decision = (float(bar["close"]), "eod_flatten")
            if decision is not None:
                _close(pos, decision[0], decision[1], bar)
        signal = by_entry.get((symbol, index))
        if signal is None or symbol in open_positions:
            continue
        if entries >= max_trades or len(open_positions) >= max_concurrent:
            continue
        entry = float(signal["entry_open"])
        stop = entry * (1.0 - E4_STOP_PCT / 100.0)
        target = entry * (1.0 + E4_TARGET_PCT / 100.0)
        ratio = _reward_risk(entry, stop, target)
        if ratio + 1e-9 < E4_MIN_REWARD_RISK:
            continue
        available = settled - reserved
        shares = _shares(entry, stop, available)
        slipped = _adverse_price(entry, "buy", SLIPPAGE_BPS_PER_SIDE)
        while shares > 0 and shares * slipped > available + 1e-6:
            shares -= 1
        if shares < 1:
            continue
        planned_risk = shares * (entry - stop)
        if planned_risk - 1e-6 > E4_MAX_STOP_RISK:
            continue
        cost = shares * slipped
        reserved += cost
        entries += 1
        position = {
            "ticker": symbol,
            "shares": shares,
            "entry_price": slipped,
            "planned_entry": entry,
            "stop_price": stop,
            "target_price": target,
            "entry_ts": bar["_dt"].isoformat(),
            "entry_index": index,
            "planned_risk_dollars": round(planned_risk, 4),
            "reward_risk": round(ratio, 4),
            "cost": cost,
            "signal_json": {
                "confirmation_ts": signal["confirmation_ts"],
                "red_bars": signal["red_bars"],
                "vwap": signal["vwap"],
                "session_open": signal["session_open"],
            },
        }
        open_positions[symbol] = position
        # Entry bar: a stop is taken. A target on this bar is not a win.
        if _stop_hit(bar, stop, "trade_through") or float(bar["open"]) < stop:
            raw = float(bar["open"]) if float(bar["open"]) < stop else stop
            _close(position, raw, "stop", bar)

    if flatten_open:
        for symbol, pos in list(open_positions.items()):
            last = prepared[symbol][-1]
            _close(pos, float(last["close"]), "eod_flatten", last)
    else:
        for pos in open_positions.values():
            last = prepared[pos["ticker"]][-1]
            closed.append(
                {
                    **pos,
                    "exit_price": None,
                    "exit_ts": None,
                    "exit_reason": "open",
                    "net_pnl": None,
                    "mark_price": float(last["close"]),
                    "sell_fee": 0.0,
                }
            )
    closed.sort(key=lambda row: (row["entry_ts"], row["ticker"]))
    return closed


def _clean_e4_tickers(tickers: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for ticker in tickers or []:
        symbol = str(ticker or "").upper().strip()
        if symbol and symbol not in seen:
            seen.add(symbol)
            cleaned.append(symbol)
        if len(cleaned) >= 5:
            break
    return cleaned


def load_e4_session_universe(conn: sqlite3.Connection, session_date: str) -> list[str]:
    """Return the Top-5 locked for ``session_date``, or an empty list."""
    ensure_e4_schema(conn)
    row = conn.execute(
        "SELECT tickers_json FROM e4_session_universes WHERE session_date_et = ?",
        (session_date[:10],),
    ).fetchone()
    if row is None:
        return []
    raw = row["tickers_json"] if isinstance(row, sqlite3.Row) else row[0]
    try:
        payload = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    tickers = payload.get("tickers") if isinstance(payload, dict) else payload
    if not isinstance(tickers, list):
        return []
    return _clean_e4_tickers(tickers)


def lock_e4_session_universe(
    conn: sqlite3.Connection,
    tickers: list[str],
    *,
    session_date: str,
) -> list[str]:
    """Persist the first non-empty Top-5 for ``session_date``. Later calls reuse it."""
    ensure_e4_schema(conn)
    existing = load_e4_session_universe(conn, session_date)
    if existing:
        return existing
    cleaned = _clean_e4_tickers(tickers)
    if not cleaned:
        return []
    conn.execute(
        """
        INSERT OR IGNORE INTO e4_session_universes (session_date_et, tickers_json, locked_at)
        VALUES (?, ?, ?)
        """,
        (session_date[:10], json.dumps(cleaned), _now()),
    )
    return load_e4_session_universe(conn, session_date) or cleaned


def load_e4_universe(conn: sqlite3.Connection) -> list[str]:
    raw = get_setting(conn, E4_UNIVERSE_KEY, "")
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return []
    tickers = payload.get("tickers") if isinstance(payload, dict) else payload
    if not isinstance(tickers, list):
        return []
    out = []
    seen: set[str] = set()
    for ticker in tickers:
        symbol = str(ticker or "").upper().strip()
        if symbol and symbol not in seen:
            seen.add(symbol)
            out.append(symbol)
    return out[:5]


def save_e4_universe(conn: sqlite3.Connection, tickers: list[str], *, session_date: str) -> list[str]:
    cleaned = _clean_e4_tickers(tickers)
    set_setting(
        conn,
        E4_UNIVERSE_KEY,
        json.dumps({"session_date": session_date[:10], "tickers": cleaned}),
    )
    return cleaned


def list_e4_trades(conn: sqlite3.Connection, *, session_date: str | None = None) -> list[dict[str, Any]]:
    ensure_e4_schema(conn)
    if session_date:
        rows = conn.execute(
            """
            SELECT * FROM e4_shadow_trades
            WHERE session_date_et = ?
            ORDER BY entry_ts, ticker
            """,
            (session_date[:10],),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM e4_shadow_trades ORDER BY session_date_et, entry_ts, ticker"
        ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["signal"] = json.loads(item.get("signal_json") or "{}")
        except json.JSONDecodeError:
            item["signal"] = {}
        out.append(item)
    return out


def _replay_cash(trades: list[dict[str, Any]], *, as_of: str | None = None) -> dict[str, float]:
    settled = float(E4_STARTING_CASH)
    lots: list[tuple[str, float]] = []
    for trade in trades:
        if trade.get("exit_reason") == "open" or trade.get("net_pnl") is None:
            continue
        day = str(trade["session_date_et"])[:10]
        if as_of and day > as_of:
            continue
        still = []
        for settle_on, amount in lots:
            if settle_on <= day:
                settled += amount
            else:
                still.append((settle_on, amount))
        lots = still
        shares = int(trade["shares"] or 0)
        entry_px = float(trade["entry_price"])
        exit_px = float(trade["exit_price"])
        fee = regulatory_sell_fee(shares, shares * exit_px, session_date=day)
        settled -= shares * entry_px
        lots.append((next_trading_day(day).isoformat(), shares * exit_px - fee))
    if as_of:
        still = []
        for settle_on, amount in lots:
            if settle_on <= as_of:
                settled += amount
            else:
                still.append((settle_on, amount))
        lots = still
    unsettled = sum(amount for _day, amount in lots)
    return {
        "settled_cash": round(settled, 2),
        "unsettled_cash": round(unsettled, 2),
        "equity": round(settled + unsettled, 2),
    }


def _ensure_e4_account(conn: sqlite3.Connection) -> None:
    ensure_paper_schema(conn)
    now = _now()
    conn.execute(
        """
        INSERT OR IGNORE INTO paper_accounts (name, starting_cash, created_at)
        VALUES (?, ?, ?)
        """,
        (ACCOUNT_E4, float(E4_STARTING_CASH), now),
    )
    row = conn.execute(
        "SELECT account_name FROM paper_balances WHERE account_name = ?",
        (ACCOUNT_E4,),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO paper_balances
              (account_name, settled_cash, unsettled_cash, equity, updated_at)
            VALUES (?, ?, 0, ?, ?)
            """,
            (ACCOUNT_E4, float(E4_STARTING_CASH), float(E4_STARTING_CASH), now),
        )


def persist_e4_session(
    conn: sqlite3.Connection,
    *,
    session_date: str,
    trades: list[dict[str, Any]],
) -> dict[str, Any]:
    """Replace this session's E4 rows and rebuild only the E4 cash balance."""
    ensure_e4_schema(conn)
    _ensure_e4_account(conn)
    day = session_date[:10]
    now = _now()
    conn.execute("DELETE FROM e4_shadow_trades WHERE session_date_et = ?", (day,))
    for trade in trades:
        conn.execute(
            """
            INSERT INTO e4_shadow_trades (
              session_date_et, ticker, entry_ts, exit_ts, entry_price, exit_price,
              stop_price, target_price, shares, exit_reason, net_pnl,
              planned_risk_dollars, reward_risk, signal_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                day,
                trade["ticker"],
                trade.get("entry_ts"),
                trade.get("exit_ts"),
                trade.get("entry_price"),
                trade.get("exit_price"),
                trade.get("stop_price"),
                trade.get("target_price"),
                trade.get("shares"),
                trade.get("exit_reason"),
                trade.get("net_pnl"),
                trade.get("planned_risk_dollars"),
                trade.get("reward_risk"),
                json.dumps(trade.get("signal_json") or {}),
                now,
            ),
        )
    stored = list_e4_trades(conn)
    cash = _replay_cash(stored)
    conn.execute(
        """
        UPDATE paper_balances
        SET settled_cash = ?, unsettled_cash = ?, equity = ?, updated_at = ?
        WHERE account_name = ?
        """,
        (cash["settled_cash"], cash["unsettled_cash"], cash["equity"], now, ACCOUNT_E4),
    )
    conn.execute("DELETE FROM paper_fills WHERE account_name = ?", (ACCOUNT_E4,))
    conn.execute("DELETE FROM paper_unsettled WHERE account_name = ?", (ACCOUNT_E4,))
    for trade in stored:
        if trade.get("exit_reason") == "open" or trade.get("net_pnl") is None:
            continue
        trade_day = str(trade["session_date_et"])[:10]
        shares = int(trade["shares"])
        exit_px = float(trade["exit_price"])
        fee = regulatory_sell_fee(shares, shares * exit_px, session_date=trade_day)
        conn.execute(
            """
            INSERT INTO paper_fills
              (account_name, session_date_et, ticker, side, qty, price, fee, filled_at)
            VALUES (?, ?, ?, 'buy', ?, ?, 0, ?)
            """,
            (
                ACCOUNT_E4,
                trade_day,
                trade["ticker"],
                float(shares),
                float(trade["entry_price"]),
                trade.get("entry_ts") or now,
            ),
        )
        conn.execute(
            """
            INSERT INTO paper_fills
              (account_name, session_date_et, ticker, side, qty, price, fee, filled_at)
            VALUES (?, ?, ?, 'sell', ?, ?, ?, ?)
            """,
            (
                ACCOUNT_E4,
                trade_day,
                trade["ticker"],
                float(shares),
                exit_px,
                fee,
                trade.get("exit_ts") or now,
            ),
        )
    # Open unsettled lots from the replay, recomputed directly.
    settled = float(E4_STARTING_CASH)
    lots: list[tuple[str, float, str]] = []
    for trade in stored:
        if trade.get("exit_reason") == "open" or trade.get("net_pnl") is None:
            continue
        trade_day = str(trade["session_date_et"])[:10]
        remain = []
        for settle_on, amount, origin in lots:
            if settle_on <= trade_day:
                settled += amount
            else:
                remain.append((settle_on, amount, origin))
        lots = remain
        shares = int(trade["shares"])
        exit_px = float(trade["exit_price"])
        fee = regulatory_sell_fee(shares, shares * exit_px, session_date=trade_day)
        settled -= shares * float(trade["entry_price"])
        lots.append((next_trading_day(trade_day).isoformat(), shares * exit_px - fee, trade_day))
    for settle_on, amount, origin in lots:
        conn.execute(
            """
            INSERT INTO paper_unsettled
              (account_name, amount, from_session_date_et, settle_on_et, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (ACCOUNT_E4, amount, origin, settle_on, now),
        )
    closed = [trade for trade in trades if trade.get("exit_reason") not in (None, "open")]
    net = round(sum(float(trade["net_pnl"] or 0) for trade in closed), 2)
    first = trades[0] if trades else None
    if not trades:
        status = "no_signal"
    elif any(trade.get("exit_reason") == "open" for trade in trades):
        status = "in_progress"
    else:
        status = "complete"
    upsert_session_log(
        conn,
        {
            "session_date_et": day,
            "account_name": ACCOUNT_E4,
            "ticker": None if first is None else first.get("ticker"),
            "allow_trade": 1,
            "status": status,
            "scenario": "e4_trend_shadow",
            "filled": bool(closed),
            "fill_ts": None if not closed else closed[0].get("entry_ts"),
            "exit_ts": None if not closed else closed[-1].get("exit_ts"),
            "exit_reason": None if not closed else closed[-1].get("exit_reason"),
            "entry_price": None if not closed else closed[0].get("entry_price"),
            "exit_price": None if not closed else closed[-1].get("exit_price"),
            "shares": None if not closed else closed[0].get("shares"),
            "deploy": None if not closed else round(float(closed[0]["shares"]) * float(closed[0]["entry_price"]), 2),
            "net_pnl": net,
            "settled_cash_before": None,
            "settled_cash_after": cash["settled_cash"],
            "equity_after": cash["equity"],
            "detail": f"e4_trend_shadow trades={len(closed)}",
            "payload_json": {"trades": len(closed), "net_pnl": net},
        },
    )
    return {"ok": True, "session_date_et": day, "trades": len(trades), "net_pnl": net, "balance": cash}


def e4_report(conn: sqlite3.Connection) -> dict[str, Any]:
    """Win rate, profit factor, drawdown, and principal curve. Read-only aside from schema."""
    ensure_e4_schema(conn)
    trades = [row for row in list_e4_trades(conn) if row.get("exit_reason") not in (None, "open") and row.get("net_pnl") is not None]
    wins = [row for row in trades if float(row["net_pnl"]) > 0]
    losses = [row for row in trades if float(row["net_pnl"]) < 0]
    gross_win = sum(float(row["net_pnl"]) for row in wins)
    gross_loss = abs(sum(float(row["net_pnl"]) for row in losses))
    profit_factor = None if gross_loss <= 0 else round(gross_win / gross_loss, 4)
    win_rate = None if not trades else round(len(wins) / len(trades), 4)
    equity = float(E4_STARTING_CASH)
    peak = equity
    max_dd = 0.0
    curve = [{"label": "start", "equity": equity, "net_pnl": 0.0}]
    by_day: dict[str, float] = {}
    for trade in trades:
        by_day[str(trade["session_date_et"])[:10]] = by_day.get(str(trade["session_date_et"])[:10], 0.0) + float(trade["net_pnl"])
    for day in sorted(by_day):
        equity = round(equity + by_day[day], 2)
        peak = max(peak, equity)
        if peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak * 100.0)
        curve.append({"label": day, "equity": equity, "net_pnl": round(by_day[day], 2)})
    balance = None
    row = conn.execute(
        "SELECT settled_cash, unsettled_cash, equity FROM paper_balances WHERE account_name = ?",
        (ACCOUNT_E4,),
    ).fetchone()
    if row is not None:
        balance = dict(row)
    today = datetime.now(ET).date().isoformat()
    return {
        "ok": True,
        "account": ACCOUNT_E4,
        "paper_only": True,
        "execution_live": 0,
        "starting_equity": E4_STARTING_CASH,
        "equity": equity,
        "balance": balance,
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "max_drawdown_pct": round(max_dd, 4),
        "total_net_pnl": round(sum(float(row["net_pnl"]) for row in trades), 2) if trades else 0.0,
        "curve": curve,
        "universe": load_e4_universe(conn),
        "recent_trades": trades[-20:],
        "today": [row for row in trades if str(row["session_date_et"])[:10] == today],
        "geometry": {
            "stop_pct": E4_STOP_PCT,
            "target_pct": E4_TARGET_PCT,
            "max_stop_risk_dollars": E4_MAX_STOP_RISK,
            "max_trades_per_day": E4_MAX_TRADES,
            "max_concurrent": E4_MAX_CONCURRENT,
            "slippage_bps_per_side": SLIPPAGE_BPS_PER_SIDE,
        },
    }


def _default_fetch(ticker: str, session_date: str) -> list[dict]:
    try:
        from investment_agent.providers.yfinance_bars import get_intraday_bars

        raw = get_intraday_bars(ticker, lookback_days=10, interval="5m")
    except Exception:
        return []
    day = session_date[:10]
    return [bar for bar in raw if str(bar.get("date") or bar.get("ts") or "")[:10] == day]


def _as_et(when: datetime | None) -> datetime:
    current = when or datetime.now(ET)
    if current.tzinfo is None:
        return current.replace(tzinfo=ET)
    return current.astimezone(ET)


def _after_e4_close(session_date: str, as_of_et: datetime | None) -> bool:
    when = _as_et(as_of_et)
    day = date.fromisoformat(session_date[:10])
    if when.date() > day:
        return True
    return when.date() == day and when.time() >= E4_MARKET_CLOSE


def _open_e4_trade_count(conn: sqlite3.Connection, session_date: str) -> int:
    row = conn.execute(
        """
        SELECT COUNT(*) AS n FROM e4_shadow_trades
        WHERE session_date_et = ?
          AND (exit_reason = 'open' OR net_pnl IS NULL)
        """,
        (session_date[:10],),
    ).fetchone()
    if row is None:
        return 0
    if isinstance(row, sqlite3.Row):
        return int(row["n"] or 0)
    return int(row[0] or 0)


def e4_session_is_frozen(
    conn: sqlite3.Connection,
    session_date: str,
    *,
    as_of_et: datetime | None = None,
) -> bool:
    """True when this E4 day already finalized after the close and has no open rows."""
    from investment_agent.execution.paper_ledger import get_session_log

    ensure_e4_schema(conn)
    day = session_date[:10]
    if not _after_e4_close(day, as_of_et):
        return False
    log = get_session_log(conn, day, ACCOUNT_E4)
    if not log or str(log.get("status") or "") not in E4_TERMINAL_STATUSES:
        return False
    return _open_e4_trade_count(conn, day) == 0


def _other_books_equity(conn: sqlite3.Connection) -> dict[str, float]:
    gate: dict[str, float] = {}
    for name in (ACCOUNT_GATE, ACCOUNT_ALL):
        try:
            gate[name] = get_paper_balance(conn, name)["equity"]
        except AssertionError:
            continue
    return gate


def _frozen_e4_session_summary(
    conn: sqlite3.Connection,
    *,
    session_date: str,
) -> dict[str, Any]:
    """Return the stored E4 day without deleting trades or rewriting fills."""
    from investment_agent.execution.paper_ledger import get_session_log

    day = session_date[:10]
    trades = list_e4_trades(conn, session_date=day)
    universe = load_e4_session_universe(conn, day) or load_e4_universe(conn)
    log = get_session_log(conn, day, ACCOUNT_E4) or {}
    closed = [row for row in trades if row.get("exit_reason") not in (None, "open")]
    net = round(sum(float(row["net_pnl"] or 0) for row in closed), 2)
    try:
        balance = get_paper_balance(conn, ACCOUNT_E4)
    except AssertionError:
        balance = _replay_cash(list_e4_trades(conn))
    stored = {
        "ok": True,
        "session_date_et": day,
        "trades": len(trades),
        "net_pnl": float(log["net_pnl"]) if log.get("net_pnl") is not None else net,
        "balance": {
            "settled_cash": float(balance.get("settled_cash") or 0),
            "unsettled_cash": float(balance.get("unsettled_cash") or 0),
            "equity": float(balance.get("equity") or 0),
        },
        "frozen": True,
    }
    return {
        "ok": True,
        "skipped": False,
        "frozen": True,
        "reason": "session_frozen",
        "account": ACCOUNT_E4,
        "paper_only": True,
        "execution_live": 0,
        "session_date_et": day,
        "universe": universe,
        "trades": trades,
        "persist": stored,
        "other_books_equity": _other_books_equity(conn),
        "report": e4_report(conn),
    }


def run_e4_trend_shadow_for_session(
    conn: sqlite3.Connection,
    *,
    session_date_et: str,
    bars_by_ticker: dict[str, list[dict]] | None = None,
    as_of_et: datetime | None = None,
    force_complete: bool = False,
    force: bool = False,
    fetch_bars: Callable[[str, str], list[dict]] | None = None,
) -> dict[str, Any]:
    """Simulate and store one E4 session. Never sends a broker order.

    A finalized session after 16:00 ET is frozen: later ticks return the stored
    summary and do not rewrite trades, fills, or balances. Pass ``force=True``
    only for an intentional manual backfill or test.
    """
    from investment_agent.risk_engine import is_kill_switch_active

    if is_kill_switch_active(conn):
        return {"ok": False, "skipped": True, "reason": "kill_switch_active", "account": ACCOUNT_E4}
    ensure_e4_schema(conn)
    day = session_date_et[:10]
    if not force and e4_session_is_frozen(conn, day, as_of_et=as_of_et):
        return _frozen_e4_session_summary(conn, session_date=day)
    universe = load_e4_session_universe(conn, day)
    if not universe:
        universe = load_e4_universe(conn)
        if universe:
            universe = lock_e4_session_universe(conn, universe, session_date=day)
    if not universe:
        return {"ok": True, "skipped": True, "reason": "no_universe", "account": ACCOUNT_E4, "paper_only": True}
    if bars_by_ticker is None:
        fetcher = fetch_bars or _default_fetch
        bars_by_ticker = {ticker: fetcher(ticker, day) for ticker in universe}
    prior = [row for row in list_e4_trades(conn) if str(row["session_date_et"])[:10] < day and row.get("net_pnl") is not None]
    morning = _replay_cash(prior, as_of=day)
    when = as_of_et or datetime.now(ET)
    flatten = bool(force_complete or when.time() >= E4_FLATTEN)
    trades = simulate_e4_session(
        bars_by_ticker,
        universe,
        session_date=day,
        settled_cash=float(morning["settled_cash"]),
        flatten_open=flatten,
    )
    for trade in trades:
        trade["session_date_et"] = day
    stored = persist_e4_session(conn, session_date=day, trades=trades)
    return {
        "ok": True,
        "skipped": False,
        "frozen": False,
        "account": ACCOUNT_E4,
        "paper_only": True,
        "execution_live": 0,
        "session_date_et": day,
        "universe": universe,
        "trades": trades,
        "persist": stored,
        "other_books_equity": _other_books_equity(conn),
        "report": e4_report(conn),
    }
