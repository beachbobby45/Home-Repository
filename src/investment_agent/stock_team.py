"""Stock team screener + rule-based analysis cards (Phase 2, no Claude)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from investment_agent.account import build_dashboard_summary
from investment_agent.finance import (
    DEFAULT_BUY_FEE,
    daily_profit_target,
    sell_price_for_net_target,
    target_move_pct,
)
from investment_agent.journal import journal_cash_balance
from investment_agent.strategy import (
    ACTIVE_QUEUE_STATES,
    REGIME_ONLY_TICKERS,
    STOP_PCT,
)


@dataclass(frozen=True)
class AnalysisCard:
    ticker: str
    last_quote: float
    avg_range_pct: float
    liquidity_cap: float
    suggested_size: float
    entry_price: float
    target_price: float
    stop_price: float
    thesis_summary: str
    raw_score: float | None = None
    market_context_delta: float | None = None
    market_context_score: float | None = None
    market_context_band: str | None = None
    context_adjusted_score: float | None = None


def _latest_metrics(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT m.*
        FROM ticker_metrics m
        INNER JOIN (
          SELECT ticker, MAX(computed_at) AS max_at
          FROM ticker_metrics
          GROUP BY ticker
        ) latest ON m.ticker = latest.ticker AND m.computed_at = latest.max_at
        """
    ).fetchall()


def _active_queue_tickers(conn: sqlite3.Connection) -> set[str]:
    placeholders = ",".join("?" for _ in ACTIVE_QUEUE_STATES)
    rows = conn.execute(
        f"""
        SELECT DISTINCT ticker FROM queue_items
        WHERE state IN ({placeholders})
        """,
        ACTIVE_QUEUE_STATES,
    ).fetchall()
    return {row["ticker"] for row in rows}


def _row_value(row: sqlite3.Row, *keys: str) -> float | None:
    names = set(row.keys())
    for key in keys:
        if key not in names or row[key] is None:
            continue
        try:
            return float(row[key])
        except (TypeError, ValueError):
            return None
    return None


def build_analysis_card(
    row: sqlite3.Row,
    tradable_cash: float,
    market_context: dict | None = None,
) -> AnalysisCard | None:
    ticker = row["ticker"]
    if ticker in REGIME_ONLY_TICKERS:
        return None
    if not row["meets_liquidity_min"]:
        return None
    if not row["near_swing_target"]:
        return None

    last_quote = float(row["last_quote"] or row["last_close"] or 0)
    if last_quote <= 0:
        return None

    liquidity_cap = float(row["liquidity_cap"] or 0)
    suggested_size = min(liquidity_cap, tradable_cash)
    if suggested_size <= 0:
        return None

    target_net = daily_profit_target(tradable_cash)
    shares = int((suggested_size - DEFAULT_BUY_FEE) / last_quote) if last_quote > 0 else 0
    if shares <= 0:
        return None
    target = sell_price_for_net_target(
        entry_price=last_quote,
        shares=shares,
        net_target=target_net,
    )
    target = round(target, 2)
    target_pct = target_move_pct(last_quote, target)
    stop = last_quote * (1 - STOP_PCT / 100)
    avg_range = float(row["avg_range_pct"] or 0)
    swing_note = (
        "near ~3% swing target"
        if row["near_swing_target"]
        else f"avg range {avg_range:.1f}% (watch ~3%)"
    )

    raw_score = _row_value(row, "opportunity_score", "rank_score", "score")
    context = market_context or {}
    from investment_agent.market_activity import format_context_adjustment

    context_line = format_context_adjustment(raw_score, context)
    delta = context.get("market_context_delta")
    adjusted = None
    if raw_score is not None and delta is not None:
        adjusted = round(raw_score + float(delta), 4)
    thesis = (
        f"{ticker}: {swing_note}. Liquidity cap ${liquidity_cap:,.0f}. "
        f"Entry ~${last_quote:.2f} → sell ${target:.2f} (+{target_pct:.2f}% / ${target_net:.0f} net/day), "
        f"stop −{STOP_PCT}% ${stop:.2f}. "
        f"Size ${suggested_size:,.0f} (min of cap and tradable cash). "
        f"Execute on paper or in Robinhood; log the fill in the journal."
    )
    if context_line:
        thesis = f"{thesis} {context_line}"

    return AnalysisCard(
        ticker=ticker,
        last_quote=last_quote,
        avg_range_pct=avg_range,
        liquidity_cap=liquidity_cap,
        suggested_size=suggested_size,
        entry_price=last_quote,
        target_price=target,
        stop_price=round(stop, 2),
        thesis_summary=thesis,
        raw_score=raw_score,
        market_context_delta=None if delta is None else float(delta),
        market_context_score=context.get("market_context_score"),
        market_context_band=context.get("market_context_band"),
        context_adjusted_score=adjusted,
    )


def screen_candidates(conn: sqlite3.Connection) -> list[AnalysisCard]:
    """Return qualified tickers sorted by avg range proximity to 3%."""
    from investment_agent.market_activity import market_context_snapshot

    context = market_context_snapshot(conn)
    sweeps_row = conn.execute(
        "SELECT COALESCE(SUM(management_amount + tax_amount), 0) AS t FROM sweep_history"
    ).fetchone()
    sweeps = float(sweeps_row["t"]) if sweeps_row else 0.0
    tradable = journal_cash_balance(conn) - sweeps

    cards: list[AnalysisCard] = []
    for row in _latest_metrics(conn):
        card = build_analysis_card(row, tradable, market_context=context)
        if card:
            cards.append(card)

    cards.sort(key=lambda c: abs(c.avg_range_pct - 3.0))
    return cards


def _queue_thesis(row: dict | sqlite3.Row, context: dict) -> str:
    from investment_agent.market_activity import format_context_adjustment

    base = ""
    if isinstance(row, dict):
        base = str(row.get("thesis_summary") or "")
        raw = row.get("opportunity_score", row.get("rank_score", row.get("score")))
    else:
        names = set(row.keys())
        base = str(row["thesis_summary"] or "") if "thesis_summary" in names else ""
        raw = None
        for key in ("opportunity_score", "rank_score", "score"):
            if key in names and row[key] is not None:
                raw = row[key]
                break
    try:
        raw_score = None if raw is None else float(raw)
    except (TypeError, ValueError):
        raw_score = None
    extra = format_context_adjustment(raw_score, context)
    if extra and extra not in base:
        return f"{base} {extra}".strip()
    return base


def sync_queue_from_screener(conn: sqlite3.Connection, *, max_items: int = 5) -> dict:
    """
    Add top ranked live Step 3 passers to queue as 'watching' if not already active.
    Uses 14d period rank score (not range proximity alone).
    Respects regime block (returns message, does not add when blocked).
    """
    from investment_agent.market_activity import market_context_snapshot

    summary = build_dashboard_summary(conn)
    context = market_context_snapshot(conn)
    if summary.block_new_longs:
        return {
            "ok": False,
            "added": 0,
            "live_count": 0,
            "already_in_queue": 0,
            "message": "Regime blocks new longs — SPY/DIA/QQQ all down intraday.",
        }

    active = _active_queue_tickers(conn)
    from investment_agent.period_screener import build_ranked_candidates

    ranked = build_ranked_candidates(conn, period_days=14)["ranked"]
    live_ranked = [r for r in ranked if r.get("live_pass_today")]
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    added_tickers: list[str] = []

    if live_ranked:
        live_count = len(live_ranked)
        pending = [r for r in live_ranked if r["ticker"] not in active]
        for row in pending[:max_items]:
            conn.execute(
                """
                INSERT INTO queue_items
                  (ticker, state, suggested_size, entry_price, target_price, stop_price,
                   avg_range_pct, liquidity_cap, thesis_summary, created_at, updated_at)
                VALUES (?, 'watching', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["ticker"],
                    row.get("suggested_size") or row.get("liquidity_cap") or 0,
                    row.get("entry_price"),
                    row.get("target_price"),
                    row.get("stop_price"),
                    row.get("avg_range_pct"),
                    row.get("liquidity_cap"),
                    _queue_thesis(row, context),
                    now,
                    now,
                ),
            )
            added_tickers.append(row["ticker"])
        live_names_source = live_ranked
    else:
        # No period history yet — fall back to live screener sorted by ~3% range
        live_cards = screen_candidates(conn)
        live_count = len(live_cards)
        pending = [c for c in live_cards if c.ticker not in active]
        for card in pending[:max_items]:
            conn.execute(
                """
                INSERT INTO queue_items
                  (ticker, state, suggested_size, entry_price, target_price, stop_price,
                   avg_range_pct, liquidity_cap, thesis_summary, created_at, updated_at)
                VALUES (?, 'watching', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    card.ticker,
                    card.suggested_size,
                    card.entry_price,
                    card.target_price,
                    card.stop_price,
                    card.avg_range_pct,
                    card.liquidity_cap,
                    card.thesis_summary,
                    now,
                    now,
                ),
            )
            added_tickers.append(card.ticker)
        live_names_source = live_cards

    added = len(added_tickers)
    already = live_count - len(pending)

    if added:
        message = (
            f"Added {added} ticker(s) by 14d rank score: {', '.join(added_tickers)}."
        )
    elif not live_count:
        message = "No tickers pass Step 3 today — run ingest after loading your watchlist."
    elif already >= live_count:
        live_names = ", ".join(
            (r["ticker"] if isinstance(r, dict) else r.ticker)
            for r in live_names_source[:8]
        )
        suffix = f" ({live_names})" if live_names else ""
        message = (
            f"Nothing to add — all {live_count} live ranked candidate(s) "
            f"are already in the queue{suffix}."
        )
    else:
        message = "No new tickers to add (queue already has active picks)."

    return {
        "ok": True,
        "added": added,
        "live_count": live_count,
        "already_in_queue": already,
        "added_tickers": added_tickers,
        "message": message,
    }


def list_queue(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """
        SELECT id, ticker, state, suggested_size, entry_price, target_price,
               stop_price, avg_range_pct, liquidity_cap, thesis_summary,
               created_at, updated_at
        FROM queue_items
        ORDER BY
          CASE state
            WHEN 'in_trade' THEN 0
            WHEN 'alert' THEN 1
            WHEN 'armed' THEN 2
            WHEN 'approved' THEN 3
            WHEN 'watching' THEN 4
            WHEN 'eod' THEN 5
            WHEN 'runner' THEN 6
            ELSE 7
          END,
          updated_at DESC
        """
    ).fetchall()
    return [dict(row) for row in rows]


def advance_queue_state(conn: sqlite3.Connection, item_id: int) -> dict:
    from investment_agent.strategy import NEXT_STATE, QUEUE_STATES

    row = conn.execute(
        "SELECT id, ticker, state FROM queue_items WHERE id = ?", (item_id,)
    ).fetchone()
    if not row:
        return {"ok": False, "error": "Queue item not found"}

    current = row["state"]
    nxt = NEXT_STATE.get(current)
    if nxt is None:
        return {"ok": False, "error": f"No next state after '{current}'"}

    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    conn.execute(
        "UPDATE queue_items SET state = ?, updated_at = ? WHERE id = ?",
        (nxt, now, item_id),
    )
    return {"ok": True, "id": item_id, "from_state": current, "to_state": nxt}


def set_queue_state(conn: sqlite3.Connection, item_id: int, state: str) -> dict:
    if state not in QUEUE_STATES:
        return {"ok": False, "error": f"Invalid state: {state}"}
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    cur = conn.execute(
        "UPDATE queue_items SET state = ?, updated_at = ? WHERE id = ?",
        (state, now, item_id),
    )
    if cur.rowcount == 0:
        return {"ok": False, "error": "Queue item not found"}
    return {"ok": True, "id": item_id, "state": state}


def card_to_dict(card: AnalysisCard) -> dict:
    return {
        "ticker": card.ticker,
        "last_quote": card.last_quote,
        "avg_range_pct": card.avg_range_pct,
        "liquidity_cap": card.liquidity_cap,
        "suggested_size": card.suggested_size,
        "entry_price": card.entry_price,
        "target_price": card.target_price,
        "stop_price": card.stop_price,
        "thesis_summary": card.thesis_summary,
    }
