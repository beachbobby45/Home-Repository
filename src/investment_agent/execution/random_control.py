"""Bootstrap random-pick control using the same 5m fill engine as the gate book.

Each draw sizes whole shares the way ``gate_approved`` does: the $15k settled
pool and the $50 stop-risk cap. No-fills are counted separately and are not
entered as $0 in expectancy. The comparison is the gate book's filled trades
versus N bootstrap draws from ranks #2–#20 and from the liquid universe.
"""

from __future__ import annotations

import json
import random
import sqlite3
from datetime import date
from typing import Any, Callable

from investment_agent.account import get_setting, set_setting
from investment_agent.backtest import _group_bars_by_date
from investment_agent.close_report import (
    _day_bar,
    build_ranked_top20_for_date,
    get_rank_snapshot,
)
from investment_agent.execution.paper_ledger import (
    ACCOUNT_GATE,
    PAPER_STARTING_CASH,
    list_session_logs,
)
from investment_agent.execution.paper_sim import resolve_fill_mode, simulate_round_trip_5m
from investment_agent.finance import (
    DEFAULT_BUY_FEE,
    DEFAULT_SELL_FEE,
    daily_profit_target,
)
from investment_agent.period_screener import list_trading_dates
from investment_agent.providers.yfinance_bars import get_intraday_bars
from investment_agent.pullback_entry import compute_pullback_trade_plan
from investment_agent.strategy import MAX_STOP_RISK_DOLLARS, REGIME_ONLY_TICKERS

RANDOM_CONTROL_SETTING_KEY = "paper_random_control_summary"
DEFAULT_SINCE = "2026-10-20"
DEFAULT_TOP_N = 20
DEFAULT_DEPLOY = PAPER_STARTING_CASH
DEFAULT_DRAWS = 1000
PAPER_SOURCE = "random_control"
NO_FILL_SCENARIOS = frozenset({"no_fill_by_1130", "no_fill_opening_drive"})


def _avg_range(conn: sqlite3.Connection, ticker: str, row: dict) -> float | None:
    if row.get("avg_range_pct") is not None:
        try:
            return float(row["avg_range_pct"])
        except (TypeError, ValueError):
            pass
    m = conn.execute(
        """
        SELECT avg_range_pct FROM ticker_metrics
        WHERE ticker = ?
        ORDER BY computed_at DESC LIMIT 1
        """,
        (ticker,),
    ).fetchone()
    if m and m["avg_range_pct"] is not None:
        return float(m["avg_range_pct"])
    return None


def _ranked_for_day(conn: sqlite3.Connection, session_date: str, top_n: int) -> list[dict]:
    snap = get_rank_snapshot(conn, session_date)
    if snap:
        return list(snap)[:top_n]
    return build_ranked_top20_for_date(conn, session_date)[:top_n]


def shares_for_gate_book(
    entry: float,
    stop: float,
    *,
    deploy: float = DEFAULT_DEPLOY,
) -> tuple[int, float]:
    """Whole shares affordable from ``deploy``, capped at the $50 stop-risk."""
    from investment_agent.execution.paper_runner import _resize_shares_for_cash

    return _resize_shares_for_cash(float(deploy), float(entry), float(deploy), stop=float(stop))


def _one_sided_p_value(gate_expectancy: float | None, draw_expectancies: list[float]) -> float | None:
    """Fraction of bootstrap means at least as high as the gate book, plus-one smoothed."""
    if gate_expectancy is None or not draw_expectancies:
        return None
    at_least = sum(1 for value in draw_expectancies if value >= gate_expectancy)
    return round((at_least + 1) / (len(draw_expectancies) + 1), 4)


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _liquid_universe(conn: sqlite3.Connection, session_date: str) -> list[dict]:
    """Names marked liquid that also traded on ``session_date``. Regime ETFs excluded."""
    rows = conn.execute(
        """
        SELECT m.ticker AS ticker, m.avg_range_pct AS avg_range_pct
        FROM ticker_metrics m
        INNER JOIN (
            SELECT ticker, MAX(computed_at) AS computed_at
            FROM ticker_metrics
            GROUP BY ticker
        ) latest ON latest.ticker = m.ticker AND latest.computed_at = m.computed_at
        WHERE m.meets_liquidity_min = 1
        """
    ).fetchall()
    out: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        ticker = str(row["ticker"] or "").upper()
        if not ticker or ticker in seen or ticker in REGIME_ONLY_TICKERS:
            continue
        traded = conn.execute(
            "SELECT 1 FROM ohlcv_daily WHERE ticker = ? AND date = ? LIMIT 1",
            (ticker, session_date[:10]),
        ).fetchone()
        if traded is None:
            continue
        seen.add(ticker)
        out.append({"ticker": ticker, "avg_range_pct": row["avg_range_pct"]})
    return out


def _gate_book_fills(
    conn: sqlite3.Connection,
    *,
    since: str,
    until: str,
) -> tuple[list[float], int]:
    """Filled-trade nets for gate_approved, and a separate no-fill count."""
    logs = list_session_logs(conn, account_name=ACCOUNT_GATE, since=since, limit=500)
    nets: list[float] = []
    no_fills = 0
    for row in logs:
        day = str(row.get("session_date_et") or "")[:10]
        if day < since or day > until:
            continue
        if row.get("filled") and row.get("net_pnl") is not None:
            nets.append(float(row["net_pnl"]))
        elif str(row.get("scenario") or "") in NO_FILL_SCENARIOS:
            no_fills += 1
    return nets, no_fills


def _simulate_pick(
    conn: sqlite3.Connection,
    *,
    session_date: str,
    row: dict,
    deploy: float,
    fill_mode: str,
    bars_cache: dict[str, dict[str, list[dict]]],
    lookback_days: int,
    bars_provider: Callable[[str, str], list[dict] | None] | None = None,
) -> dict[str, Any]:
    ticker = str(row.get("ticker") or "").upper()
    base: dict[str, Any] = {
        "ticker": ticker or None,
        "filled": False,
        "complete": True,
        "net_pnl": None,
        "counts": False,
        "scenario": None,
        "detail": None,
    }
    if not ticker:
        base["detail"] = "missing ticker"
        return base

    if row.get("session_open") is not None:
        bar = {"open": row["session_open"]}
    else:
        bar = _day_bar(conn, ticker, session_date)
    if not bar:
        base["detail"] = "no daily bar"
        return base

    avg_range = _avg_range(conn, ticker, row)
    if avg_range is None:
        base["detail"] = "no avg_range_pct"
        return base

    plan = compute_pullback_trade_plan(
        session_open=float(bar["open"]),
        avg_range_pct=avg_range,
        deploy_dollar=deploy,
        net_target=daily_profit_target(deploy),
        buy_fee=DEFAULT_BUY_FEE,
        sell_fee=DEFAULT_SELL_FEE,
    )
    if not plan:
        base["detail"] = "empty pullback plan"
        return base

    shares, sized_deploy = shares_for_gate_book(
        float(plan["limit_buy_price"]),
        float(plan["stop_price"]),
        deploy=deploy,
    )
    if shares < 1:
        base["detail"] = "zero shares after $50 stop-risk cap"
        return base

    day_key = session_date[:10]
    if bars_provider is not None:
        cached = bars_cache.setdefault(ticker, {})
        if day_key not in cached:
            cached[day_key] = list(bars_provider(ticker, day_key) or [])
    elif ticker not in bars_cache:
        try:
            raw = get_intraday_bars(ticker, lookback_days=lookback_days, interval="5m")
            bars_cache[ticker] = _group_bars_by_date(raw)
        except Exception as exc:  # noqa: BLE001
            bars_cache[ticker] = {}
            base["detail"] = f"5m fetch failed: {exc}"
            return base

    day_bars = list(bars_cache.get(ticker, {}).get(day_key, []))
    sim = simulate_round_trip_5m(
        day_bars,
        buy=float(plan["limit_buy_price"]),
        sell=float(plan["limit_sell_price"]),
        stop=float(plan["stop_price"]),
        shares=shares,
        buy_fee=DEFAULT_BUY_FEE,
        sell_fee=DEFAULT_SELL_FEE,
        as_of_et=None,
        fill_mode=fill_mode,
        session_date=session_date[:10],
    )
    net = sim.get("net_pnl")
    filled = bool(sim.get("filled")) and net is not None
    scenario = sim.get("scenario")
    no_fill = (not filled) and scenario in NO_FILL_SCENARIOS
    return {
        "ticker": ticker,
        "filled": filled,
        "no_fill": no_fill,
        "complete": bool(sim.get("complete")),
        "net_pnl": float(net) if filled else None,
        "counts": filled,
        "scenario": scenario,
        "detail": sim.get("detail"),
        "fill_mode": sim.get("fill_mode") or fill_mode,
        "entry_price": plan["limit_buy_price"],
        "stop_price": plan["stop_price"],
        "shares": shares,
        "deploy": sized_deploy,
    }


def get_random_control_summary(conn: sqlite3.Connection) -> dict[str, Any] | None:
    raw = get_setting(conn, RANDOM_CONTROL_SETTING_KEY, "")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def save_random_control_summary(conn: sqlite3.Connection, summary: dict[str, Any]) -> None:
    set_setting(conn, RANDOM_CONTROL_SETTING_KEY, json.dumps(summary))


def _pool_stats(
    draw_expectancies: list[float],
    *,
    fills: int,
    no_fills: int,
    attempts: int,
    gate_expectancy: float | None,
) -> dict[str, Any]:
    point = _mean(draw_expectancies)
    p_value = _one_sided_p_value(gate_expectancy, draw_expectancies)
    beats = None
    if gate_expectancy is not None and point is not None:
        beats = gate_expectancy > point
    return {
        "draws_with_fills": len(draw_expectancies),
        "expectancy": point,
        "expectancy_per_fill": point,
        "fills": fills,
        "no_fills": no_fills,
        "attempts": attempts,
        "no_fill_rate": round(no_fills / attempts, 4) if attempts else None,
        "p_value": p_value,
        "gate_beats_control": beats,
        "sessions_counted": fills,
        "total_net_pnl": None,
    }


def run_random_pick_control(
    conn: sqlite3.Connection,
    *,
    since: str = DEFAULT_SINCE,
    until: str | None = None,
    top_n: int = DEFAULT_TOP_N,
    deploy: float = DEFAULT_DEPLOY,
    fill_mode: str | None = None,
    seed: int = 42,
    lookback_days: int = 60,
    persist: bool = True,
    draws: int = DEFAULT_DRAWS,
    ranked_for_day: Callable[[str], list[dict]] | None = None,
    universe_for_day: Callable[[str], list[dict]] | None = None,
    bars_provider: Callable[[str, str], list[dict] | None] | None = None,
    gate_nets: list[float] | None = None,
) -> dict[str, Any]:
    """Bootstrap the gate book against ranks #2–#20 and the liquid universe.

    Sizing matches the gate book ($15k deploy, $50 stop-risk, whole shares).
    Expectancy uses filled trades only. No-fills are reported beside it.
    ``p_value`` is one-sided: the share of bootstrap expectancies at least as
    high as the gate book (plus-one smoothed).
    """
    mode = resolve_fill_mode(fill_mode)
    until = (until or date.today().isoformat())[:10]
    since = since[:10]
    all_dates = list_trading_dates(conn, count=120, end_date=until)
    dates = [d for d in all_dates if since <= d <= until]
    dates.sort()
    n_draws = max(int(draws), 1)

    def _ranked(day: str) -> list[dict]:
        if ranked_for_day is not None:
            return list(ranked_for_day(day))
        return _ranked_for_day(conn, day, top_n)

    def _universe(day: str, ranked: list[dict]) -> list[dict]:
        if universe_for_day is not None:
            return list(universe_for_day(day))
        names = _liquid_universe(conn, day)
        if names:
            return names
        return list(ranked)

    day_pools: list[dict[str, Any]] = []
    for day in dates:
        ranked = _ranked(day)
        if len(ranked) < 2:
            day_pools.append(
                {
                    "session_date_et": day,
                    "skipped": True,
                    "reason": f"need ≥2 ranked names, got {len(ranked)}",
                }
            )
            continue
        day_pools.append(
            {
                "session_date_et": day,
                "skipped": False,
                "ranked": ranked,
                "alts": ranked[1:top_n],
                "universe": _universe(day, ranked),
            }
        )

    active = [day for day in day_pools if not day.get("skipped")]
    if gate_nets is None:
        gate_list, gate_no_fills = _gate_book_fills(conn, since=since, until=until)
    else:
        gate_list = list(gate_nets)
        gate_no_fills = 0
    gate_expectancy = _mean(gate_list)
    gate_stats = {
        "fills": len(gate_list),
        "no_fills": gate_no_fills,
        "expectancy": gate_expectancy,
        "expectancy_per_fill": gate_expectancy,
        "total_net_pnl": round(sum(gate_list), 2) if gate_list else 0.0,
        "sessions_counted": len(gate_list),
    }

    def _bootstrap(pool_key: str, rng: random.Random) -> dict[str, Any]:
        draw_expectancies: list[float] = []
        fills = 0
        no_fills = 0
        attempts = 0
        sample_days: list[dict[str, Any]] = []
        bars_cache: dict[str, dict[str, list[dict]]] = {}
        for draw_i in range(n_draws):
            nets: list[float] = []
            for day in active:
                pool = day.get(pool_key) or []
                if not pool:
                    continue
                pick = rng.choice(pool)
                sim = _simulate_pick(
                    conn,
                    session_date=day["session_date_et"],
                    row=pick,
                    deploy=deploy,
                    fill_mode=mode,
                    bars_cache=bars_cache,
                    lookback_days=lookback_days,
                    bars_provider=bars_provider,
                )
                attempts += 1
                if sim.get("filled"):
                    fills += 1
                    nets.append(float(sim["net_pnl"]))
                elif sim.get("no_fill"):
                    no_fills += 1
                if draw_i == 0:
                    sample_days.append(
                        {"session_date_et": day["session_date_et"], "pick": sim}
                    )
            point = _mean(nets)
            if point is not None:
                draw_expectancies.append(point)
        stats = _pool_stats(
            draw_expectancies,
            fills=fills,
            no_fills=no_fills,
            attempts=attempts,
            gate_expectancy=gate_expectancy,
        )
        stats["sample_days"] = sample_days
        return stats

    ranks_stats = _bootstrap("alts", random.Random(seed))
    universe_stats = _bootstrap("universe", random.Random(seed + 1))
    beats = ranks_stats["gate_beats_control"]
    summary: dict[str, Any] = {
        "ok": True,
        "window": {"since": since, "until": until},
        "top_n": top_n,
        "deploy": deploy,
        "max_stop_risk_dollars": MAX_STOP_RISK_DOLLARS,
        "whole_shares": True,
        "draws": n_draws,
        "fill_mode": mode,
        "seed": seed,
        "days_evaluated": len(active),
        "days_skipped": len(day_pools) - len(active),
        "gate_book": gate_stats,
        "ranks_2_20": {k: v for k, v in ranks_stats.items() if k != "sample_days"},
        "liquid_universe": {k: v for k, v in universe_stats.items() if k != "sample_days"},
        # Scoreboard aliases: comparison is the gate book, not a resimulated #1.
        "top1": gate_stats,
        "random": {
            "sessions_counted": ranks_stats["fills"],
            "total_net_pnl": ranks_stats["total_net_pnl"],
            "expectancy": ranks_stats["expectancy"],
            "fills": ranks_stats["fills"],
            "no_fills": ranks_stats["no_fills"],
        },
        "beats_random": beats,
        "p_value": ranks_stats["p_value"],
        "p_value_liquid_universe": universe_stats["p_value"],
        "random_control_ok": beats,
        "updated_at": date.today().isoformat(),
        "source": PAPER_SOURCE,
        "note": (
            "Expectancy is the mean of filled trades only. No-fills are not $0. "
            "p_value is one-sided versus bootstrap means from ranks #2–#20."
        ),
    }
    if persist:
        save_random_control_summary(
            conn,
            {**summary, "days": ranks_stats["sample_days"][-40:]},
        )
    summary["days"] = ranks_stats["sample_days"]
    return summary
