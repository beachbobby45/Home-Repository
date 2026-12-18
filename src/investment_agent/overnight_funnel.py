"""Overnight larger-universe research funnel → morning shortlist handoff.

Phases 1–2 (shippable):
  Stage 0  — cheap liquidity / price / bars / swing pre-filter
  Stage 1–2 — reuse period screener + Opportunity Score on survivors
  Stage 3  — plan sketch (entry / stop / target / size) for top names
  Stage 5  — morning handoff shortlist (20–50), always union Tony's Special Watch

Does **not** touch MA day-gate thresholds (preserve ≥60 and SPY 20d > 0,
produce ≥50, flip/exit floor 45).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from investment_agent.account import build_dashboard_summary, get_setting, set_setting
from investment_agent.db import DEFAULT_DB_PATH, get_active_watchlist
from investment_agent.liquidity import MIN_ADV_DOLLAR
from investment_agent.period_screener import build_ranked_candidates
from investment_agent.pullback_entry import compute_pullback_trade_plan
from investment_agent.stock_team import _latest_metrics, build_analysis_card
from investment_agent.strategy import REGIME_ONLY_TICKERS
from investment_agent.trading_day import compute_trade_plan
from investment_agent.watchlist import (
    get_special_watch_extras,
    load_preset_tickers,
    merge_special_watch_tickers,
    upsert_tickers,
)

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")

# Tony's production Special Watch (dashboard "Special Watch — US AI Data Centers").
# Candidates considered: datacenter_us preset, special_watch_extras:*, starter10.
# Clearest production list = datacenter_us (+ manual extras in app_settings).
SPECIAL_WATCH_PRESET = "datacenter_us"

# Phase B Stage 0 overnight ADV$ floor (stricter than live Step 3 $2M).
OVERNIGHT_ADV_MIN = 5_000_000.0
# Phase A (S&P-sized) can keep live floor when universe_preset is sp500/active-only.
PHASE_A_ADV_MIN = MIN_ADV_DOLLAR

PRICE_MIN = 5.0
PRICE_MAX = 500.0
MIN_BARS = 20
SWING_PREFILTER_LOW = 1.5
SWING_PREFILTER_HIGH = 5.0

DEFAULT_SHORTLIST_SIZE = 30
MIN_SHORTLIST_SIZE = 20
MAX_SHORTLIST_SIZE = 50
PLAN_SKETCH_TOP_N = 60
RESEARCH_OPPORTUNITY_FLOOR = 65
SHADOW_OPPORTUNITY_FLOOR = 60

HANDOFF_SETTING_KEY = "overnight_shortlist_latest"
HANDOFF_FILENAME = "overnight_shortlist.json"
SCHEMA_VERSION = 1


def handoff_path(db_path: Path | None = None) -> Path:
    root = (db_path or DEFAULT_DB_PATH).resolve().parent
    return root / HANDOFF_FILENAME


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _today_et() -> str:
    return datetime.now(ET).date().isoformat()


def _screener_mode() -> str:
    from investment_agent.mtf_screener import resolve_screener_mode

    return resolve_screener_mode()


def load_special_watch_tickers(
    conn: sqlite3.Connection,
    *,
    preset: str = SPECIAL_WATCH_PRESET,
) -> list[str]:
    """Tony's Special Watch: preset file + manual extras (forced into morning shortlist)."""
    name = preset.lower().strip() or SPECIAL_WATCH_PRESET
    extras = get_special_watch_extras(conn, name)
    try:
        return merge_special_watch_tickers(name, extras)
    except ValueError:
        # Unknown preset name — fall back to file-only if present.
        try:
            return load_preset_tickers(name)
        except (ValueError, FileNotFoundError):
            return list(extras)


def resolve_universe_tickers(
    conn: sqlite3.Connection,
    *,
    universe_preset: str | None = None,
    tickers: list[str] | None = None,
) -> list[str]:
    if tickers:
        seen: set[str] = set()
        out: list[str] = []
        for t in tickers:
            u = t.strip().upper()
            if u and u not in seen:
                seen.add(u)
                out.append(u)
        return out
    if universe_preset:
        return load_preset_tickers(universe_preset)
    return get_active_watchlist(conn)


def _bar_count(conn: sqlite3.Connection, ticker: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM ohlcv_daily WHERE ticker = ?",
        (ticker.upper(),),
    ).fetchone()
    return int(row["c"] if row else 0)


def stage0_filter_eligible(
    conn: sqlite3.Connection,
    tickers: list[str],
    *,
    adv_min: float = OVERNIGHT_ADV_MIN,
    price_min: float = PRICE_MIN,
    price_max: float = PRICE_MAX,
    swing_low: float = SWING_PREFILTER_LOW,
    swing_high: float = SWING_PREFILTER_HIGH,
    min_bars: int = MIN_BARS,
    apply_swing_prefilter: bool = True,
) -> dict:
    """Cheap Stage 0 cut before ranking. Regime ETFs always kept for MA/regime."""
    metrics = {row["ticker"]: row for row in _latest_metrics(conn)}
    eligible: list[dict] = []
    rejected: list[dict] = []

    def _mfloat(row: sqlite3.Row | None, key: str) -> float:
        if row is None:
            return 0.0
        return float(row[key] or 0)

    for ticker in tickers:
        if ticker in REGIME_ONLY_TICKERS:
            m_reg = metrics.get(ticker)
            eligible.append(
                {
                    "ticker": ticker,
                    "regime_only": True,
                    "adv_dollar": _mfloat(m_reg, "adv_dollar"),
                    "last_close": _mfloat(m_reg, "last_close"),
                    "avg_range_pct": _mfloat(m_reg, "avg_range_pct"),
                    "stage0_pass": True,
                    "reason": "regime_etf",
                }
            )
            continue

        m = metrics.get(ticker)
        if m is None:
            rejected.append({"ticker": ticker, "reason": "missing_metrics"})
            continue
        bars = _bar_count(conn, ticker)
        if bars < min_bars:
            rejected.append({"ticker": ticker, "reason": "insufficient_bars", "bars": bars})
            continue
        adv = float(m["adv_dollar"] or 0)
        close = float(m["last_close"] or m["last_quote"] or 0)
        avg_range = float(m["avg_range_pct"] or 0)
        if adv < adv_min:
            rejected.append({"ticker": ticker, "reason": "adv_below_floor", "adv_dollar": adv})
            continue
        if close < price_min or close > price_max:
            rejected.append(
                {"ticker": ticker, "reason": "price_out_of_band", "last_close": close}
            )
            continue
        if apply_swing_prefilter and (
            avg_range < swing_low or avg_range > swing_high
        ):
            rejected.append(
                {
                    "ticker": ticker,
                    "reason": "swing_prefilter",
                    "avg_range_pct": avg_range,
                }
            )
            continue
        eligible.append(
            {
                "ticker": ticker,
                "regime_only": False,
                "adv_dollar": adv,
                "last_close": close,
                "avg_range_pct": avg_range,
                "stage0_pass": True,
                "reason": "ok",
            }
        )

    tradeable = [e for e in eligible if not e.get("regime_only")]
    return {
        "universe_size": len(tickers),
        "eligible_count": len(eligible),
        "tradeable_eligible": len(tradeable),
        "rejected_count": len(rejected),
        "adv_min": adv_min,
        "eligible": eligible,
        "rejected": rejected,
    }


def _attach_plan(
    conn: sqlite3.Connection,
    row: dict,
    *,
    deploy: float,
    net_target: float,
    metrics_by_ticker: dict[str, sqlite3.Row],
) -> dict:
    sym = row["ticker"]
    m = metrics_by_ticker.get(sym)
    session_open = (
        float(m["last_quote"] if m else 0)
        or float(m["last_close"] if m else 0)
        or float(row.get("last_close") or 0)
        or float(row.get("entry_price") or 0)
    )
    avg_range = float(row.get("avg_range_pct") or (m["avg_range_pct"] if m else 0) or 0)
    card = build_analysis_card(m, deploy) if m else None
    size = float(card.suggested_size) if card else float(row.get("suggested_size") or deploy)
    plan: dict = {}
    if session_open and avg_range > 0:
        plan = compute_pullback_trade_plan(
            session_open=session_open,
            avg_range_pct=avg_range,
            deploy_dollar=size,
            net_target=net_target,
        )
    elif session_open:
        plan = compute_trade_plan(
            entry_price=session_open,
            deploy_dollar=size,
            net_target=net_target,
        )
    plan_complete = bool(
        plan.get("limit_buy_price") or plan.get("entry_price")
    ) and bool(plan.get("stop_price")) and bool(
        plan.get("target_price") or plan.get("limit_sell_price")
    ) and bool(plan.get("shares") or plan.get("recommended_shares"))
    return {
        **row,
        "session_open": plan.get("session_open") or session_open or None,
        "limit_buy_price": plan.get("limit_buy_price"),
        "entry_price": plan.get("limit_buy_price") or plan.get("entry_price"),
        "target_price": plan.get("target_price") or plan.get("limit_sell_price"),
        "stop_price": plan.get("stop_price"),
        "recommended_shares": plan.get("shares"),
        "suggested_size": round(size, 0),
        "pullback_pct": plan.get("pullback_pct"),
        "plan_complete": plan_complete,
        "step3_pass": card is not None,
    }


def _rank_key(row: dict) -> tuple:
    return (
        -(float(row.get("opportunity_score") or row.get("score") or 0)),
        -(float(row.get("dollar_hit_rate_pct") or 0)),
        -(float(row.get("adv_dollar") or 0)),
        str(row.get("ticker") or ""),
    )


def build_shortlist_rows(
    scored: list[dict],
    *,
    special_watch: list[str],
    target_size: int = DEFAULT_SHORTLIST_SIZE,
    force_special_watch: bool = True,
) -> list[dict]:
    """Order scored research book and union Special Watch (forced evaluate)."""
    size = max(MIN_SHORTLIST_SIZE, min(int(target_size), MAX_SHORTLIST_SIZE))
    ordered = sorted(scored, key=_rank_key)
    by_ticker = {r["ticker"]: dict(r) for r in ordered}

    shortlist: list[dict] = []
    seen: set[str] = set()

    # Band A: plan-complete first (up to 10), then fill by score.
    plan_ready = [r for r in ordered if r.get("plan_complete") and r["ticker"] not in REGIME_ONLY_TICKERS]
    for r in plan_ready[:10]:
        row = {**r, "band": "A", "forced_special_watch": False}
        shortlist.append(row)
        seen.add(r["ticker"])

    for r in ordered:
        if len(shortlist) >= size:
            break
        if r["ticker"] in seen or r["ticker"] in REGIME_ONLY_TICKERS:
            continue
        band = "B" if len(shortlist) < 20 else "C"
        shortlist.append({**r, "band": band, "forced_special_watch": False})
        seen.add(r["ticker"])

    if force_special_watch:
        for ticker in special_watch:
            if ticker in REGIME_ONLY_TICKERS:
                continue
            if ticker in seen:
                # Already on shortlist — mark as special-watch member.
                for row in shortlist:
                    if row["ticker"] == ticker:
                        row["special_watch"] = True
                        break
                continue
            base = by_ticker.get(ticker, {"ticker": ticker})
            shortlist.append(
                {
                    **base,
                    "ticker": ticker,
                    "band": "C",
                    "forced_special_watch": True,
                    "special_watch": True,
                    "plan_complete": bool(base.get("plan_complete")),
                    "reason": base.get("reason") or "forced_special_watch",
                }
            )
            seen.add(ticker)

    # Regime ETFs for MA (never trade picks).
    for etf in sorted(REGIME_ONLY_TICKERS):
        if etf in seen:
            continue
        shortlist.append(
            {
                "ticker": etf,
                "band": "regime",
                "regime_only": True,
                "forced_special_watch": False,
                "plan_complete": False,
            }
        )
        seen.add(etf)

    for row in shortlist:
        row.setdefault("special_watch", row["ticker"] in set(special_watch))

    return shortlist


def union_special_watch_into_shortlist(
    shortlist: list[dict],
    special_watch: list[str],
) -> list[dict]:
    """Idempotent morning guarantee: every Special Watch name is present."""
    return build_shortlist_rows(
        [r for r in shortlist if not r.get("regime_only")],
        special_watch=special_watch,
        target_size=max(len(shortlist), DEFAULT_SHORTLIST_SIZE),
        force_special_watch=True,
    )


def run_overnight_funnel(
    conn: sqlite3.Connection,
    *,
    universe_preset: str | None = None,
    tickers: list[str] | None = None,
    shortlist_size: int = DEFAULT_SHORTLIST_SIZE,
    adv_min: float | None = None,
    apply_swing_prefilter: bool = True,
    special_watch_preset: str = SPECIAL_WATCH_PRESET,
    force_special_watch: bool = True,
    period_days: int = 14,
    persist: bool = True,
    db_path: Path | None = None,
) -> dict:
    """Run Stages 0→3→5 and optionally persist morning handoff artifact."""
    universe = resolve_universe_tickers(
        conn, universe_preset=universe_preset, tickers=tickers
    )
    # Phase A (≤550 names / sp500): use live $2M floor; Phase B+ r1000: $5M.
    if adv_min is None:
        if universe_preset and universe_preset.lower().strip() in ("r1000", "liquid_us"):
            adv_min = OVERNIGHT_ADV_MIN
        elif len(universe) > 600:
            adv_min = OVERNIGHT_ADV_MIN
        else:
            adv_min = PHASE_A_ADV_MIN

    stage0 = stage0_filter_eligible(
        conn,
        universe,
        adv_min=float(adv_min),
        apply_swing_prefilter=apply_swing_prefilter,
    )
    eligible_set = {
        e["ticker"] for e in stage0["eligible"] if not e.get("regime_only")
    }

    summary = build_dashboard_summary(conn)
    deploy = float(summary.tradable_cash or 10_000)
    net_target = float(summary.daily_target or 150)
    metrics_by_ticker = {row["ticker"]: row for row in _latest_metrics(conn)}

    ranked_payload = build_ranked_candidates(
        conn,
        period_days=period_days,
        require_dollar_rank_gate=False,
        require_opportunity_floor=False,
        tradable_cash=deploy,
        net_target=net_target,
    )
    ranked = ranked_payload.get("ranked", [])
    excluded = ranked_payload.get("excluded", [])

    # Prefer ranked + excluded (still scored) limited to Stage 0 survivors.
    scored_map: dict[str, dict] = {}
    for row in ranked + excluded:
        t = row.get("ticker")
        if not t or t not in eligible_set:
            continue
        scored_map[t] = dict(row)

    # Eligible names missing from screener still get a thin row from metrics.
    for e in stage0["eligible"]:
        t = e["ticker"]
        if e.get("regime_only") or t in scored_map:
            continue
        m = metrics_by_ticker.get(t)
        scored_map[t] = {
            "ticker": t,
            "opportunity_score": None,
            "score": 0.0,
            "dollar_hit_rate_pct": 0.0,
            "adv_dollar": e.get("adv_dollar"),
            "avg_range_pct": e.get("avg_range_pct"),
            "live_pass_today": False,
            "passes_opportunity_floor": False,
        }

    research: list[dict] = []
    shadow: list[dict] = []
    for t, row in scored_map.items():
        opp = row.get("opportunity_score")
        opp_f = float(opp) if opp is not None else None
        enriched = _attach_plan(
            conn, row, deploy=deploy, net_target=net_target, metrics_by_ticker=metrics_by_ticker
        )
        if opp_f is not None and opp_f >= RESEARCH_OPPORTUNITY_FLOOR:
            research.append(enriched)
        elif opp_f is not None and opp_f >= SHADOW_OPPORTUNITY_FLOOR:
            shadow.append(enriched)
        else:
            # Still allow Stage 0 survivors with period rank score into research book
            # when opportunity is missing (fresh mid-caps).
            if opp_f is None and float(row.get("score") or 0) > 0:
                research.append(enriched)
            else:
                shadow.append(enriched)

    research.sort(key=_rank_key)
    shadow.sort(key=_rank_key)

    # Stage 3 plan sketch already attached; mark top N plan targets.
    plan_pool = research[:PLAN_SKETCH_TOP_N]
    plan_complete_count = sum(1 for r in plan_pool if r.get("plan_complete"))

    special_watch = load_special_watch_tickers(conn, preset=special_watch_preset)
    # Ensure special-watch names get plan sketch even if not Stage 0 / research.
    special_scored: list[dict] = list(research)
    have = {r["ticker"] for r in special_scored}
    for t in special_watch:
        if t in have or t in REGIME_ONLY_TICKERS:
            continue
        m_sw = metrics_by_ticker.get(t)
        base = scored_map.get(t) or {
            "ticker": t,
            "opportunity_score": None,
            "score": 0.0,
            "adv_dollar": float(m_sw["adv_dollar"] or 0) if m_sw else 0.0,
            "avg_range_pct": float(m_sw["avg_range_pct"] or 0) if m_sw else 0.0,
        }
        special_scored.append(
            _attach_plan(
                conn,
                base,
                deploy=deploy,
                net_target=net_target,
                metrics_by_ticker=metrics_by_ticker,
            )
        )

    shortlist = build_shortlist_rows(
        special_scored,
        special_watch=special_watch,
        target_size=shortlist_size,
        force_special_watch=force_special_watch,
    )

    trade_shortlist = [r for r in shortlist if not r.get("regime_only")]
    forced = [r for r in trade_shortlist if r.get("forced_special_watch")]
    special_on_list = [r for r in trade_shortlist if r.get("special_watch")]

    handoff = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _utc_now(),
        "session_date_et": _today_et(),
        "universe_preset": universe_preset,
        "universe_size": stage0["universe_size"],
        "stage0": {
            "eligible_count": stage0["eligible_count"],
            "tradeable_eligible": stage0["tradeable_eligible"],
            "rejected_count": stage0["rejected_count"],
            "adv_min": stage0["adv_min"],
        },
        "research_count": len(research),
        "shadow_count": len(shadow),
        "plan_complete_count": plan_complete_count,
        "shortlist_size": len(trade_shortlist),
        "shortlist_target": shortlist_size,
        "special_watch_preset": special_watch_preset,
        "special_watch_count": len(special_watch),
        "special_watch_on_shortlist": len(special_on_list),
        "special_watch_included": all(
            t in {r["ticker"] for r in trade_shortlist}
            for t in special_watch
            if t not in REGIME_ONLY_TICKERS
        ),
        "forced_special_watch_count": len(forced),
        "ma_gate_note": (
            "Funnel never overrides the paper day gate "
            "(preserve ≥60 + SPY 20d > 0, produce ≥50, flip floor 45)."
        ),
        "shortlist": shortlist,
        "screener_mode": _screener_mode(),
        "research_top": [
            {
                "ticker": r["ticker"],
                "opportunity_score": r.get("opportunity_score"),
                "score": r.get("score"),
                "plan_complete": r.get("plan_complete"),
                "dollar_hit_rate_pct": r.get("dollar_hit_rate_pct"),
            }
            for r in research[:40]
        ],
    }

    if persist:
        save_overnight_handoff(conn, handoff, db_path=db_path)

    return handoff


def save_overnight_handoff(
    conn: sqlite3.Connection,
    handoff: dict,
    *,
    db_path: Path | None = None,
) -> Path:
    payload = json.dumps(handoff, indent=2)
    set_setting(conn, HANDOFF_SETTING_KEY, payload)
    path = handoff_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload + "\n", encoding="utf-8")
    return path


def load_overnight_handoff(
    conn: sqlite3.Connection | None = None,
    *,
    db_path: Path | None = None,
    max_age_hours: float = 36.0,
) -> dict | None:
    """Load latest handoff from app_settings or data/overnight_shortlist.json."""
    raw: str | None = None
    if conn is not None:
        raw = get_setting(conn, HANDOFF_SETTING_KEY, "")
        if not raw:
            raw = None
    if not raw:
        path = handoff_path(db_path)
        if path.is_file():
            raw = path.read_text(encoding="utf-8")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or "shortlist" not in data:
        return None
    generated = data.get("generated_at")
    if generated and max_age_hours is not None:
        try:
            ts = generated.replace("Z", "+00:00")
            dt = datetime.fromisoformat(ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_h = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() / 3600.0
            if age_h > max_age_hours:
                data = {**data, "stale": True, "age_hours": round(age_h, 1)}
            else:
                data = {**data, "stale": False, "age_hours": round(age_h, 1)}
        except ValueError:
            data = {**data, "stale": None}
    return data


def morning_assessment_tickers(
    conn: sqlite3.Connection,
    *,
    shortlist_size: int = DEFAULT_SHORTLIST_SIZE,
    special_watch_preset: str = SPECIAL_WATCH_PRESET,
    refresh_if_missing: bool = True,
) -> dict:
    """Morning pre-market working set: overnight shortlist ∪ Special Watch.

    Always includes Tony's Special Watch tickers for forced evaluate.
    """
    special = load_special_watch_tickers(conn, preset=special_watch_preset)
    handoff = load_overnight_handoff(conn)
    # A handoff older than 36h is stale=True and is rebuilt before morning prep
    # uses it. If the rebuild raises, the stale handoff is kept. stale is None
    # when the timestamp cannot be parsed; that is not a rebuild.
    if refresh_if_missing and (handoff is None or handoff.get("stale") is True):
        try:
            handoff = run_overnight_funnel(
                conn,
                shortlist_size=shortlist_size,
                special_watch_preset=special_watch_preset,
                force_special_watch=True,
                persist=True,
            )
        except Exception:
            logger.warning(
                "Overnight funnel rebuild failed; morning prep continues with the %s handoff",
                "missing" if handoff is None else "stale",
                exc_info=True,
            )
    shortlist_rows = list((handoff or {}).get("shortlist") or [])
    shortlist_rows = union_special_watch_into_shortlist(shortlist_rows, special)
    trade_tickers = [
        r["ticker"]
        for r in shortlist_rows
        if not r.get("regime_only") and r.get("ticker")
    ]
    # Dedupe preserve order
    seen: set[str] = set()
    ordered: list[str] = []
    for t in trade_tickers:
        if t not in seen:
            seen.add(t)
            ordered.append(t)
    # Guarantee every special-watch name even if union path was empty.
    for t in special:
        if t not in seen and t not in REGIME_ONLY_TICKERS:
            seen.add(t)
            ordered.append(t)
    # mtf_primary is an explicit cutover. The default mtf_shadow keeps this
    # legacy order so the live paper book is unchanged.
    if (handoff or {}).get("screener_mode") == "mtf_primary":
        deep = [
            str(ticker).upper()
            for ticker in (handoff or {}).get("deep_tier_top10") or []
            if ticker
        ]
        if deep:
            rest = [ticker for ticker in ordered if ticker not in set(deep)]
            ordered = [ticker for ticker in deep if ticker not in REGIME_ONLY_TICKERS] + rest
    return {
        "tickers": ordered,
        "special_watch_preset": special_watch_preset,
        "special_watch": special,
        "special_watch_included": all(
            t in seen for t in special if t not in REGIME_ONLY_TICKERS
        ),
        "shortlist_rows": shortlist_rows,
        "handoff": handoff,
        "from_overnight": handoff is not None and not handoff.get("stale"),
    }


def ensure_special_watch_for_morning(
    conn: sqlite3.Connection,
    *,
    shortlist_size: int = DEFAULT_SHORTLIST_SIZE,
    special_watch_preset: str = SPECIAL_WATCH_PRESET,
    refresh_if_missing: bool = True,
) -> dict:
    """Union Special Watch into morning assessment and keep those tickers active.

    Shared by Mac morning prep and ``POST /api/daily-rhythm/prepare-morning``.
    """
    assessment = morning_assessment_tickers(
        conn,
        shortlist_size=shortlist_size,
        special_watch_preset=special_watch_preset,
        refresh_if_missing=refresh_if_missing,
    )
    special = assessment.get("special_watch") or []
    if special:
        upsert_tickers(
            conn,
            special,
            source="special_watch",
            added_via="morning_prep_forced",
        )
    return assessment
