"""Point-in-time walk-forward replay. Measurement only.

The harness does not change Opportunity, Market Activity, confirmation, or
exit thresholds. It replays names that were ranked on that date and fills
them with the honest paper rules. Intraday bars come from Polygon/Massive
when a key is set, otherwise from yfinance's roughly 60-day window.
"""

from __future__ import annotations

import os
from collections import defaultdict
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from investment_agent.execution.go_live import path_drawdown_pct, profit_factor
from investment_agent.execution.paper_sim import simulate_round_trip_5m

BarsFn = Callable[[str, str], list[dict] | None]


def fetch_session_bars(ticker: str, session_date: str) -> list[dict]:
    """Load one session of 5-minute bars. Tests should pass bars in instead."""
    if intraday_source() == "massive":
        return _fetch_massive_5m(ticker, session_date)
    from investment_agent.backtest import _group_bars_by_date
    from investment_agent.providers.yfinance_bars import get_intraday_bars

    raw = get_intraday_bars(ticker, lookback_days=60, interval="5m")
    return list(_group_bars_by_date(raw).get(session_date[:10], []))


def _fetch_massive_5m(ticker: str, session_date: str) -> list[dict]:
    import json
    from urllib.parse import urlencode
    from urllib.request import urlopen

    key = os.getenv("MASSIVE_API_KEY") or os.getenv("POLYGON_API_KEY") or ""
    host = os.getenv("MASSIVE_API_BASE", "https://api.polygon.io").rstrip("/")
    day = session_date[:10]
    query = urlencode({"adjusted": "true", "sort": "asc", "limit": 50000, "apiKey": key})
    url = f"{host}/v2/aggs/ticker/{ticker.upper()}/range/5/minute/{day}/{day}?{query}"
    with urlopen(url, timeout=20) as response:  # noqa: S310 — vendor URL from env
        payload = json.loads(response.read().decode("utf-8"))
    rows = []
    for bar in payload.get("results") or []:
        stamp = datetime.fromtimestamp(bar["t"] / 1000, tz=ZoneInfo("America/New_York"))
        rows.append(
            {
                "ticker": ticker.upper(),
                "ts": stamp.isoformat(),
                "open": bar["o"],
                "high": bar["h"],
                "low": bar["l"],
                "close": bar["c"],
                "volume": bar.get("v") or 0,
                "source": "massive",
            }
        )
    return rows


def intraday_source() -> str:
    """Which intraday vendor the harness will ask for. Does not open a socket."""
    if os.getenv("MASSIVE_API_KEY") or os.getenv("POLYGON_API_KEY"):
        return "massive"
    return "yfinance"


def _entry_hour(fill_ts: str | None) -> int | None:
    if not fill_ts:
        return None
    try:
        return datetime.fromisoformat(fill_ts).hour
    except ValueError:
        return None


def _stats(nets: list[float], *, starting: float = 15_000.0) -> dict[str, Any]:
    fills = len(nets)
    wins = sum(1 for net in nets if net > 0)
    pf = profit_factor(nets)
    return {
        "fills": fills,
        "wins": wins,
        "win_rate": round(wins / fills, 4) if fills else None,
        "expectancy": round(sum(nets) / fills, 4) if fills else None,
        "total_net_pnl": round(sum(nets), 2) if nets else 0.0,
        "profit_factor": None if pf is None or pf == float("inf") else round(pf, 4),
        "drawdown_pct": round(path_drawdown_pct(starting, nets), 2),
    }


def replay_names(
    session_date: str,
    names: list[dict[str, Any]],
    bars_for: BarsFn,
    *,
    market_activity_band: str | None = None,
    allow_trade: bool | None = None,
) -> list[dict[str, Any]]:
    """Simulate every supplied name with bars for that session only.

    ``names`` must already be the point-in-time ranking. This function does
    not look at any other date.
    """
    rows: list[dict[str, Any]] = []
    for name in names:
        ticker = str(name.get("ticker") or "").upper()
        buy = name.get("limit_buy")
        sell = name.get("limit_sell")
        stop = name.get("stop")
        shares = int(name.get("shares") or 0)
        if not ticker or buy is None or sell is None or stop is None or shares < 1:
            rows.append(
                {
                    "session_date_et": session_date[:10],
                    "rank": name.get("rank"),
                    "ticker": ticker or None,
                    "filled": False,
                    "simulated": False,
                    "detail": "missing trade levels",
                }
            )
            continue
        sim = simulate_round_trip_5m(
            list(bars_for(ticker, session_date[:10]) or []),
            buy=float(buy),
            sell=float(sell),
            stop=float(stop),
            shares=shares,
            buy_fee=0.0,
            sell_fee=0.0,
            session_date=session_date[:10],
            entry_type=str(name.get("entry_type") or "standard"),
        )
        rows.append(
            {
                "session_date_et": session_date[:10],
                "rank": name.get("rank"),
                "ticker": ticker,
                "filled": bool(sim.get("filled")),
                "simulated": True,
                "net_pnl": sim.get("net_pnl"),
                "scenario": sim.get("scenario"),
                "exit_reason": sim.get("exit_reason"),
                "entry_hour": _entry_hour(sim.get("fill_ts")),
                "market_activity_band": market_activity_band,
                "allow_trade": allow_trade,
                "rules": sim.get("rules"),
            }
        )
    return rows


def summarize_replay(
    rows: list[dict[str, Any]],
    *,
    random_nets: list[float] | None = None,
    starting_cash: float = 15_000.0,
) -> dict[str, Any]:
    """Aggregate a replay. No threshold in the strategy is adjusted from this."""
    filled = [
        row for row in rows if row.get("filled") and row.get("net_pnl") is not None
    ]
    nets = [float(row["net_pnl"]) for row in filled]

    def _group(key: str) -> dict[str, Any]:
        buckets: dict[str, list[float]] = defaultdict(list)
        for row in filled:
            buckets[str(row.get(key) if row.get(key) is not None else "unknown")].append(
                float(row["net_pnl"])
            )
        return {name: _stats(values, starting=starting_cash) for name, values in sorted(buckets.items())}

    random_stats = _stats(list(random_nets or []), starting=starting_cash)
    gate_exp = _stats(nets, starting=starting_cash)["expectancy"]
    return {
        "measurement_only": True,
        "thresholds_changed": False,
        "intraday_source": intraday_source(),
        "names_logged": len(rows),
        "no_fills": sum(1 for row in rows if row.get("simulated") and not row.get("filled")),
        "overall": _stats(nets, starting=starting_cash),
        "by_rank": _group("rank"),
        "by_market_activity_band": _group("market_activity_band"),
        "by_entry_hour": _group("entry_hour"),
        "random_control": random_stats,
        "beats_random_point": (
            None
            if gate_exp is None or random_stats["expectancy"] is None
            else gate_exp > random_stats["expectancy"]
        ),
    }
