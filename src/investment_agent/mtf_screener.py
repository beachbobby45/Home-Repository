"""Capped 3%–5% multi-timeframe screener.

Five hard swing gates (5m, 1h, 1d, 1mo, 3mo) plus the Stage 0 upper
volatility cap. ``SCREENER_MODE`` defaults to ``mtf_shadow`` so this ranking
is logged beside the 14-day screener and does not replace the morning book.
"""

from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from investment_agent.overnight_funnel import (
    OVERNIGHT_ADV_MIN,
    PRICE_MAX,
    PRICE_MIN,
    SWING_PREFILTER_HIGH,
)
from investment_agent.pullback_entry import compute_pullback_trade_plan

ET = ZoneInfo("America/New_York")

MIN_SWING_PCT = 3.0
SWING_CAP_PCT = float(SWING_PREFILTER_HIGH)

SCREENER_MODE_LEGACY = "legacy_14d"
SCREENER_MODE_SHADOW = "mtf_shadow"
SCREENER_MODE_PRIMARY = "mtf_primary"
SCREENER_MODES = frozenset(
    {SCREENER_MODE_LEGACY, SCREENER_MODE_SHADOW, SCREENER_MODE_PRIMARY}
)

# Consistency points (max 45) are the hit rate on each timeframe times its weight.
CONSISTENCY_WEIGHTS = {
    "5m": 15.0,
    "1h": 10.0,
    "1d": 10.0,
    "1mo": 5.0,
    "3mo": 5.0,
}
LIQUIDITY_WEIGHT = 0.30
EDGE_WEIGHT = 0.25
NEUTRAL_EDGE_SCORE = 50.0

DEEP_N = 10
LIGHT_N = 20
NEAR_MISS_N = 25  # screener ranks #11–#35
TOP_N = DEEP_N + LIGHT_N

# Intraday sessions need more than one print so a single wide bar cannot pass.
INTRADAY_MIN_PRINTS = 2

_TIMEFRAME_RULES = {
    "5m": {"window": 5, "min_hits": 4, "min_hit_rate": None, "require_range": False, "intraday": True},
    "1h": {"window": 10, "min_hits": 7, "min_hit_rate": None, "require_range": False, "intraday": True},
    "1d": {"window": 14, "min_hits": None, "min_hit_rate": 0.70, "require_range": False, "intraday": False},
    "1mo": {"window": 21, "min_hits": None, "min_hit_rate": 0.65, "require_range": True, "intraday": False},
    "3mo": {"window": 63, "min_hits": None, "min_hit_rate": 0.60, "require_range": True, "intraday": False},
}


def resolve_screener_mode(explicit: str | None = None) -> str:
    """``SCREENER_MODE`` defaults to ``mtf_shadow``."""
    raw = (explicit if explicit is not None else os.getenv("SCREENER_MODE", SCREENER_MODE_SHADOW))
    mode = str(raw or "").strip().lower()
    if mode not in SCREENER_MODES:
        return SCREENER_MODE_SHADOW
    return mode


def swing_pct(high: float, low: float) -> float:
    """``(high - low) / low * 100``."""
    lo = float(low)
    hi = float(high)
    if lo <= 0 or hi < lo:
        return 0.0
    return (hi - lo) / lo * 100.0


@dataclass
class TimeframeSwingResult:
    timeframe: str
    sessions_checked: int
    sessions_ge_3pct: int
    hit_rate: float
    max_swing_pct: float
    range_pct: float
    passed: bool
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MtfEvaluation:
    ticker: str
    timeframes: dict[str, TimeframeSwingResult] = field(default_factory=dict)
    passed_all_timeframes: bool = False
    cap_pass: bool = False
    stage0_pass: bool = False
    passes_capped: bool = False
    avg_range_pct: float | None = None
    failed_timeframes: list[str] = field(default_factory=list)
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "timeframes": {k: v.as_dict() for k, v in self.timeframes.items()},
            "passed_all_timeframes": self.passed_all_timeframes,
            "cap_pass": self.cap_pass,
            "stage0_pass": self.stage0_pass,
            "passes_capped": self.passes_capped,
            "avg_range_pct": self.avg_range_pct,
            "failed_timeframes": list(self.failed_timeframes),
            "timeframes_failed": len(self.failed_timeframes),
            "reason": self.reason,
        }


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


def _in_regular_hours(bar: dict) -> bool:
    dt = _bar_dt(bar)
    if dt is None:
        return True
    minutes = dt.hour * 60 + dt.minute
    return 9 * 60 + 30 <= minutes < 16 * 60


def _session_key(bar: dict) -> str | None:
    for key in ("session_date", "date"):
        raw = bar.get(key)
        if raw:
            return str(raw)[:10]
    dt = _bar_dt(bar)
    if dt is None:
        return None
    return dt.date().isoformat()


def _usable_bar(bar: dict) -> bool:
    if bar.get("interpolated"):
        return False
    try:
        low = float(bar["low"])
        high = float(bar["high"])
    except (KeyError, TypeError, ValueError):
        return False
    return low > 0 and high >= low


def _grouped_sessions(bars: list[dict] | None) -> list[tuple[str, list[dict]]]:
    groups: dict[str, list[dict]] = {}
    for bar in bars or []:
        if not _usable_bar(bar) or not _in_regular_hours(bar):
            continue
        key = _session_key(bar)
        if not key:
            continue
        groups.setdefault(key, []).append(bar)
    return [(day, groups[day]) for day in sorted(groups)]


def _evaluate_window(
    timeframe: str,
    swings: list[tuple[float, bool]],
    *,
    range_pct: float,
    min_swing_pct: float,
) -> TimeframeSwingResult:
    rule = _TIMEFRAME_RULES[timeframe]
    window = int(rule["window"])
    chosen = swings[-window:]
    checked = len(chosen)
    hits = sum(1 for swing, tradable in chosen if tradable and swing + 1e-9 >= min_swing_pct)
    hit_rate = (hits / checked) if checked else 0.0
    max_swing = max((swing for swing, _ in chosen), default=0.0)
    enough = checked >= window
    if rule["min_hits"] is not None:
        rate_ok = hits >= int(rule["min_hits"])
    else:
        rate_ok = hit_rate + 1e-12 >= float(rule["min_hit_rate"])
    range_ok = True
    if rule["require_range"]:
        range_ok = range_pct + 1e-9 >= min_swing_pct
    passed = bool(enough and rate_ok and range_ok)
    if not enough:
        reason = f"need_{window}_sessions"
    elif not rate_ok:
        reason = "hit_rate"
    elif not range_ok:
        reason = "window_range"
    else:
        reason = "pass"
    return TimeframeSwingResult(
        timeframe=timeframe,
        sessions_checked=checked,
        sessions_ge_3pct=hits,
        hit_rate=round(hit_rate, 6),
        max_swing_pct=round(max_swing, 6),
        range_pct=round(range_pct, 6),
        passed=passed,
        reason=reason,
    )


def _intraday_swings(
    bars: list[dict] | None,
    *,
    min_swing_pct: float,
) -> tuple[list[tuple[float, bool]], float]:
    sessions = _grouped_sessions(bars)
    swings: list[tuple[float, bool]] = []
    range_high = 0.0
    range_low = 0.0
    for _day, session_bars in sessions:
        highs = [float(b["high"]) for b in session_bars]
        lows = [float(b["low"]) for b in session_bars]
        hi = max(highs)
        lo = min(lows)
        swing = swing_pct(hi, lo)
        tradable = len(session_bars) >= INTRADAY_MIN_PRINTS
        swings.append((swing, tradable))
        if range_low <= 0 or lo < range_low:
            range_low = lo
        if hi > range_high:
            range_high = hi
    window_range = swing_pct(range_high, range_low) if range_low > 0 else 0.0
    return swings, window_range


def _daily_swings(bars: list[dict] | None) -> tuple[list[tuple[float, bool]], list[dict]]:
    usable = [b for b in (bars or []) if _usable_bar(b)]
    usable.sort(key=lambda b: _session_key(b) or "")
    swings = [(swing_pct(float(b["high"]), float(b["low"])), True) for b in usable]
    return swings, usable


def _window_range(bars: list[dict]) -> float:
    if not bars:
        return 0.0
    hi = max(float(b["high"]) for b in bars)
    lo = min(float(b["low"]) for b in bars)
    return swing_pct(hi, lo)


def passes_swing_cap(avg_range_pct: float | None, *, swing_cap: float = SWING_CAP_PCT) -> bool:
    """Stage 0 upper cap. Exactly ``swing_cap`` passes; anything above fails."""
    if avg_range_pct is None:
        return False
    try:
        value = float(avg_range_pct)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    return value <= float(swing_cap) + 1e-9


def stage0_quality_score(
    adv_dollar: float | None,
    last_close: float | None,
    *,
    adv_min: float = OVERNIGHT_ADV_MIN,
    price_min: float = PRICE_MIN,
    price_max: float = PRICE_MAX,
) -> float:
    """0–100 liquidity and price quality. $5M ADV scores 50; $500M+ scores 100."""
    try:
        price = float(last_close or 0)
        adv = float(adv_dollar or 0)
    except (TypeError, ValueError):
        return 0.0
    if price < price_min or price > price_max or adv < adv_min or adv_min <= 0:
        return 0.0
    span = math.log10(100.0)  # $5M → $500M
    adv_unit = min(1.0, max(0.0, math.log10(adv / adv_min) / span))
    return round(50.0 + 50.0 * adv_unit, 4)


def counterfactual_edge_score(expectancy: float | None) -> float:
    """0–100. Missing history stays at the neutral prior of 50."""
    if expectancy is None:
        return NEUTRAL_EDGE_SCORE
    try:
        value = float(expectancy)
    except (TypeError, ValueError):
        return NEUTRAL_EDGE_SCORE
    return max(0.0, min(100.0, NEUTRAL_EDGE_SCORE + value))


def consistency_points(timeframes: dict[str, TimeframeSwingResult]) -> float:
    total = 0.0
    for name, weight in CONSISTENCY_WEIGHTS.items():
        result = timeframes.get(name)
        hit_rate = float(result.hit_rate) if result is not None else 0.0
        total += weight * max(0.0, min(1.0, hit_rate))
    return total


def composite_mtf_score(
    timeframes: dict[str, TimeframeSwingResult],
    *,
    quality: float,
    edge: float,
) -> float:
    """45% consistency + 30% Stage 0 quality + 25% counterfactual edge."""
    score = consistency_points(timeframes) + LIQUIDITY_WEIGHT * quality + EDGE_WEIGHT * edge
    return round(max(0.0, min(100.0, score)), 4)


def evaluate_ticker_mtf(
    bars_by_tf: dict[str, list[dict]] | None,
    *,
    ticker: str = "",
    min_swing_pct: float = MIN_SWING_PCT,
    avg_range_pct: float | None = None,
    swing_cap: float = SWING_CAP_PCT,
    adv_dollar: float | None = None,
    last_close: float | None = None,
) -> MtfEvaluation:
    """Evaluate all five timeframes. 1mo and 3mo fall back to the daily bars."""
    bars = bars_by_tf or {}
    daily = list(bars.get("1d") or bars.get("day") or [])
    five = list(bars.get("5m") or bars.get("5minute") or [])
    hour = list(bars.get("1h") or bars.get("hour") or bars.get("60m") or [])
    monthly = list(bars.get("1mo") or daily)
    quarterly = list(bars.get("3mo") or daily)

    frames: dict[str, TimeframeSwingResult] = {}
    intraday_source = {"5m": five, "1h": hour}
    for name in ("5m", "1h"):
        swings, _range = _intraday_swings(intraday_source[name], min_swing_pct=min_swing_pct)
        frames[name] = _evaluate_window(
            name,
            swings,
            range_pct=_range,
            min_swing_pct=min_swing_pct,
        )
    daily_swings, daily_bars = _daily_swings(daily)
    frames["1d"] = _evaluate_window(
        "1d",
        daily_swings,
        range_pct=_window_range(daily_bars[-14:]),
        min_swing_pct=min_swing_pct,
    )
    mo_swings, mo_bars = _daily_swings(monthly)
    frames["1mo"] = _evaluate_window(
        "1mo",
        mo_swings,
        range_pct=_window_range(mo_bars[-21:]),
        min_swing_pct=min_swing_pct,
    )
    q_swings, q_bars = _daily_swings(quarterly)
    frames["3mo"] = _evaluate_window(
        "3mo",
        q_swings,
        range_pct=_window_range(q_bars[-63:]),
        min_swing_pct=min_swing_pct,
    )

    failed = [name for name, result in frames.items() if not result.passed]
    all_tf = not failed
    cap_ok = passes_swing_cap(avg_range_pct, swing_cap=swing_cap)
    quality = stage0_quality_score(adv_dollar, last_close)
    stage0_ok = cap_ok and quality > 0
    if adv_dollar is None and last_close is None and cap_ok:
        # Timeframe-only callers that omit liquidity still record the cap.
        stage0_ok = False
    reasons = []
    if not all_tf:
        reasons.append("timeframe:" + ",".join(failed))
    if not cap_ok:
        reasons.append("swing_cap")
    if quality <= 0 and (adv_dollar is not None or last_close is not None):
        reasons.append("stage0_liquidity")
    return MtfEvaluation(
        ticker=str(ticker or "").upper(),
        timeframes=frames,
        passed_all_timeframes=all_tf,
        cap_pass=cap_ok,
        stage0_pass=stage0_ok,
        passes_capped=bool(all_tf and stage0_ok),
        avg_range_pct=None if avg_range_pct is None else float(avg_range_pct),
        failed_timeframes=failed,
        reason="pass" if all_tf and stage0_ok else ";".join(reasons) or "fail",
    )


def score_mtf_candidates(
    candidates: list[dict],
    *,
    min_swing_pct: float = MIN_SWING_PCT,
    swing_cap: float = SWING_CAP_PCT,
) -> dict[str, Any]:
    """Rank names that pass every timeframe and the 5% upper cap."""
    ranked: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for raw in candidates:
        ticker = str(raw.get("ticker") or "").upper()
        if not ticker:
            continue
        avg_range = raw.get("avg_range_pct")
        adv = raw.get("adv_dollar")
        price = raw.get("last_close")
        evaluation = evaluate_ticker_mtf(
            raw.get("bars_by_tf") or {},
            ticker=ticker,
            min_swing_pct=min_swing_pct,
            avg_range_pct=avg_range,
            swing_cap=swing_cap,
            adv_dollar=adv,
            last_close=price,
        )
        quality = stage0_quality_score(adv, price)
        if raw.get("counterfactual_expectancy") is None:
            edge = NEUTRAL_EDGE_SCORE
        else:
            edge = counterfactual_edge_score(raw.get("counterfactual_expectancy"))
        score = composite_mtf_score(evaluation.timeframes, quality=quality, edge=edge)
        row = {
            "ticker": ticker,
            "mtf_score": score,
            "quality_score": quality,
            "edge_score": edge,
            "consistency_points": round(consistency_points(evaluation.timeframes), 4),
            "avg_range_pct": evaluation.avg_range_pct,
            "adv_dollar": adv,
            "last_close": price,
            "passed_all_timeframes": evaluation.passed_all_timeframes,
            "cap_pass": evaluation.cap_pass,
            "stage0_pass": evaluation.stage0_pass,
            "passes_capped": evaluation.passes_capped,
            "failed_timeframes": list(evaluation.failed_timeframes),
            "timeframes_failed": len(evaluation.failed_timeframes),
            "timeframes": {k: v.as_dict() for k, v in evaluation.timeframes.items()},
            "reason": evaluation.reason,
            "counterfactual_expectancy": raw.get("counterfactual_expectancy"),
        }
        if evaluation.passes_capped:
            ranked.append(row)
        else:
            rejected.append(row)
    ranked.sort(key=lambda r: (-float(r["mtf_score"]), -float(r.get("adv_dollar") or 0), r["ticker"]))
    for index, row in enumerate(ranked, start=1):
        row["rank"] = index
    return {
        "ranked": ranked,
        "rejected": rejected,
        "swing_cap": swing_cap,
        "min_swing_pct": min_swing_pct,
        "screener_mode": resolve_screener_mode(),
    }


def split_top30(
    ranked: list[dict],
    special_watch: list[str] | None = None,
    *,
    deploy_dollar: float = 15_000.0,
) -> dict[str, Any]:
    """Deep 10 get pullback brackets. Light 20 do not. Special Watch stays pinned."""
    pinned = []
    seen_pin: set[str] = set()
    for ticker in special_watch or []:
        symbol = str(ticker or "").upper().strip()
        if symbol and symbol not in seen_pin:
            seen_pin.add(symbol)
            pinned.append(symbol)

    deep_rows = []
    for row in ranked[:DEEP_N]:
        item = dict(row)
        item["tier"] = "deep"
        item["bracket"] = _deep_bracket(item, deploy_dollar=deploy_dollar)
        item["pinned_special_watch"] = item["ticker"] in seen_pin
        deep_rows.append(item)
    light_rows = []
    for row in ranked[DEEP_N:TOP_N]:
        item = dict(row)
        item["tier"] = "light"
        item["bracket"] = None
        item["pinned_special_watch"] = item["ticker"] in seen_pin
        light_rows.append(item)
    near_rows = []
    for row in ranked[DEEP_N : DEEP_N + NEAR_MISS_N]:
        item = dict(row)
        item["tier"] = "near_miss"
        item["bracket"] = None
        item["pinned_special_watch"] = item["ticker"] in seen_pin
        near_rows.append(item)
    pool = []
    for row in ranked[DEEP_N + NEAR_MISS_N :]:
        item = dict(row)
        item["tier"] = "candidate_pool"
        item["bracket"] = None
        item["pinned_special_watch"] = item["ticker"] in seen_pin
        pool.append(item)
    return {
        "deep_tier_top10": deep_rows,
        "light_tier_20": light_rows,
        "near_miss": near_rows,
        "candidate_pool": pool,
        "pinned_special_watch": pinned,
        "e4_universe": [row["ticker"] for row in deep_rows[:5]],
    }


def _deep_bracket(row: dict, *, deploy_dollar: float) -> dict | None:
    price = row.get("last_close")
    avg_range = row.get("avg_range_pct")
    try:
        session_open = float(price or 0)
        avg = float(avg_range or 0)
    except (TypeError, ValueError):
        return None
    if session_open <= 0 or avg <= 0:
        return None
    plan = compute_pullback_trade_plan(
        session_open=session_open,
        avg_range_pct=avg,
        deploy_dollar=deploy_dollar,
    )
    if not plan:
        return None
    return {
        "entry_price": plan.get("limit_buy_price"),
        "target_price": plan.get("target_price"),
        "stop_price": plan.get("stop_price"),
        "shares": plan.get("shares"),
        "stop_risk_dollars": plan.get("stop_risk_dollars"),
    }


def watchlist_desired_rows(
    ranked: list[dict],
    special_watch: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Screener state for names that passed. Active membership is applied later."""
    plan = split_top30(ranked, special_watch)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    mapping = (
        ("active_top10", plan["deep_tier_top10"]),
        ("near_miss", plan["near_miss"]),
        ("candidate_pool", plan["candidate_pool"]),
    )
    for state, group in mapping:
        for row in group:
            ticker = row["ticker"]
            if ticker in seen:
                continue
            seen.add(ticker)
            rows.append(
                {
                    "ticker": ticker,
                    "desired_state": state,
                    "rank": row.get("rank"),
                    "mtf_score": row.get("mtf_score"),
                    "passed": True,
                    "timeframes_failed": int(row.get("timeframes_failed") or 0),
                    "stage0_pass": bool(row.get("stage0_pass")),
                    "pinned": ticker in set(plan["pinned_special_watch"]),
                    "avg_range_pct": row.get("avg_range_pct"),
                    "timeframes": row.get("timeframes"),
                }
            )
    for ticker in plan["pinned_special_watch"]:
        if ticker in seen:
            continue
        seen.add(ticker)
        rows.append(
            {
                "ticker": ticker,
                "desired_state": "pinned_special_watch",
                "rank": None,
                "mtf_score": None,
                "passed": False,
                "timeframes_failed": 5,
                "stage0_pass": False,
                "pinned": True,
                "avg_range_pct": None,
                "timeframes": None,
            }
        )
    return rows


def run_mtf_shadow_cycle(
    conn: Any,
    candidates: list[dict],
    *,
    session_date: str,
    special_watch: list[str] | None = None,
    counterfactual_bars: dict[str, list[dict]] | None = None,
    counterfactual_intervals: dict[str, str] | None = None,
    seed_if_empty: bool = True,
) -> dict[str, Any]:
    """Score, update the rolling book, run path-order counterfactuals, suggest only.

    Does not change ``gate_approved`` or ``all_signals``. Does not auto-swap
    the approved Top-10. Saves the capped screener's top 5 as the E4 universe.
    """
    from investment_agent.counterfactual_near_miss import run_near_miss_counterfactuals
    from investment_agent.e4_trend_shadow import save_e4_universe
    from investment_agent.rolling_watchlist import (
        STATUS_PENDING,
        emit_watchlist_suggestions,
        list_suggestions,
        update_rolling_watchlist_state,
    )

    scored = score_mtf_candidates(candidates)
    plan = split_top30(scored["ranked"], special_watch)
    desired = watchlist_desired_rows(scored["ranked"], special_watch)
    seen = {row["ticker"] for row in desired}
    for row in scored["rejected"]:
        ticker = row["ticker"]
        if ticker in seen:
            continue
        seen.add(ticker)
        desired.append(
            {
                "ticker": ticker,
                "desired_state": "candidate_pool",
                "rank": None,
                "mtf_score": row.get("mtf_score"),
                "passed": False,
                "timeframes_failed": int(row.get("timeframes_failed") or 0),
                "stage0_pass": bool(row.get("stage0_pass") and row.get("cap_pass")),
                "pinned": ticker in set(plan["pinned_special_watch"]),
                "avg_range_pct": row.get("avg_range_pct"),
                "timeframes": row.get("timeframes"),
            }
        )
    state = update_rolling_watchlist_state(
        conn,
        desired,
        session_date=session_date,
        special_watch=special_watch,
        seed_if_empty=seed_if_empty,
    )
    cohorts = []
    active = set(state["active_top10"])
    for row in plan["deep_tier_top10"]:
        cohorts.append({**row, "cohort": "active_top10" if row["ticker"] in active else "near_miss"})
    for row in plan["near_miss"]:
        if row["ticker"] in {item["ticker"] for item in cohorts}:
            continue
        cohorts.append({**row, "cohort": "active_top10" if row["ticker"] in active else "near_miss"})
    for ticker in active:
        if ticker not in {item["ticker"] for item in cohorts}:
            cohorts.append({"ticker": ticker, "cohort": "active_top10", "rank": None, "last_close": None, "avg_range_pct": None})
    cf = run_near_miss_counterfactuals(
        conn,
        session_date,
        cohorts,
        counterfactual_bars or {},
        bar_interval_by_ticker=counterfactual_intervals,
    )
    suggestions = emit_watchlist_suggestions(conn, session_date=session_date)
    pending_count = len(list_suggestions(conn, status=STATUS_PENDING))
    universe = save_e4_universe(
        conn,
        [row["ticker"] for row in plan["deep_tier_top10"][:5]],
        session_date=session_date,
    )
    return {
        "ok": True,
        "session_date_et": session_date[:10],
        "screener_mode": resolve_screener_mode(),
        "ranked": scored["ranked"],
        "rejected_count": len(scored["rejected"]),
        "tiers": {
            "deep_tier_top10": [row["ticker"] for row in plan["deep_tier_top10"]],
            "light_tier_20": [row["ticker"] for row in plan["light_tier_20"]],
            "near_miss_tickers": [row["ticker"] for row in plan["near_miss"]],
            "pinned_special_watch": plan["pinned_special_watch"],
        },
        "mtf_scores": [
            {
                "ticker": row["ticker"],
                "rank": row["rank"],
                "mtf_score": row["mtf_score"],
                "timeframes": {
                    name: {"passed": frame["passed"], "hit_rate": frame["hit_rate"]}
                    for name, frame in row["timeframes"].items()
                },
            }
            for row in scored["ranked"][:TOP_N]
        ],
        "watchlist": state,
        "counterfactuals": cf,
        "suggestions": suggestions,
        "pending_suggestions_count": pending_count,
        "e4_universe": universe,
        "auto_swap": False,
    }


def attach_mtf_to_handoff(
    conn: Any,
    cycle: dict[str, Any],
    *,
    db_path: Any = None,
) -> dict[str, Any]:
    """Merge a shadow cycle onto the overnight handoff. Legacy shortlist stays."""
    from investment_agent.overnight_funnel import load_overnight_handoff, save_overnight_handoff

    handoff = load_overnight_handoff(conn, db_path=db_path) or {}
    tiers = cycle.get("tiers") or {}
    handoff["screener_mode"] = cycle.get("screener_mode") or resolve_screener_mode()
    handoff["mtf_scores"] = cycle.get("mtf_scores") or []
    handoff["deep_tier_top10"] = tiers.get("deep_tier_top10") or []
    handoff["light_tier_20"] = tiers.get("light_tier_20") or []
    handoff["near_miss_tickers"] = tiers.get("near_miss_tickers") or []
    handoff["pinned_special_watch"] = tiers.get("pinned_special_watch") or []
    handoff["pending_suggestions_count"] = cycle.get("pending_suggestions_count") or 0
    handoff["e4_universe"] = cycle.get("e4_universe") or []
    if "shortlist" not in handoff:
        handoff["shortlist"] = []
        handoff.setdefault("generated_at", "")
        handoff.setdefault("session_date_et", cycle.get("session_date_et"))
    save_overnight_handoff(conn, handoff, db_path=db_path)
    return handoff
