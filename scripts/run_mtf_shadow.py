#!/usr/bin/env python3
"""After-close capped MTF shadow, rolling watchlist, and path-order counterfactuals.

Runs beside the 14-day screener. It does not swap the approved Top-10 and it
does not change the gate_approved or all_signals paper books.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.counterfactual_near_miss import select_counterfactual_bars
from investment_agent.db import connect, init_db
from investment_agent.mtf_screener import (
    SCREENER_MODE_LEGACY,
    TOP_N,
    attach_mtf_to_handoff,
    resolve_screener_mode,
    run_mtf_shadow_cycle,
    score_mtf_candidates,
)
from investment_agent.overnight_funnel import (
    OVERNIGHT_ADV_MIN,
    PRICE_MAX,
    PRICE_MIN,
    SWING_PREFILTER_HIGH,
    SWING_PREFILTER_LOW,
    load_overnight_handoff,
    load_special_watch_tickers,
)
from investment_agent.trading_day import today_et_str

PRECISION_CAP = 75


def _latest_metrics(conn) -> dict[str, dict]:
    rows = conn.execute(
        """
        SELECT ticker, adv_dollar, avg_range_pct, last_close
        FROM ticker_metrics
        WHERE id IN (SELECT MAX(id) FROM ticker_metrics GROUP BY ticker)
        """
    ).fetchall()
    return {str(row["ticker"]).upper(): dict(row) for row in rows}


def _daily_bars(conn, ticker: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT date, open, high, low, close, volume
        FROM ohlcv_daily
        WHERE ticker = ?
          AND id IN (
            SELECT MAX(id) FROM ohlcv_daily WHERE ticker = ? GROUP BY date
          )
        ORDER BY date ASC
        """,
        (ticker, ticker),
    ).fetchall()
    return [dict(row) for row in rows][-63:]


def _ordered_symbols(conn, metrics: dict[str, dict], special: list[str]) -> list[str]:
    handoff = load_overnight_handoff(conn) or {}
    ordered: list[str] = []
    seen: set[str] = set()

    def add(ticker: str) -> None:
        symbol = str(ticker or "").upper().strip()
        if not symbol or symbol in seen:
            return
        row = metrics.get(symbol)
        if row is None:
            return
        try:
            price = float(row.get("last_close") or 0)
            adv = float(row.get("adv_dollar") or 0)
            avg = float(row.get("avg_range_pct") or 0)
        except (TypeError, ValueError):
            return
        if price < PRICE_MIN or price > PRICE_MAX or adv < OVERNIGHT_ADV_MIN:
            return
        if avg < SWING_PREFILTER_LOW or avg > SWING_PREFILTER_HIGH:
            return
        seen.add(symbol)
        ordered.append(symbol)

    for ticker in special:
        add(ticker)
    for row in handoff.get("shortlist") or []:
        add(row.get("ticker"))
    rest = sorted(
        metrics,
        key=lambda ticker: -float(metrics[ticker].get("avg_range_pct") or 0),
    )
    for ticker in rest:
        add(ticker)
        if len(ordered) >= PRECISION_CAP:
            break
    return ordered[:PRECISION_CAP]


def _fetch_intraday(ticker: str, interval: str, lookback: int) -> list[dict]:
    from investment_agent.providers.yfinance_bars import get_intraday_bars

    yahoo_interval = "60m" if interval in {"1h", "60m"} else interval
    return get_intraday_bars(ticker, lookback_days=lookback, interval=yahoo_interval)


def main() -> int:
    parser = argparse.ArgumentParser(description="MTF shadow screener and E4 universe")
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--session-date", default=None)
    parser.add_argument("--no-fetch", action="store_true", help="Use stored daily bars only")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    mode = resolve_screener_mode()
    if mode == SCREENER_MODE_LEGACY:
        print(json.dumps({"ok": True, "skipped": True, "screener_mode": mode}))
        return 0

    conn = connect(init_db(args.db) if args.db else init_db())
    try:
        day = (args.session_date or today_et_str())[:10]
        special = load_special_watch_tickers(conn)
        metrics = _latest_metrics(conn)
        symbols = _ordered_symbols(conn, metrics, special)
        candidates = []
        five: dict[str, list[dict]] = {}
        for symbol in symbols:
            metric = metrics[symbol]
            bars_5m: list[dict] = []
            bars_1h: list[dict] = []
            if not args.no_fetch:
                try:
                    bars_5m = _fetch_intraday(symbol, "5m", 15)
                except Exception:
                    bars_5m = []
                try:
                    bars_1h = _fetch_intraday(symbol, "1h", 30)
                except Exception:
                    bars_1h = []
            five[symbol] = [bar for bar in bars_5m if str(bar.get("date") or "")[:10] == day]
            candidates.append(
                {
                    "ticker": symbol,
                    "avg_range_pct": metric.get("avg_range_pct"),
                    "adv_dollar": metric.get("adv_dollar"),
                    "last_close": metric.get("last_close"),
                    "bars_by_tf": {
                        "1d": _daily_bars(conn, symbol),
                        "5m": bars_5m,
                        "1h": bars_1h,
                    },
                }
            )
        preview = score_mtf_candidates(candidates)
        cohort = [row["ticker"] for row in preview["ranked"][: TOP_N + 5]]
        cf_bars: dict[str, list[dict]] = {}
        intervals: dict[str, str] = {}
        for symbol in cohort:
            minute: list[dict] = []
            if not args.no_fetch:
                try:
                    raw = _fetch_intraday(symbol, "1m", 7)
                    minute = [bar for bar in raw if str(bar.get("date") or "")[:10] == day]
                except Exception:
                    minute = []
            chosen, interval = select_counterfactual_bars(minute, five.get(symbol))
            cf_bars[symbol] = chosen
            intervals[symbol] = interval
        cycle = run_mtf_shadow_cycle(
            conn,
            candidates,
            session_date=day,
            special_watch=special,
            counterfactual_bars=cf_bars,
            counterfactual_intervals=intervals,
        )
        attach_mtf_to_handoff(conn, cycle)
        conn.commit()
    finally:
        conn.close()

    summary = {
        "ok": True,
        "screener_mode": mode,
        "session_date_et": cycle["session_date_et"],
        "ranked": len(cycle["ranked"]),
        "deep_tier_top10": cycle["tiers"]["deep_tier_top10"],
        "light_tier_20": cycle["tiers"]["light_tier_20"],
        "near_miss_tickers": cycle["tiers"]["near_miss_tickers"],
        "pending_suggestions_count": cycle["pending_suggestions_count"],
        "e4_universe": cycle["e4_universe"],
        "auto_swap": False,
    }
    print(json.dumps(summary if not args.json else cycle, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
