"""Capped multi-timeframe screener."""

from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import init_db
from investment_agent.mtf_screener import (
    SCREENER_MODE_SHADOW,
    composite_mtf_score,
    consistency_points,
    evaluate_ticker_mtf,
    resolve_screener_mode,
    score_mtf_candidates,
    split_top30,
    stage0_quality_score,
    swing_pct,
)
from investment_agent.overnight_funnel import SWING_PREFILTER_HIGH, morning_assessment_tickers, save_overnight_handoff


def _days(n: int, start: date | None = None) -> list[str]:
    origin = start or date(2026, 1, 5)
    return [(origin + timedelta(days=offset)).isoformat() for offset in range(n)]


def _daily(days: list[str], swing: float, *, low: float = 100.0) -> list[dict]:
    high = low * (1.0 + swing / 100.0)
    return [
        {
            "date": day,
            "open": low,
            "high": high,
            "low": low,
            "close": (high + low) / 2.0,
            "volume": 1_000_000,
        }
        for day in days
    ]


def _intraday(days: list[str], swing: float, *, prints: int = 3) -> list[dict]:
    bars = []
    low = 100.0
    high = low * (1.0 + swing / 100.0)
    for day in days:
        for print_index in range(prints):
            minute = 30 + print_index * 5
            hour = 10 + minute // 60
            minute = minute % 60
            bars.append(
                {
                    "ts": f"{day}T{hour:02d}:{minute:02d}:00-05:00",
                    "session_date": day,
                    "open": low + 0.2,
                    "high": high if print_index == prints - 1 else low + 0.4,
                    "low": low,
                    "close": low + 0.3,
                    "volume": 10_000,
                }
            )
    return bars


def _passing_bars(*, daily_swing: float = 3.0, intra_swing: float = 3.0) -> dict:
    days = _days(63)
    return {
        "5m": _intraday(days[-5:], intra_swing),
        "1h": _intraday(days[-10:], intra_swing, prints=2),
        "1d": _daily(days, daily_swing),
    }


def _candidate(ticker: str, *, avg: float = 4.0, adv: float = 20_000_000.0, price: float = 50.0, bars=None, edge=None) -> dict:
    row = {
        "ticker": ticker,
        "avg_range_pct": avg,
        "adv_dollar": adv,
        "last_close": price,
        "bars_by_tf": bars if bars is not None else _passing_bars(),
    }
    if edge is not None:
        row["counterfactual_expectancy"] = edge
    return row


def test_swing_formula_and_exact_boundary():
    assert swing_pct(103, 100) == 3.0
    assert abs(swing_pct(102.99, 100) - 2.99) < 1e-9
    passing = evaluate_ticker_mtf(
        _passing_bars(daily_swing=3.0, intra_swing=3.0),
        ticker="EXACT",
        avg_range_pct=4.0,
        adv_dollar=20_000_000,
        last_close=40,
    )
    assert passing.timeframes["1d"].passed
    assert passing.timeframes["5m"].passed
    tight = evaluate_ticker_mtf(
        _passing_bars(daily_swing=2.99, intra_swing=2.99),
        ticker="TIGHT",
        avg_range_pct=4.0,
        adv_dollar=20_000_000,
        last_close=40,
    )
    assert not tight.timeframes["1d"].passed
    assert not tight.timeframes["5m"].passed
    assert not tight.passed_all_timeframes


def test_earnings_spike_fails_consistency_while_legacy_average_passes():
    days = _days(63)
    daily = _daily(days[:-14], 3.0)
    quiet = _daily(days[-14:-1], 1.85)
    spike = _daily(days[-1:], 18.0)
    window = quiet + spike
    legacy = sum(swing_pct(bar["high"], bar["low"]) for bar in window) / len(window)
    assert legacy >= 3.0
    evaluation = evaluate_ticker_mtf(
        {"5m": _intraday(days[-5:], 3.0), "1h": _intraday(days[-10:], 3.0, prints=2), "1d": daily + window},
        ticker="SPIKE",
        avg_range_pct=3.2,
        adv_dollar=20_000_000,
        last_close=40,
    )
    assert not evaluation.timeframes["1d"].passed
    assert not evaluation.passes_capped


def test_interpolated_bars_are_ignored_and_one_print_cannot_pass():
    days = _days(63)
    five = _intraday(days[-5:], 1.0, prints=2)
    five.append(
        {
            "ts": f"{days[-1]}T10:20:00-05:00",
            "session_date": days[-1],
            "open": 100,
            "high": 130,
            "low": 100,
            "close": 120,
            "interpolated": True,
        }
    )
    evaluation = evaluate_ticker_mtf(
        {"5m": five, "1h": _intraday(days[-10:], 3.0, prints=2), "1d": _daily(days, 3.0)},
        ticker="INTERP",
        avg_range_pct=4.0,
        adv_dollar=20_000_000,
        last_close=40,
    )
    assert not evaluation.timeframes["5m"].passed
    one_print = evaluate_ticker_mtf(
        {
            "5m": _intraday(days[-5:], 10.0, prints=1),
            "1h": _intraday(days[-10:], 3.0, prints=2),
            "1d": _daily(days, 3.0),
        },
        ticker="THIN",
        avg_range_pct=4.0,
        adv_dollar=20_000_000,
        last_close=40,
    )
    assert not one_print.timeframes["5m"].passed


def test_every_timeframe_is_required():
    days = _days(63)
    bars = _passing_bars()
    bars["1h"] = []
    evaluation = evaluate_ticker_mtf(
        bars,
        ticker="NOHOUR",
        avg_range_pct=4.0,
        adv_dollar=20_000_000,
        last_close=40,
    )
    assert "1h" in evaluation.failed_timeframes
    assert not evaluation.passes_capped


def test_upper_cap_blocks_hyper_volatile_names():
    assert SWING_PREFILTER_HIGH == 5.0
    capped = score_mtf_candidates(
        [
            _candidate("BAND", avg=5.0),
            _candidate("WILD", avg=6.5),
            _candidate("EDGE", avg=5.01),
        ]
    )
    ranked = {row["ticker"] for row in capped["ranked"]}
    assert "BAND" in ranked
    assert "WILD" not in ranked
    assert "EDGE" not in ranked
    wild = next(row for row in capped["rejected"] if row["ticker"] == "WILD")
    assert wild["cap_pass"] is False


def test_composite_weights_and_neutral_prior():
    evaluation = evaluate_ticker_mtf(
        _passing_bars(),
        ticker="PERFECT",
        avg_range_pct=4.0,
        adv_dollar=500_000_000,
        last_close=50,
    )
    assert consistency_points(evaluation.timeframes) == 45.0
    quality = stage0_quality_score(500_000_000, 50)
    assert quality == 100.0
    score = composite_mtf_score(evaluation.timeframes, quality=quality, edge=50)
    assert score == 87.5
    ranked = score_mtf_candidates([_candidate("NEW", adv=500_000_000, price=50)])
    assert ranked["ranked"][0]["mtf_score"] == 87.5
    assert ranked["ranked"][0]["edge_score"] == 50.0


def test_top30_split_and_default_mode(monkeypatch):
    monkeypatch.delenv("SCREENER_MODE", raising=False)
    assert resolve_screener_mode() == SCREENER_MODE_SHADOW
    assert resolve_screener_mode("nope") == SCREENER_MODE_SHADOW
    rows = []
    for index in range(40):
        rows.append(
            {
                "ticker": f"T{index:02d}",
                "rank": index + 1,
                "mtf_score": 80 - index,
                "last_close": 50,
                "avg_range_pct": 4,
                "stage0_pass": True,
                "timeframes_failed": 0,
            }
        )
    plan = split_top30(rows, ["NVDA", "T00"])
    assert len(plan["deep_tier_top10"]) == 10
    assert len(plan["light_tier_20"]) == 20
    assert len(plan["near_miss"]) == 25
    assert plan["deep_tier_top10"][0]["bracket"] is not None
    assert plan["light_tier_20"][0]["bracket"] is None
    assert "NVDA" in plan["pinned_special_watch"]
    assert plan["e4_universe"] == [f"T{index:02d}" for index in range(5)]


def test_shadow_mode_does_not_replace_morning_order(tmp_path):
    conn = __import__("sqlite3").connect(init_db(tmp_path / "agent.db"))
    conn.row_factory = __import__("sqlite3").Row
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    base = {
        "schema_version": 1,
        "generated_at": now,
        "session_date_et": "2026-12-17",
        "shortlist": [{"ticker": "AAA"}, {"ticker": "BBB"}],
        "deep_tier_top10": ["ZZZ", "AAA"],
        "screener_mode": "mtf_shadow",
    }
    save_overnight_handoff(conn, base, db_path=tmp_path / "agent.db")
    shadow = morning_assessment_tickers(conn, refresh_if_missing=True)
    assert shadow["tickers"][0] == "AAA"
    assert shadow["tickers"][1] == "BBB"
    save_overnight_handoff(
        conn,
        {**base, "screener_mode": "mtf_primary"},
        db_path=tmp_path / "agent.db",
    )
    primary = morning_assessment_tickers(conn, refresh_if_missing=True)
    assert primary["tickers"][0] == "ZZZ"
    assert "AAA" in primary["tickers"]
    conn.close()
