"""Persistent rolling watchlist. Suggestions only — never an automatic swap."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

STATE_ACTIVE = "active_top10"
STATE_NEAR = "near_miss"
STATE_POOL = "candidate_pool"
STATE_PINNED = "pinned_special_watch"
STATE_RETIRED = "retired"
WATCHLIST_STATES = frozenset(
    {STATE_ACTIVE, STATE_NEAR, STATE_POOL, STATE_PINNED, STATE_RETIRED}
)

ACTION_PROMOTE = "promote"
ACTION_RETIRE = "retire"
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_DISMISSED = "dismissed"

PROMOTION_STREAK = 3
RETIREMENT_STREAK = 3
COMPARE_MIN_SESSIONS = 10
COMPARE_MAX_SESSIONS = 15

WATCHLIST_SQL = """
CREATE TABLE IF NOT EXISTS rolling_watchlist (
  ticker TEXT PRIMARY KEY,
  state TEXT NOT NULL,
  rank INTEGER,
  mtf_score REAL,
  pinned INTEGER NOT NULL DEFAULT 0,
  consecutive_pass INTEGER NOT NULL DEFAULT 0,
  consecutive_fail INTEGER NOT NULL DEFAULT 0,
  timeframes_failed INTEGER NOT NULL DEFAULT 0,
  stage0_pass INTEGER NOT NULL DEFAULT 0,
  counterfactual_expectancy REAL,
  last_session_date TEXT,
  detail_json TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS watchlist_suggestions (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  action TEXT NOT NULL,
  status TEXT NOT NULL,
  evidence_json TEXT,
  created_at TEXT NOT NULL,
  resolved_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_watchlist_suggestions_pending
  ON watchlist_suggestions(ticker, action) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS mtf_evaluations (
  session_date_et TEXT NOT NULL,
  ticker TEXT NOT NULL,
  passed INTEGER NOT NULL,
  timeframes_failed INTEGER NOT NULL,
  score REAL,
  avg_range_pct REAL,
  payload_json TEXT,
  PRIMARY KEY (session_date_et, ticker)
);
"""


def _now() -> str:
    return datetime.now(ET).replace(microsecond=0).isoformat()


def ensure_watchlist_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(WATCHLIST_SQL)


def _loads(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def list_watchlist(conn: sqlite3.Connection, *, state: str | None = None) -> list[dict[str, Any]]:
    ensure_watchlist_schema(conn)
    if state:
        rows = conn.execute(
            "SELECT * FROM rolling_watchlist WHERE state = ? ORDER BY rank IS NULL, rank, ticker",
            (state,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM rolling_watchlist ORDER BY rank IS NULL, rank, ticker"
        ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["pinned"] = bool(item.get("pinned"))
        item["stage0_pass"] = bool(item.get("stage0_pass"))
        item["detail"] = _loads(item.get("detail_json"))
        out.append(item)
    return out


def active_tickers(conn: sqlite3.Connection) -> list[str]:
    return [row["ticker"] for row in list_watchlist(conn, state=STATE_ACTIVE)]


def _expectancy(
    conn: sqlite3.Connection,
    ticker: str,
    *,
    min_sessions: int = COMPARE_MIN_SESSIONS,
    max_sessions: int = COMPARE_MAX_SESSIONS,
) -> float | None:
    """Mean per-session counterfactual net over the last 10–15 sessions."""
    try:
        rows = conn.execute(
            """
            SELECT session_date_et, net_pnl
            FROM near_miss_counterfactuals
            WHERE ticker = ?
            ORDER BY session_date_et DESC
            LIMIT ?
            """,
            (ticker.upper(), int(max_sessions)),
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    if len(rows) < min_sessions:
        return None
    nets = [float(row["net_pnl"] or 0) for row in rows]
    if not nets:
        return None
    return sum(nets) / len(nets)


def _has_pending(conn: sqlite3.Connection, ticker: str, action: str) -> bool:
    row = conn.execute(
        """
        SELECT id FROM watchlist_suggestions
        WHERE ticker = ? AND action = ? AND status = ?
        """,
        (ticker, action, STATUS_PENDING),
    ).fetchone()
    return row is not None


def _insert_suggestion(
    conn: sqlite3.Connection,
    *,
    ticker: str,
    action: str,
    evidence: dict,
) -> None:
    if _has_pending(conn, ticker, action):
        return
    conn.execute(
        """
        INSERT INTO watchlist_suggestions
          (ticker, action, status, evidence_json, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (ticker, action, STATUS_PENDING, json.dumps(evidence), _now()),
    )


def update_rolling_watchlist_state(
    conn: sqlite3.Connection,
    evaluations: list[dict],
    counterfactuals: list[dict] | None = None,
    *,
    session_date: str,
    special_watch: list[str] | None = None,
    seed_if_empty: bool = True,
) -> dict[str, Any]:
    """Refresh scores and streaks. Does not change ``active_top10`` membership.

    The first empty book may be seeded from the screener's Deep 10. That is
    the initial list, not a swap. Later calls leave the active set untouched
    until ``approve_watchlist_suggestion`` is called.
    """
    ensure_watchlist_schema(conn)
    day = session_date[:10]
    existing = {row["ticker"]: row for row in list_watchlist(conn)}
    frozen = {ticker for ticker, row in existing.items() if row["state"] == STATE_ACTIVE}
    seeded = False
    if not frozen and seed_if_empty:
        for ev in evaluations:
            if ev.get("desired_state") == STATE_ACTIVE:
                frozen.add(str(ev["ticker"]).upper())
        seeded = bool(frozen)

    desired = {str(ev["ticker"]).upper(): ev for ev in evaluations if ev.get("ticker")}
    pins = {str(t).upper() for t in (special_watch or []) if str(t).strip()}
    for ev in evaluations:
        if ev.get("pinned"):
            pins.add(str(ev["ticker"]).upper())

    now = _now()
    for ticker, ev in desired.items():
        prior = existing.get(ticker)
        passed = bool(ev.get("passed"))
        stage0 = bool(ev.get("stage0_pass"))
        failed_n = int(ev.get("timeframes_failed") or 0)
        if ticker in frozen:
            state = STATE_ACTIVE
        elif ev.get("desired_state") == STATE_ACTIVE:
            # Screener top-10 name that is not on the approved book.
            state = STATE_NEAR
        else:
            state = str(ev.get("desired_state") or STATE_POOL)
            if state not in WATCHLIST_STATES or state == STATE_ACTIVE:
                state = STATE_POOL
        pinned = 1 if ticker in pins or ev.get("pinned") else 0
        if prior and prior["state"] == STATE_RETIRED and ticker not in frozen:
            # A retired name can be tracked again, but not put back in the active book.
            if state == STATE_ACTIVE:
                state = STATE_NEAR
        pass_streak = int(prior["consecutive_pass"]) if prior else 0
        fail_streak = int(prior["consecutive_fail"]) if prior else 0
        last_day = prior.get("last_session_date") if prior else None
        if last_day != day:
            if passed and stage0 and failed_n == 0:
                pass_streak += 1
                fail_streak = 0
            elif (not stage0) or failed_n >= 2:
                fail_streak += 1
                pass_streak = 0
            else:
                pass_streak = 0
        detail = {
            "desired_state": ev.get("desired_state"),
            "timeframes": ev.get("timeframes"),
            "seeded": seeded and ticker in frozen and prior is None,
        }
        conn.execute(
            """
            INSERT INTO rolling_watchlist (
              ticker, state, rank, mtf_score, pinned, consecutive_pass, consecutive_fail,
              timeframes_failed, stage0_pass, counterfactual_expectancy, last_session_date,
              detail_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET
              state = excluded.state,
              rank = excluded.rank,
              mtf_score = excluded.mtf_score,
              pinned = excluded.pinned,
              consecutive_pass = excluded.consecutive_pass,
              consecutive_fail = excluded.consecutive_fail,
              timeframes_failed = excluded.timeframes_failed,
              stage0_pass = excluded.stage0_pass,
              counterfactual_expectancy = excluded.counterfactual_expectancy,
              last_session_date = excluded.last_session_date,
              detail_json = excluded.detail_json,
              updated_at = excluded.updated_at
            """,
            (
                ticker,
                state,
                ev.get("rank"),
                ev.get("mtf_score"),
                pinned,
                pass_streak,
                fail_streak,
                failed_n,
                1 if stage0 else 0,
                None if prior is None else prior.get("counterfactual_expectancy"),
                day,
                json.dumps(detail),
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO mtf_evaluations (
              session_date_et, ticker, passed, timeframes_failed, score, avg_range_pct, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_date_et, ticker) DO UPDATE SET
              passed = excluded.passed,
              timeframes_failed = excluded.timeframes_failed,
              score = excluded.score,
              avg_range_pct = excluded.avg_range_pct,
              payload_json = excluded.payload_json
            """,
            (
                day,
                ticker,
                1 if passed and stage0 and failed_n == 0 else 0,
                failed_n,
                ev.get("mtf_score"),
                ev.get("avg_range_pct"),
                json.dumps({"reason": ev.get("desired_state")}),
            ),
        )

    # Pinned names that the screener did not rank stay on the book.
    for ticker in pins:
        if ticker in desired:
            continue
        prior = existing.get(ticker)
        if prior and prior["state"] == STATE_ACTIVE:
            continue
        conn.execute(
            """
            INSERT INTO rolling_watchlist (
              ticker, state, rank, mtf_score, pinned, consecutive_pass, consecutive_fail,
              timeframes_failed, stage0_pass, counterfactual_expectancy, last_session_date,
              detail_json, updated_at
            ) VALUES (?, ?, NULL, NULL, 1, 0, 0, 0, 0, NULL, ?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET
              pinned = 1,
              state = CASE WHEN rolling_watchlist.state = ? THEN rolling_watchlist.state
                           ELSE ? END,
              updated_at = excluded.updated_at
            """,
            (
                ticker,
                STATE_PINNED,
                day,
                json.dumps({"pinned": True}),
                now,
                STATE_ACTIVE,
                STATE_PINNED,
            ),
        )

    suggestions = emit_watchlist_suggestions(conn, session_date=day)
    _ = counterfactuals
    active_now = active_tickers(conn)
    return {
        "ok": True,
        "session_date_et": day,
        "seeded": seeded,
        "active_top10": active_now,
        "membership_unchanged": (set(active_now) == frozen) or seeded,
        "auto_swap": False,
        "suggestions": suggestions,
        "pending_suggestions_count": len(list_suggestions(conn, status=STATUS_PENDING)),
    }


def emit_watchlist_suggestions(
    conn: sqlite3.Connection,
    *,
    session_date: str,
) -> list[dict[str, Any]]:
    """Write pending promote/retire rows. Does not change active membership."""
    ensure_watchlist_schema(conn)
    created: list[dict[str, Any]] = []
    rows = list_watchlist(conn)
    actives = [row for row in rows if row["state"] == STATE_ACTIVE]
    bottom = None
    if actives:
        bottom = sorted(
            actives,
            key=lambda row: (
                float(row["mtf_score"]) if row.get("mtf_score") is not None else 1e9,
                -(int(row["rank"]) if row.get("rank") is not None else 0),
                row["ticker"],
            ),
        )[0]
    bottom_exp = _expectancy(conn, bottom["ticker"]) if bottom else None
    near_exps: list[tuple[str, float]] = []
    for row in rows:
        if row["state"] != STATE_NEAR:
            continue
        exp = _expectancy(conn, row["ticker"])
        if exp is not None:
            near_exps.append((row["ticker"], exp))
    best_near = max(near_exps, key=lambda item: item[1])[1] if near_exps else None

    for row in rows:
        ticker = row["ticker"]
        exp = _expectancy(conn, ticker)
        if row["state"] == STATE_NEAR and int(row["consecutive_pass"]) >= PROMOTION_STREAK:
            if exp is not None and bottom_exp is not None and exp > bottom_exp:
                evidence = {
                    "session_date_et": session_date[:10],
                    "consecutive_pass": row["consecutive_pass"],
                    "expectancy": exp,
                    "bottom_active": None if bottom is None else bottom["ticker"],
                    "bottom_expectancy": bottom_exp,
                    "compare_sessions": COMPARE_MAX_SESSIONS,
                    "auto_swap": False,
                }
                before = _has_pending(conn, ticker, ACTION_PROMOTE)
                _insert_suggestion(conn, ticker=ticker, action=ACTION_PROMOTE, evidence=evidence)
                if not before:
                    created.append({"ticker": ticker, "action": ACTION_PROMOTE})
        if row["state"] == STATE_ACTIVE and int(row["consecutive_fail"]) >= RETIREMENT_STREAK:
            lags = exp is not None and best_near is not None and exp < best_near
            if lags:
                evidence = {
                    "session_date_et": session_date[:10],
                    "consecutive_fail": row["consecutive_fail"],
                    "expectancy": exp,
                    "best_near_expectancy": best_near,
                    "compare_sessions": COMPARE_MAX_SESSIONS,
                    "auto_swap": False,
                }
                before = _has_pending(conn, ticker, ACTION_RETIRE)
                _insert_suggestion(conn, ticker=ticker, action=ACTION_RETIRE, evidence=evidence)
                if not before:
                    created.append({"ticker": ticker, "action": ACTION_RETIRE})
    return created


def list_suggestions(
    conn: sqlite3.Connection,
    *,
    status: str | None = STATUS_PENDING,
) -> list[dict[str, Any]]:
    ensure_watchlist_schema(conn)
    if status:
        rows = conn.execute(
            """
            SELECT * FROM watchlist_suggestions
            WHERE status = ?
            ORDER BY id
            """,
            (status,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM watchlist_suggestions ORDER BY id").fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["evidence"] = json.loads(item.get("evidence_json") or "{}")
        except json.JSONDecodeError:
            item["evidence"] = {}
        out.append(item)
    return out


def _set_state(conn: sqlite3.Connection, ticker: str, state: str) -> None:
    conn.execute(
        "UPDATE rolling_watchlist SET state = ?, updated_at = ? WHERE ticker = ?",
        (state, _now(), ticker.upper()),
    )


def approve_watchlist_suggestion(conn: sqlite3.Connection, suggestion_id: int) -> dict[str, Any]:
    """Apply one pending suggestion. This is the only membership change."""
    ensure_watchlist_schema(conn)
    row = conn.execute(
        "SELECT * FROM watchlist_suggestions WHERE id = ?",
        (int(suggestion_id),),
    ).fetchone()
    if row is None:
        return {"ok": False, "error": "not_found", "suggestion_id": suggestion_id}
    item = dict(row)
    if item["status"] != STATUS_PENDING:
        return {
            "ok": False,
            "error": "not_pending",
            "suggestion": item,
            "active_top10": active_tickers(conn),
            "auto_swap": False,
        }
    ticker = str(item["ticker"]).upper()
    action = item["action"]
    demoted = None
    if action == ACTION_PROMOTE:
        _set_state(conn, ticker, STATE_ACTIVE)
        actives = list_watchlist(conn, state=STATE_ACTIVE)
        if len(actives) > 10:
            others = [row for row in actives if row["ticker"] != ticker]
            victim = sorted(
                others,
                key=lambda row: (
                    float(row["mtf_score"]) if row.get("mtf_score") is not None else 1e9,
                    row["ticker"],
                ),
            )[0]
            demoted = victim["ticker"]
            pinned = bool(victim.get("pinned"))
            _set_state(conn, demoted, STATE_PINNED if pinned else STATE_NEAR)
    elif action == ACTION_RETIRE:
        current = conn.execute(
            "SELECT pinned FROM rolling_watchlist WHERE ticker = ?",
            (ticker,),
        ).fetchone()
        pinned = bool(current["pinned"]) if current else False
        _set_state(conn, ticker, STATE_PINNED if pinned else STATE_RETIRED)
    else:
        return {"ok": False, "error": "unknown_action", "suggestion": item}
    conn.execute(
        """
        UPDATE watchlist_suggestions
        SET status = ?, resolved_at = ?
        WHERE id = ?
        """,
        (STATUS_APPROVED, _now(), int(suggestion_id)),
    )
    return {
        "ok": True,
        "applied": True,
        "auto_swap": False,
        "suggestion_id": int(suggestion_id),
        "ticker": ticker,
        "action": action,
        "demoted": demoted,
        "active_top10": active_tickers(conn),
    }


def dismiss_watchlist_suggestion(conn: sqlite3.Connection, suggestion_id: int) -> dict[str, Any]:
    """Leave membership unchanged and mark the suggestion dismissed."""
    ensure_watchlist_schema(conn)
    before = active_tickers(conn)
    row = conn.execute(
        "SELECT * FROM watchlist_suggestions WHERE id = ?",
        (int(suggestion_id),),
    ).fetchone()
    if row is None:
        return {"ok": False, "error": "not_found", "suggestion_id": suggestion_id}
    if dict(row)["status"] != STATUS_PENDING:
        return {
            "ok": False,
            "error": "not_pending",
            "active_top10": before,
            "auto_swap": False,
        }
    conn.execute(
        """
        UPDATE watchlist_suggestions
        SET status = ?, resolved_at = ?
        WHERE id = ?
        """,
        (STATUS_DISMISSED, _now(), int(suggestion_id)),
    )
    after = active_tickers(conn)
    return {
        "ok": True,
        "applied": False,
        "auto_swap": False,
        "suggestion_id": int(suggestion_id),
        "active_top10": after,
        "membership_unchanged": set(before) == set(after),
    }
