"""Internal paper ledger (no broker). Dual books: gate_approved + all_signals.

Settlement model (cash / unlevered):
  - Buys spend settled_cash.
  - Same-day sale proceeds go to unsettled_cash with settle_on = next trading day (T+1).
  - Before each session, unsettled rows with settle_on <= today move into settled_cash.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# December 2026 paper → January 2027 live: size twin books at the planned
# $15k Robinhood seed so fills/targets match go-live (~1.50% → ~$225/trade).
PAPER_STARTING_CASH = 15_000.0
PAPER_TOPUP_NOTE = "dec_2026_scale_to_15k"
ACCOUNT_GATE = "gate_approved"
ACCOUNT_ALL = "all_signals"
PAPER_ACCOUNTS = (ACCOUNT_GATE, ACCOUNT_ALL)

PAPER_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS paper_accounts (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  starting_cash REAL NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_balances (
  account_name TEXT NOT NULL PRIMARY KEY,
  settled_cash REAL NOT NULL,
  unsettled_cash REAL NOT NULL DEFAULT 0,
  equity REAL NOT NULL,
  updated_at TEXT NOT NULL,
  FOREIGN KEY (account_name) REFERENCES paper_accounts(name)
);

CREATE TABLE IF NOT EXISTS paper_unsettled (
  id INTEGER PRIMARY KEY,
  account_name TEXT NOT NULL,
  amount REAL NOT NULL,
  from_session_date_et TEXT NOT NULL,
  settle_on_et TEXT NOT NULL,
  created_at TEXT NOT NULL,
  settled_at TEXT,
  FOREIGN KEY (account_name) REFERENCES paper_accounts(name)
);

CREATE INDEX IF NOT EXISTS idx_paper_unsettled_open
  ON paper_unsettled(account_name, settle_on_et) WHERE settled_at IS NULL;

CREATE TABLE IF NOT EXISTS paper_session_logs (
  id INTEGER PRIMARY KEY,
  session_date_et TEXT NOT NULL,
  account_name TEXT NOT NULL,
  ticker TEXT,
  allow_trade INTEGER,
  ma_score INTEGER,
  day_gate_mode TEXT,
  status TEXT NOT NULL,
  scenario TEXT,
  filled INTEGER NOT NULL DEFAULT 0,
  fill_ts TEXT,
  exit_ts TEXT,
  exit_reason TEXT,
  entry_price REAL,
  exit_price REAL,
  shares INTEGER,
  deploy REAL,
  net_pnl REAL,
  settled_cash_before REAL,
  settled_cash_after REAL,
  equity_after REAL,
  detail TEXT,
  payload_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(session_date_et, account_name),
  FOREIGN KEY (account_name) REFERENCES paper_accounts(name)
);

CREATE INDEX IF NOT EXISTS idx_paper_session_logs_date
  ON paper_session_logs(session_date_et DESC);

CREATE TABLE IF NOT EXISTS paper_fills (
  id INTEGER PRIMARY KEY,
  account_name TEXT NOT NULL,
  session_date_et TEXT NOT NULL,
  ticker TEXT NOT NULL,
  side TEXT NOT NULL,
  qty REAL NOT NULL,
  price REAL NOT NULL,
  fee REAL NOT NULL DEFAULT 0,
  filled_at TEXT NOT NULL,
  FOREIGN KEY (account_name) REFERENCES paper_accounts(name)
);
"""


def _now_et_iso() -> str:
    return datetime.now(ET).replace(microsecond=0).isoformat()


def ensure_paper_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(PAPER_TABLES_SQL)


def ensure_paper_accounts(
    conn: sqlite3.Connection,
    *,
    starting_cash: float = PAPER_STARTING_CASH,
) -> None:
    ensure_paper_schema(conn)
    now = _now_et_iso()
    for name in PAPER_ACCOUNTS:
        conn.execute(
            """
            INSERT OR IGNORE INTO paper_accounts (name, starting_cash, created_at)
            VALUES (?, ?, ?)
            """,
            (name, float(starting_cash), now),
        )
        row = conn.execute(
            "SELECT account_name FROM paper_balances WHERE account_name = ?",
            (name,),
        ).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO paper_balances
                  (account_name, settled_cash, unsettled_cash, equity, updated_at)
                VALUES (?, ?, 0, ?, ?)
                """,
                (name, float(starting_cash), float(starting_cash), now),
            )
    # Auto-heal zeroed virgin books (no fills) so risk 1% cap is not $0.
    repair_virgin_paper_cash(conn, starting_cash=starting_cash, auto=True)


def count_paper_fills(conn: sqlite3.Connection, account_name: str | None = None) -> int:
    """Count buy fills (one per round-trip buy leg) for virgin-book detection."""
    ensure_paper_schema(conn)
    if account_name:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n FROM paper_fills
            WHERE account_name = ? AND side = 'buy'
            """,
            (account_name,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM paper_fills WHERE side = 'buy'"
        ).fetchone()
    return int(row["n"] if row else 0)


def repair_virgin_paper_cash(
    conn: sqlite3.Connection,
    *,
    starting_cash: float = PAPER_STARTING_CASH,
    force: bool = False,
    auto: bool = False,
) -> dict[str, Any]:
    """Restore paper books to starting settled cash when there are no fills.

    Intended case: accounts exist but settled_cash was zeroed somehow while
    no paper round-trip has ever filled — risk then reports
    \"1.0% cap ($0)\" and blocks every candidate.

    - force=False (default): only repair an account if it has zero buy fills
      AND total cash (settled+unsettled) is below $1.
    - force=True: reset both books to starting_cash even if cash looks fine,
      but still refuse if any buy fills exist (use a dedicated wipe tool later).
    - auto=True: quieter path used from ensure_paper_accounts.
    """
    ensure_paper_schema(conn)
    now = _now_et_iso()
    start = float(starting_cash)
    repaired: list[str] = []
    skipped: list[dict[str, Any]] = []

    for name in PAPER_ACCOUNTS:
        fills = count_paper_fills(conn, name)
        bal_row = conn.execute(
            """
            SELECT settled_cash, unsettled_cash, equity
            FROM paper_balances WHERE account_name = ?
            """,
            (name,),
        ).fetchone()
        if bal_row is None:
            conn.execute(
                """
                INSERT INTO paper_balances
                  (account_name, settled_cash, unsettled_cash, equity, updated_at)
                VALUES (?, ?, 0, ?, ?)
                """,
                (name, start, start, now),
            )
            repaired.append(name)
            continue

        settled = float(bal_row["settled_cash"])
        unsettled = float(bal_row["unsettled_cash"])
        total = settled + unsettled

        if fills > 0:
            skipped.append(
                {
                    "account_name": name,
                    "reason": "has_fills",
                    "fills": fills,
                    "settled_cash": settled,
                    "unsettled_cash": unsettled,
                }
            )
            continue

        needs = force or total < 1.0
        if not needs:
            skipped.append(
                {
                    "account_name": name,
                    "reason": "cash_ok",
                    "settled_cash": settled,
                    "unsettled_cash": unsettled,
                }
            )
            continue

        # Drop orphan unsettled rows for virgin books so equity matches starting cash.
        conn.execute(
            "DELETE FROM paper_unsettled WHERE account_name = ? AND settled_at IS NULL",
            (name,),
        )
        conn.execute(
            """
            UPDATE paper_balances
            SET settled_cash = ?, unsettled_cash = 0, equity = ?, updated_at = ?
            WHERE account_name = ?
            """,
            (start, start, now, name),
        )
        conn.execute(
            """
            UPDATE paper_accounts SET starting_cash = ? WHERE name = ?
            """,
            (start, name),
        )
        repaired.append(name)

    # Risk / Account tabs must use the paper ledger, not an empty journal.
    from investment_agent.execution.ops_audit import (
        LEDGER_SOURCE_PAPER,
        get_ledger_source,
        set_ledger_source,
    )

    src_before = get_ledger_source(conn)
    src_after = src_before
    if src_before != LEDGER_SOURCE_PAPER:
        src_after = set_ledger_source(conn, LEDGER_SOURCE_PAPER)

    balances: dict[str, Any] = {}
    for name in PAPER_ACCOUNTS:
        row = conn.execute(
            """
            SELECT account_name, settled_cash, unsettled_cash, equity, updated_at
            FROM paper_balances WHERE account_name = ?
            """,
            (name,),
        ).fetchone()
        balances[name] = dict(row) if row else {
            "account_name": name,
            "settled_cash": 0.0,
            "unsettled_cash": 0.0,
            "equity": 0.0,
        }

    return {
        "ok": True,
        "starting_cash": start,
        "repaired": repaired,
        "skipped": skipped,
        "ledger_source_before": src_before,
        "ledger_source_after": src_after,
        "auto": auto,
        "force": force,
        "balances": balances,
    }


def top_up_paper_books_to_target(
    conn: sqlite3.Connection,
    *,
    target_equity: float = PAPER_STARTING_CASH,
    note: str = PAPER_TOPUP_NOTE,
) -> dict[str, Any]:
    """Credit settled cash so each book's equity reaches ``target_equity``.

    Preserves fills, session logs, and unsettled rows. Only raises cash (and
    ``starting_cash`` by the same credit) so Oct–Nov history stays coherent.
    Idempotent: books already at/above target are left alone.
    """
    ensure_paper_schema(conn)
    ensure_paper_accounts(conn, starting_cash=float(target_equity))
    now = _now_et_iso()
    target = float(target_equity)
    if target <= 0:
        raise ValueError("target_equity must be positive")
    results: dict[str, Any] = {
        "ok": True,
        "target_equity": target,
        "note": str(note or PAPER_TOPUP_NOTE),
        "books": {},
    }
    for name in PAPER_ACCOUNTS:
        bal = get_paper_balance(conn, name)
        settled = float(bal["settled_cash"])
        unsettled = float(bal["unsettled_cash"])
        equity = float(bal["equity"])
        # Prefer settled+unsettled if equity row is stale.
        cash_total = settled + unsettled
        basis_equity = max(equity, cash_total)
        fill_n = count_paper_fills(conn, name)
        acct = conn.execute(
            "SELECT starting_cash FROM paper_accounts WHERE name = ?",
            (name,),
        ).fetchone()
        starting = float(acct["starting_cash"] if acct else PAPER_STARTING_CASH)

        if basis_equity + 0.005 >= target:
            results["books"][name] = {
                "status": "already_at_or_above",
                "equity": round(basis_equity, 2),
                "settled_cash": round(settled, 2),
                "unsettled_cash": round(unsettled, 2),
                "starting_cash": round(starting, 2),
                "fill_count": fill_n,
            }
            continue

        credit = round(target - basis_equity, 2)
        new_settled = round(settled + credit, 2)
        new_equity = round(basis_equity + credit, 2)
        new_starting = round(starting + credit, 2)
        conn.execute(
            """
            UPDATE paper_balances
            SET settled_cash = ?, equity = ?, updated_at = ?
            WHERE account_name = ?
            """,
            (new_settled, new_equity, now, name),
        )
        conn.execute(
            "UPDATE paper_accounts SET starting_cash = ? WHERE name = ?",
            (new_starting, name),
        )
        results["books"][name] = {
            "status": "topped_up",
            "credit": credit,
            "from_equity": round(basis_equity, 2),
            "to_equity": round(new_equity, 2),
            "settled_cash": new_settled,
            "unsettled_cash": round(unsettled, 2),
            "starting_cash": new_starting,
            "fill_count": fill_n,
            "note": str(note or PAPER_TOPUP_NOTE),
        }
    return results


def get_paper_balance(conn: sqlite3.Connection, account_name: str) -> dict[str, Any]:
    ensure_paper_accounts(conn)
    row = conn.execute(
        """
        SELECT account_name, settled_cash, unsettled_cash, equity, updated_at
        FROM paper_balances WHERE account_name = ?
        """,
        (account_name,),
    ).fetchone()
    assert row is not None
    return dict(row)


def purge_eval_sim_pollution(
    conn: sqlite3.Connection,
    *,
    starting_cash: float = PAPER_STARTING_CASH,
) -> dict[str, Any]:
    """Remove fake eval race-sim trades that landed on the live paper ledger.

    Older ``eval_unattended_full_mac.sh`` runs used throwaway date 2099-01-02 /
    ticker SIM against the real DB and only deleted session logs — leaving
    fills + unsettled rows with settle_on in 2099, which pins almost all cash
    as unsettled forever and collapses the 1% risk cap.

    Current eval uses a temp DB; this cleans residual pollution and restores
    starting cash when no *real* (non-eval) buy fills remain.
    """
    ensure_paper_schema(conn)
    now = _now_et_iso()
    start = float(starting_cash)

    unsettled_n = conn.execute(
        """
        DELETE FROM paper_unsettled
        WHERE from_session_date_et LIKE '2099-%'
           OR (from_session_date_et = '2099-01-02')
        """
    ).rowcount
    # SQLite rowcount can be -1; normalize
    unsettled_deleted = max(int(unsettled_n or 0), 0)

    fills_n = conn.execute(
        """
        DELETE FROM paper_fills
        WHERE session_date_et LIKE '2099-%'
           OR UPPER(ticker) = 'SIM'
        """
    ).rowcount
    fills_deleted = max(int(fills_n or 0), 0)

    logs_n = conn.execute(
        """
        DELETE FROM paper_session_logs
        WHERE session_date_et LIKE '2099-%'
           OR UPPER(COALESCE(ticker, '')) = 'SIM'
        """
    ).rowcount
    logs_deleted = max(int(logs_n or 0), 0)

    real_fills = count_paper_fills(conn)
    restored: list[str] = []
    if real_fills == 0:
        for name in PAPER_ACCOUNTS:
            conn.execute(
                "DELETE FROM paper_unsettled WHERE account_name = ?",
                (name,),
            )
            conn.execute(
                """
                UPDATE paper_balances
                SET settled_cash = ?, unsettled_cash = 0, equity = ?, updated_at = ?
                WHERE account_name = ?
                """,
                (start, start, now, name),
            )
            conn.execute(
                "UPDATE paper_accounts SET starting_cash = ? WHERE name = ?",
                (start, name),
            )
            restored.append(name)

    from investment_agent.execution.ops_audit import (
        LEDGER_SOURCE_PAPER,
        get_ledger_source,
        set_ledger_source,
    )

    src = get_ledger_source(conn)
    if src != LEDGER_SOURCE_PAPER:
        src = set_ledger_source(conn, LEDGER_SOURCE_PAPER)

    balances = {
        n: dict(
            conn.execute(
                """
                SELECT account_name, settled_cash, unsettled_cash, equity, updated_at
                FROM paper_balances WHERE account_name = ?
                """,
                (n,),
            ).fetchone()
        )
        for n in PAPER_ACCOUNTS
    }
    return {
        "ok": True,
        "unsettled_rows_deleted": unsettled_deleted,
        "fills_deleted": fills_deleted,
        "session_logs_deleted": logs_deleted,
        "real_buy_fills_remaining": real_fills,
        "balances_restored_to_starting": restored,
        "starting_cash": start,
        "ledger_source": src,
        "balances": balances,
        "detail": (
            "Purged eval SIM/2099 pollution from live paper ledger"
            + (
                f"; restored ${start:,.0f} settled (no real fills left)"
                if restored
                else "; left balances unchanged (real fills remain)"
            )
        ),
    }
    row = conn.execute(
        """
        SELECT account_name, settled_cash, unsettled_cash, equity, updated_at
        FROM paper_balances WHERE account_name = ?
        """,
        (account_name,),
    ).fetchone()
    assert row is not None
    return dict(row)


def next_trading_day_et(session_date: date | str) -> str:
    """Next NYSE session (T+1). Skips weekends and full-day market holidays."""
    from investment_agent.execution.market_calendar import next_trading_day

    return next_trading_day(session_date).isoformat()


def settle_due_cash(
    conn: sqlite3.Connection,
    *,
    session_date_et: str,
    account_name: str | None = None,
) -> dict[str, float]:
    """Move unsettled proceeds with settle_on <= session_date into settled_cash."""
    ensure_paper_accounts(conn)
    names = [account_name] if account_name else list(PAPER_ACCOUNTS)
    moved: dict[str, float] = {}
    now = _now_et_iso()
    for name in names:
        rows = conn.execute(
            """
            SELECT id, amount FROM paper_unsettled
            WHERE account_name = ?
              AND settled_at IS NULL
              AND settle_on_et <= ?
            """,
            (name, session_date_et[:10]),
        ).fetchall()
        total = 0.0
        for r in rows:
            total += float(r["amount"])
            conn.execute(
                "UPDATE paper_unsettled SET settled_at = ? WHERE id = ?",
                (now, r["id"]),
            )
        if total:
            bal = get_paper_balance(conn, name)
            settled = float(bal["settled_cash"]) + total
            unsettled = max(float(bal["unsettled_cash"]) - total, 0.0)
            equity = settled + unsettled
            conn.execute(
                """
                UPDATE paper_balances
                SET settled_cash = ?, unsettled_cash = ?, equity = ?, updated_at = ?
                WHERE account_name = ?
                """,
                (settled, unsettled, equity, now, name),
            )
        moved[name] = total
    return moved


def apply_round_trip(
    conn: sqlite3.Connection,
    *,
    account_name: str,
    session_date_et: str,
    ticker: str,
    shares: int,
    entry_price: float,
    exit_price: float,
    buy_fee: float,
    sell_fee: float,
    fill_ts: str | None,
    exit_ts: str | None,
) -> dict[str, Any]:
    """Debit settled for buy; credit sale proceeds to unsettled (T+1)."""
    from investment_agent.execution.settled_cash import require_whole_shares

    shares = require_whole_shares(shares)
    ensure_paper_accounts(conn)
    settle_due_cash(conn, session_date_et=session_date_et, account_name=account_name)
    bal = get_paper_balance(conn, account_name)
    buy_notional = shares * entry_price + buy_fee
    sell_notional = shares * exit_price - sell_fee
    net = round(shares * (exit_price - entry_price) - buy_fee - sell_fee, 2)

    settled_before = float(bal["settled_cash"])
    if settled_before + 1e-9 < buy_notional:
        raise ValueError(
            f"Insufficient settled cash: need ${buy_notional:.2f}, have ${settled_before:.2f}"
        )

    now = _now_et_iso()
    settled_after_buy = settled_before - buy_notional
    unsettled = float(bal["unsettled_cash"]) + sell_notional
    equity = settled_after_buy + unsettled
    settle_on = next_trading_day_et(session_date_et)

    conn.execute(
        """
        UPDATE paper_balances
        SET settled_cash = ?, unsettled_cash = ?, equity = ?, updated_at = ?
        WHERE account_name = ?
        """,
        (settled_after_buy, unsettled, equity, now, account_name),
    )
    conn.execute(
        """
        INSERT INTO paper_unsettled
          (account_name, amount, from_session_date_et, settle_on_et, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (account_name, sell_notional, session_date_et[:10], settle_on, now),
    )
    conn.execute(
        """
        INSERT INTO paper_fills
          (account_name, session_date_et, ticker, side, qty, price, fee, filled_at)
        VALUES (?, ?, ?, 'buy', ?, ?, ?, ?)
        """,
        (
            account_name,
            session_date_et[:10],
            ticker.upper(),
            float(shares),
            float(entry_price),
            float(buy_fee),
            fill_ts or now,
        ),
    )
    conn.execute(
        """
        INSERT INTO paper_fills
          (account_name, session_date_et, ticker, side, qty, price, fee, filled_at)
        VALUES (?, ?, ?, 'sell', ?, ?, ?, ?)
        """,
        (
            account_name,
            session_date_et[:10],
            ticker.upper(),
            float(shares),
            float(exit_price),
            float(sell_fee),
            exit_ts or now,
        ),
    )
    return {
        "settled_before": settled_before,
        "settled_after": settled_after_buy,
        "unsettled_after": unsettled,
        "equity_after": equity,
        "net_pnl": net,
        "settle_on_et": settle_on,
        "buy_notional": buy_notional,
        "sell_notional": sell_notional,
    }


def upsert_session_log(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    ensure_paper_schema(conn)
    now = _now_et_iso()
    payload = row.get("payload_json")
    if payload is not None and not isinstance(payload, str):
        payload = json.dumps(payload)
    conn.execute(
        """
        INSERT INTO paper_session_logs (
          session_date_et, account_name, ticker, allow_trade, ma_score, day_gate_mode,
          status, scenario, filled, fill_ts, exit_ts, exit_reason, entry_price, exit_price,
          shares, deploy, net_pnl, settled_cash_before, settled_cash_after, equity_after,
          detail, payload_json, created_at, updated_at
        ) VALUES (
          ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        ON CONFLICT(session_date_et, account_name) DO UPDATE SET
          ticker = excluded.ticker,
          allow_trade = excluded.allow_trade,
          ma_score = excluded.ma_score,
          day_gate_mode = excluded.day_gate_mode,
          status = excluded.status,
          scenario = excluded.scenario,
          filled = excluded.filled,
          fill_ts = excluded.fill_ts,
          exit_ts = excluded.exit_ts,
          exit_reason = excluded.exit_reason,
          entry_price = excluded.entry_price,
          exit_price = excluded.exit_price,
          shares = excluded.shares,
          deploy = excluded.deploy,
          net_pnl = excluded.net_pnl,
          settled_cash_before = excluded.settled_cash_before,
          settled_cash_after = excluded.settled_cash_after,
          equity_after = excluded.equity_after,
          detail = excluded.detail,
          payload_json = excluded.payload_json,
          updated_at = excluded.updated_at
        """,
        (
            row["session_date_et"][:10],
            row["account_name"],
            row.get("ticker"),
            None if row.get("allow_trade") is None else (1 if row["allow_trade"] else 0),
            row.get("ma_score"),
            row.get("day_gate_mode"),
            row["status"],
            row.get("scenario"),
            1 if row.get("filled") else 0,
            row.get("fill_ts"),
            row.get("exit_ts"),
            row.get("exit_reason"),
            row.get("entry_price"),
            row.get("exit_price"),
            row.get("shares"),
            row.get("deploy"),
            row.get("net_pnl"),
            row.get("settled_cash_before"),
            row.get("settled_cash_after"),
            row.get("equity_after"),
            row.get("detail"),
            payload,
            now,
            now,
        ),
    )


def get_session_log(
    conn: sqlite3.Connection, session_date_et: str, account_name: str
) -> dict[str, Any] | None:
    ensure_paper_schema(conn)
    row = conn.execute(
        """
        SELECT * FROM paper_session_logs
        WHERE session_date_et = ? AND account_name = ?
        """,
        (session_date_et[:10], account_name),
    ).fetchone()
    return dict(row) if row else None


def list_session_logs(
    conn: sqlite3.Connection,
    *,
    account_name: str | None = None,
    since: str | None = None,
    limit: int = 90,
) -> list[dict[str, Any]]:
    ensure_paper_schema(conn)
    sql = "SELECT * FROM paper_session_logs WHERE 1=1"
    params: list[Any] = []
    if account_name:
        sql += " AND account_name = ?"
        params.append(account_name)
    if since:
        sql += " AND session_date_et >= ?"
        params.append(since[:10])
    sql += " ORDER BY session_date_et DESC, account_name LIMIT ?"
    params.append(int(limit))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def paper_scoreboard(
    conn: sqlite3.Connection,
    *,
    since: str = "2026-10-20",
    until: str | None = None,
) -> dict[str, Any]:
    """Pass/fail snapshot for the Oct–Nov paper window."""
    ensure_paper_accounts(conn)
    until = until or date.today().isoformat()
    if until < since:
        # Before window start (e.g. Sunday Oct 18 before Mon Oct 20) — empty window
        until = since
    arms: dict[str, Any] = {}
    for name in PAPER_ACCOUNTS:
        logs = [
            r
            for r in list_session_logs(conn, account_name=name, since=since, limit=200)
            if r["session_date_et"] <= until
        ]
        fills = [r for r in logs if r.get("filled")]
        nets = [float(r["net_pnl"]) for r in fills if r.get("net_pnl") is not None]
        bal = get_paper_balance(conn, name)
        starting = float(
            conn.execute(
                "SELECT starting_cash FROM paper_accounts WHERE name = ?", (name,)
            ).fetchone()["starting_cash"]
        )
        equity = float(bal["equity"])
        dd = max(0.0, (starting - equity) / starting * 100.0) if starting else 0.0
        expectancy = (sum(nets) / len(nets)) if nets else None
        arms[name] = {
            "sessions_logged": len(logs),
            "fills": len(fills),
            "expectancy_per_fill": expectancy,
            "total_net_pnl": round(sum(nets), 2) if nets else 0.0,
            "equity": equity,
            "settled_cash": float(bal["settled_cash"]),
            "unsettled_cash": float(bal["unsettled_cash"]),
            "starting_cash": starting,
            "drawdown_pct_from_start": round(dd, 2),
            "growth_pct": round((equity / starting - 1.0) * 100.0, 2) if starting else 0.0,
        }

    primary = arms[ACCOUNT_GATE]
    # Display bar matches go_live. The 30-fill reading stays only on legacy_paper_pass.
    from investment_agent.execution.go_live import (
        EARLIEST_LIVE_DATE,
        FILL_PROGRESS_TARGET,
        MAX_CONTROL_P_VALUE,
        MAX_DRAWDOWN_PCT,
        MIN_FILLS,
        MIN_PROFIT_FACTOR,
    )

    legacy_min_fills = 30
    criteria = {
        "min_fills": MIN_FILLS,
        "fill_progress_target": FILL_PROGRESS_TARGET,
        "expectancy_lower_90_above": 0,
        "win_rate_lower_bound_above_breakeven": True,
        "min_profit_factor": MIN_PROFIT_FACTOR,
        "max_control_p_value": MAX_CONTROL_P_VALUE,
        "max_drawdown_pct": MAX_DRAWDOWN_PCT,
        "weekly_principal_up": True,
        "ops_clean": True,
        "earliest_live_date": EARLIEST_LIVE_DATE.isoformat(),
        "written_go": True,
        "legacy_min_fills": legacy_min_fills,
    }
    pass_fills = primary["fills"] >= legacy_min_fills
    pass_exp = (primary["expectancy_per_fill"] or 0) > 0
    pass_dd = primary["drawdown_pct_from_start"] <= MAX_DRAWDOWN_PCT

    from investment_agent.execution.random_control import get_random_control_summary

    rc = get_random_control_summary(conn)
    random_control_ok = None if not rc else rc.get("beats_random")
    notes = (
        "Primary arm is gate_approved (best_tradable_top3 by default). "
        "all_signals is the #1-only selection shadow (also ignores the day gate)."
    )
    if rc is None:
        notes += " Run scripts/run_random_pick_control.py to populate random_control_ok."
    elif random_control_ok is True:
        notes += (
            " Random control: gate-book filled expectancy beats the "
            "ranks #2–#20 bootstrap (no-fills excluded)."
        )
    elif random_control_ok is False:
        notes += " Random control: gate book does not beat the ranks #2–#20 bootstrap."
    else:
        notes += " Random control: inconclusive (need gate fills and control fills)."

    from investment_agent.execution.go_live import assess_go_live

    go_live = assess_go_live(conn, since=since, until=until)
    from investment_agent.dashboard.readouts import honest_vs_stored

    compared = honest_vs_stored(conn)
    honest_block = compared.get("honest") if compared.get("available") else None
    honest_fills = None if not isinstance(honest_block, dict) else honest_block.get("fills")
    return {
        "window": {"since": since, "until": until},
        "primary_arm": ACCOUNT_GATE,
        "arms": arms,
        "criteria": criteria,
        "checks": {
            "fills_ok": pass_fills,
            "expectancy_ok": pass_exp,
            "drawdown_ok": pass_dd,
            "random_control_ok": random_control_ok,
        },
        "random_control": rc,
        "legacy_paper_pass": pass_fills and pass_exp and pass_dd,
        "stored_fills": primary["fills"],
        "honest_fills": honest_fills,
        "honest_status": compared.get("status"),
        "go_live": go_live,
        "paper_pass": go_live["paper_pass"],
        "notes": notes,
    }
