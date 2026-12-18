"""Tests for Market Activity Engine (Phase 1B Inc 12)."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.account import (
    get_day_gate_mode,
    set_day_gate_mode,
)
from investment_agent.db import (
    _apply_migrations,
    init_db,
    insert_macro,
    insert_ohlcv_rows,
    insert_quote,
    insert_regime_snapshot,
)
from investment_agent.market_activity import (
    ABOVE_AVERAGE_MIN,
    BELOW_AVERAGE_MIN,
    EXCEPTIONAL_MIN,
    FLIP_EXIT_MIN,
    MARKET_ACTIVITY_WEIGHTS,
    PRODUCE_TRADE_MIN,
    TRADE_MIN,
    V0_ACTIVE_WEIGHTS,
    VWAP_HISTORY_NOTE,
    authorize_trade,
    band_for_score,
    breadth_reading,
    evaluate_market_activity,
    format_shadow_report,
    full_components_enabled,
    list_recent_evaluations,
    _resolve_index_quotes,
    market_reading_label,
    save_market_activity_evaluation,
    score_market_direction,
    score_market_volume,
    shadow_compare,
    spy_20d_return_pct,
    vwap_reading,
)
from investment_agent.opportunity_score import composite_opportunity_score
from investment_agent.watchlist import load_preset_tickers
from investment_agent.quote_snapshots import upsert_quote_snapshot
from investment_agent.trading_day import build_trading_day_status

ET = ZoneInfo("America/New_York")


def _conn() -> sqlite3.Connection:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    path = Path(tmp.name)
    tmp.close()
    init_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _seed_spy_bars(conn: sqlite3.Connection, *, uptrend: bool = True):
    closes = [100 + i * (0.5 if uptrend else -0.2) for i in range(25)]
    rows = []
    end = datetime.now(timezone.utc)
    for i, close in enumerate(closes):
        day = (end - timedelta(days=len(closes) - i)).strftime("%Y-%m-%d")
        rows.append(
            {
                "ticker": "SPY",
                "date": day,
                "open": close * 0.99,
                "high": close * 1.01,
                "low": close * 0.98,
                "close": close,
                "volume": 80_000_000 if i < len(closes) - 1 else 95_000_000,
                "source": "test",
            }
        )
    insert_ohlcv_rows(conn, rows)


def _seed_index_snapshots(conn: sqlite3.Connection, *, spy_change: float = 0.4):
    for sym, ch in [("SPY", spy_change), ("DIA", 0.2), ("QQQ", 0.3)]:
        base = 100.0
        open_px = base
        price = base * (1 + ch / 100)
        upsert_quote_snapshot(
            conn,
            session_date_et="2026-08-03",
            slot="plus_15m",
            ticker=sym,
            captured_at="2026-08-03T13:50:00+00:00",
            price=price,
            open_px=open_px,
            prev_close=base * 0.99,
        )
    conn.commit()


def test_band_for_score_thresholds():
    assert band_for_score(95).key == "exceptional"
    assert band_for_score(85).key == "exceptional"
    assert band_for_score(80).key == "exceptional"
    assert band_for_score(75).key == "above_average"
    assert band_for_score(70).key == "above_average"
    assert band_for_score(65).key == "average"
    assert band_for_score(45).key == "below_average"
    assert band_for_score(30).key == "negative"


def test_average_band_allows_trade():
    conn = _conn()
    try:
        _seed_spy_bars(conn, uptrend=True)
        _seed_index_snapshots(conn, spy_change=0.3)
        insert_macro(conn, "VIXCLS", "2026-08-03", 16.0, "2026-08-03T12:00:00+00:00")
        when = datetime(2026, 8, 3, 10, 0, tzinfo=ET)
        with patch(
            "investment_agent.market_activity.score_sector_participation",
            return_value=55.0,
        ), patch(
            "investment_agent.market_activity.score_market_volume",
            return_value=52.0,
        ):
            result = evaluate_market_activity(conn, when=when, persist=False)
        assert result["band"] == "average"
        assert result["score"] >= 60
        assert result["score"] < ABOVE_AVERAGE_MIN
        assert result["allow_trade"] is True
        assert result["bull_gate_ok"] is True
    finally:
        conn.close()

def test_authorize_trade_preserve_vs_produce():
    band_below = band_for_score(55)
    assert band_below.key == "below_average"
    assert band_below.allow_trade is False
    # Preserve: blocked even with bull gate
    assert (
        authorize_trade(
            score=55, band=band_below, bull_gate_ok=True, day_gate_mode="preserve"
        )
        is False
    )
    # Produce (v1): unlocked at ≥50 without bull gate
    assert (
        authorize_trade(
            score=50, band=band_for_score(50), bull_gate_ok=False, day_gate_mode="produce"
        )
        is True
    )
    assert (
        authorize_trade(
            score=55, band=band_below, bull_gate_ok=False, day_gate_mode="produce"
        )
        is True
    )
    assert (
        authorize_trade(
            score=49, band=band_for_score(49), bull_gate_ok=True, day_gate_mode="produce"
        )
        is False
    )
    assert PRODUCE_TRADE_MIN == 50
    assert FLIP_EXIT_MIN == 45
    assert FLIP_EXIT_MIN < PRODUCE_TRADE_MIN


def test_produce_mode_allows_score_50_without_bull_gate():
    conn = _conn()
    try:
        _seed_spy_bars(conn, uptrend=False)  # bull gate off
        _seed_index_snapshots(conn, spy_change=0.2)
        insert_macro(conn, "VIXCLS", "2026-08-03", 18.0, "2026-08-03T12:00:00+00:00")
        set_day_gate_mode(conn, "produce")
        when = datetime(2026, 8, 3, 10, 0, tzinfo=ET)
        with patch(
            "investment_agent.market_activity.composite_opportunity_score",
            return_value=(50, {"market_direction": 20.0}),
        ):
            result = evaluate_market_activity(conn, when=when, persist=False)
        assert result["day_gate_mode"] == "produce"
        assert result["score"] == 50
        assert result["bull_gate_ok"] is False
        assert result["preserve_allow_trade"] is False
        assert result["allow_trade"] is True
        assert "PRODUCE" in (result["summary"] or "")
    finally:
        conn.close()


def test_preserve_mode_still_blocks_score_55():
    conn = _conn()
    try:
        _seed_spy_bars(conn, uptrend=True)
        _seed_index_snapshots(conn, spy_change=0.2)
        insert_macro(conn, "VIXCLS", "2026-08-03", 18.0, "2026-08-03T12:00:00+00:00")
        set_day_gate_mode(conn, "preserve")
        assert get_day_gate_mode(conn) == "preserve"
        when = datetime(2026, 8, 3, 10, 0, tzinfo=ET)
        with patch(
            "investment_agent.market_activity.composite_opportunity_score",
            return_value=(55, {"market_direction": 20.0}),
        ):
            result = evaluate_market_activity(conn, when=when, persist=False)
        assert result["score"] == 55
        assert result["allow_trade"] is False
        assert result["day_gate_mode"] == "preserve"
    finally:
        conn.close()


def test_score_market_direction_positive():
    score = score_market_direction({"SPY": 0.5, "DIA": 0.3, "QQQ": 0.4})
    assert score is not None
    assert score > 50


def test_evaluate_blocks_when_bull_gate_off():
    conn = _conn()
    try:
        _seed_spy_bars(conn, uptrend=False)
        _seed_index_snapshots(conn, spy_change=0.5)
        insert_macro(conn, "VIXCLS", "2026-08-03", 16.0, "2026-08-03T12:00:00+00:00")
        set_day_gate_mode(conn, "preserve")  # bull gate only binds in preserve
        when = datetime(2026, 8, 3, 10, 0, tzinfo=ET)
        result = evaluate_market_activity(conn, when=when, persist=False)
        assert result["allow_trade"] is False
        assert result["bull_gate_ok"] is False
        assert spy_20d_return_pct(conn) is not None
        assert spy_20d_return_pct(conn) < 0
    finally:
        conn.close()


def test_evaluate_allows_strong_day():
    conn = _conn()
    try:
        _seed_spy_bars(conn, uptrend=True)
        _seed_index_snapshots(conn, spy_change=1.2)
        insert_macro(conn, "VIXCLS", "2026-08-03", 14.0, "2026-08-03T12:00:00+00:00")
        when = datetime(2026, 8, 3, 10, 0, tzinfo=ET)
        with patch(
            "investment_agent.market_activity.score_sector_participation",
            return_value=85.0,
        ):
            result = evaluate_market_activity(conn, when=when, persist=False)
        assert result["score"] >= ABOVE_AVERAGE_MIN
        assert result["allow_trade"] is True
        assert result["bull_gate_ok"] is True
    finally:
        conn.close()


def test_flip_detection_two_consecutive_low_scores():
    conn = _conn()
    try:
        _seed_spy_bars(conn, uptrend=True)
        when = datetime(2026, 8, 3, 11, 0, tzinfo=ET)
        save_market_activity_evaluation(
            conn,
            session_date_et="2026-08-03",
            captured_at="2026-08-03T15:00:00+00:00",
            slot="plus_15m",
            score=44,
            band="below_average",
            allow_trade=False,
            bull_gate_ok=True,
            exit_alert=False,
            components={},
            summary="first low read",
        )
        conn.commit()
        with patch(
            "investment_agent.market_activity.composite_opportunity_score",
            return_value=(44, {"market_direction": 20.0}),
        ):
            result = evaluate_market_activity(conn, when=when, persist=False)
        assert result["score"] < FLIP_EXIT_MIN
        assert result["exit_alert"] is True
    finally:
        conn.close()


def test_persist_evaluation():
    conn = _conn()
    try:
        _seed_spy_bars(conn, uptrend=True)
        _seed_index_snapshots(conn)
        insert_macro(conn, "VIXCLS", "2026-08-03", 16.0, "2026-08-03T12:00:00+00:00")
        when = datetime(2026, 8, 3, 10, 0, tzinfo=ET)
        evaluate_market_activity(conn, when=when, persist=True)
        conn.commit()
        recent = list_recent_evaluations(conn, "2026-08-03", limit=1)
        assert len(recent) == 1
        assert recent[0]["score"] >= 0
    finally:
        conn.close()


def test_build_trading_day_status_includes_market_activity():
    conn = _conn()
    try:
        _seed_spy_bars(conn, uptrend=True)
        _seed_index_snapshots(conn)
        insert_macro(conn, "VIXCLS", "2026-08-03", 16.0, "2026-08-03T12:00:00+00:00")
        insert_regime_snapshot(
            conn,
            {
                "captured_at": "2026-08-03T14:00:00+00:00",
                "spy_change_pct": 0.4,
                "dia_change_pct": 0.2,
                "qqq_change_pct": 0.3,
                "all_indices_down": 0,
                "block_new_longs": 0,
                "summary": "Regime OK",
            },
        )
        conn.commit()
        with patch("investment_agent.trading_day.now_et", return_value=datetime(2026, 8, 3, 11, 0, tzinfo=ET)):
            status = build_trading_day_status(conn)
        assert "market_activity" in status
        assert "score" in status["market_activity"]
        assert "band" in status["market_activity"]
    finally:
        conn.close()


SESSION = "2026-08-03"
WHEN_OPEN = datetime(2026, 8, 3, 10, 0, tzinfo=ET)
_SIX = (
    "score_market_direction",
    "score_market_volume",
    "score_volatility_component",
    "score_index_momentum",
    "score_sector_participation",
    "score_news_catalysts",
)


def _names(count: int) -> list[str]:
    return [f"N{i:02d}" for i in range(count)]


def _seed_history(conn: sqlite3.Connection, tickers: list[str], *, close: float = 100.0) -> None:
    rows = []
    start = datetime(2026, 8, 3, tzinfo=timezone.utc)
    for ticker in tickers:
        for age in range(60, 0, -1):
            day = (start - timedelta(days=age)).strftime("%Y-%m-%d")
            rows.append(
                {
                    "ticker": ticker,
                    "date": day,
                    "open": close,
                    "high": close,
                    "low": close,
                    "close": close,
                    "volume": 1_000_000,
                    "source": "test",
                }
            )
    insert_ohlcv_rows(conn, rows)


def _snapshot(
    conn: sqlite3.Connection,
    ticker: str,
    *,
    slot: str,
    price: float,
    prev: float = 100.0,
    captured_at: str = "2026-08-03T14:00:00+00:00",
) -> None:
    upsert_quote_snapshot(
        conn,
        session_date_et=SESSION,
        slot=slot,
        ticker=ticker,
        captured_at=captured_at,
        price=price,
        prev_close=prev,
    )


def _vwap_bars(prices: list[float], session: str = SESSION) -> list[dict]:
    rows = []
    for i, price in enumerate(prices):
        minute = 30 + i * 5
        hour = 9 + minute // 60
        minute = minute % 60
        rows.append(
            {
                "ts": f"{session}T{hour:02d}:{minute:02d}:00-04:00",
                "date": session,
                "open": price,
                "high": price,
                "low": price,
                "close": price,
                "volume": 1000,
            }
        )
    return rows


def _patch_factors(direction: float, breadth: float | None, vwap: float | None) -> ExitStack:
    stack = ExitStack()
    for name in _SIX:
        stack.enter_context(
            patch(f"investment_agent.market_activity.{name}", return_value=direction)
        )
    breadth_value = None if breadth is None else {"score": breadth, "summary": "breadth"}
    vwap_value = None if vwap is None else {"score": vwap, "summary": "vwap"}
    stack.enter_context(
        patch("investment_agent.market_activity.breadth_reading", return_value=breadth_value)
    )
    stack.enter_context(
        patch("investment_agent.market_activity.vwap_reading", return_value=vwap_value)
    )
    return stack


def test_thresholds_and_six_weights_are_unchanged():
    assert TRADE_MIN == 60
    assert PRODUCE_TRADE_MIN == 50
    assert FLIP_EXIT_MIN == 45
    assert BELOW_AVERAGE_MIN == 40
    assert ABOVE_AVERAGE_MIN == 70
    assert EXCEPTIONAL_MIN == 80
    assert MARKET_ACTIVITY_WEIGHTS == {
        "market_direction": 20.0,
        "market_volume": 15.0,
        "market_breadth": 15.0,
        "volatility": 10.0,
        "momentum": 15.0,
        "sector_participation": 10.0,
        "vwap_trend": 10.0,
        "news_catalysts": 5.0,
    }
    assert set(V0_ACTIVE_WEIGHTS) == {
        "market_direction",
        "market_volume",
        "volatility",
        "momentum",
        "sector_participation",
        "news_catalysts",
    }
    for key, weight in V0_ACTIVE_WEIGHTS.items():
        assert weight == MARKET_ACTIVITY_WEIGHTS[key]
    env = {k: v for k, v in os.environ.items() if k != "MARKET_ACTIVITY_FULL_COMPONENTS"}
    with patch.dict(os.environ, env, clear=True):
        assert full_components_enabled() is False
    with patch.dict(os.environ, {"MARKET_ACTIVITY_FULL_COMPONENTS": "1"}):
        assert full_components_enabled() is True
    with patch.dict(os.environ, {"MARKET_ACTIVITY_FULL_COMPONENTS": "off"}):
        assert full_components_enabled() is False


def test_breadth_universe_is_the_r1000_file():
    names = load_preset_tickers("r1000")
    assert 900 <= len(names) <= 1200


def test_breadth_neutral_strong_weak_and_coverage():
    conn = _conn()
    try:
        names = _names(10)
        _seed_history(conn, names)
        for i, ticker in enumerate(names):
            _snapshot(conn, ticker, slot="plus_15m", price=101.0 if i < 5 else 99.0)
        conn.commit()
        neutral = breadth_reading(conn, when=WHEN_OPEN, universe=names)
        assert neutral is not None
        assert neutral["score"] == 50
        assert neutral["slot"] == "plus_15m"
        assert "5 up, 5 down" in neutral["summary"]

        for ticker in names:
            _snapshot(conn, ticker, slot="plus_15m", price=110.0)
        conn.commit()
        strong = breadth_reading(conn, when=WHEN_OPEN, universe=names)
        assert strong is not None
        assert strong["score"] == 100

        for ticker in names:
            _snapshot(conn, ticker, slot="plus_15m", price=90.0)
        conn.commit()
        weak = breadth_reading(conn, when=WHEN_OPEN, universe=names)
        assert weak is not None
        assert weak["score"] == 0

        conn.execute("DELETE FROM quote_snapshots")
        for ticker in names[:5]:
            _snapshot(conn, ticker, slot="plus_15m", price=110.0)
        conn.commit()
        assert breadth_reading(conn, when=WHEN_OPEN, universe=names) is None

        conn.execute("DELETE FROM quote_snapshots")
        for ticker in names[:6]:
            _snapshot(conn, ticker, slot="plus_15m", price=110.0)
        conn.commit()
        covered = breadth_reading(conn, when=WHEN_OPEN, universe=names)
        assert covered is not None
        assert covered["covered"] / covered["universe"] >= 0.60
    finally:
        conn.close()


def test_breadth_non_trading_day_is_none():
    conn = _conn()
    try:
        names = _names(10)
        for ticker in names:
            _snapshot(conn, ticker, slot="plus_15m", price=110.0)
        conn.commit()
        weekend = datetime(2026, 8, 1, 10, 0, tzinfo=ET)
        assert breadth_reading(conn, when=weekend, universe=names) is None
        holiday = datetime(2026, 12, 25, 10, 0, tzinfo=ET)
        for ticker in names:
            upsert_quote_snapshot(
                conn,
                session_date_et="2026-12-25",
                slot="plus_15m",
                ticker=ticker,
                captured_at="2026-12-25T15:00:00+00:00",
                price=110.0,
                prev_close=100.0,
            )
        conn.commit()
        assert breadth_reading(conn, when=holiday, universe=names) is None
    finally:
        conn.close()


def test_breadth_945_read_uses_plus_15m_not_the_open():
    conn = _conn()
    try:
        names = _names(10)
        for ticker in names:
            _snapshot(
                conn,
                ticker,
                slot="at_open",
                price=90.0,
                captured_at="2026-08-03T13:32:00+00:00",
            )
            _snapshot(
                conn,
                ticker,
                slot="plus_15m",
                price=110.0,
                captured_at="2026-08-03T13:46:00+00:00",
            )
        conn.commit()
        at_945 = breadth_reading(
            conn, when=datetime(2026, 8, 3, 9, 50, tzinfo=ET), universe=names
        )
        at_open = breadth_reading(
            conn, when=datetime(2026, 8, 3, 9, 35, tzinfo=ET), universe=names
        )
        assert at_945 is not None and at_945["slot"] == "plus_15m"
        assert at_945["score"] == 100
        assert at_open is not None and at_open["slot"] == "at_open"
        assert at_open["score"] == 0
    finally:
        conn.close()


def test_breadth_empty_r1000_book_is_none():
    conn = _conn()
    try:
        assert breadth_reading(conn, when=WHEN_OPEN) is None
    finally:
        conn.close()


def test_vwap_neutral_strong_weak_missing_and_closed():
    flat = _vwap_bars([100.0] * 6)
    rising = _vwap_bars([100.0, 100.0, 100.0, 102.0, 102.0, 102.0])
    falling = _vwap_bars([100.0, 100.0, 100.0, 98.0, 98.0, 98.0])
    neutral = vwap_reading(when=WHEN_OPEN, bars_by_symbol={"SPY": flat, "QQQ": flat})
    strong = vwap_reading(when=WHEN_OPEN, bars_by_symbol={"SPY": rising, "QQQ": rising})
    weak = vwap_reading(when=WHEN_OPEN, bars_by_symbol={"SPY": falling, "QQQ": falling})
    assert neutral is not None and neutral["score"] == 50
    assert strong is not None and strong["score"] >= 80
    assert weak is not None and weak["score"] <= 20
    assert "SPY" in neutral["summary"] and "QQQ" in neutral["summary"]
    assert vwap_reading(when=WHEN_OPEN, bars_by_symbol={"SPY": flat, "QQQ": []}) is None
    assert vwap_reading(when=datetime(2026, 8, 3, 8, 0, tzinfo=ET), bars_by_symbol={"SPY": flat, "QQQ": flat}) is None
    assert vwap_reading(when=datetime(2026, 8, 1, 10, 0, tzinfo=ET), bars_by_symbol={"SPY": flat, "QQQ": flat}) is None
    assert vwap_reading(when=datetime(2026, 12, 25, 11, 0, tzinfo=ET), bars_by_symbol={"SPY": flat, "QQQ": flat}) is None


def test_flag_off_keeps_the_six_part_gate_and_flag_on_uses_the_full_score():
    conn = _conn()
    try:
        set_day_gate_mode(conn, "produce")
        six = {name: 62.0 for name in V0_ACTIVE_WEIGHTS}
        expected_v0, v0_weights = composite_opportunity_score(six, weights=V0_ACTIVE_WEIGHTS)
        full_factors = dict(six)
        full_factors["market_breadth"] = 0.0
        full_factors["vwap_trend"] = 0.0
        expected_full, full_weights = composite_opportunity_score(
            full_factors, weights=MARKET_ACTIVITY_WEIGHTS
        )
        assert expected_v0 == 62
        assert expected_full == 46
        assert expected_v0 >= PRODUCE_TRADE_MIN
        assert expected_full < PRODUCE_TRADE_MIN
        with _patch_factors(62.0, 0.0, 0.0):
            with patch.dict(os.environ, {"MARKET_ACTIVITY_FULL_COMPONENTS": "0"}):
                off = evaluate_market_activity(conn, when=WHEN_OPEN, persist=True)
            with patch.dict(os.environ, {"MARKET_ACTIVITY_FULL_COMPONENTS": "1"}):
                on = evaluate_market_activity(conn, when=WHEN_OPEN, persist=True)
        conn.commit()
        assert off["score"] == expected_v0
        assert off["v0_score"] == expected_v0
        assert off["full_score"] == expected_full
        assert off["gate_source"] == "v0"
        assert off["full_components_enabled"] is False
        assert off["allow_trade"] is True
        assert set(off["weights_used"]) == set(v0_weights)
        assert "market_breadth" not in off["weights_used"]
        assert on["score"] == expected_full
        assert on["v0_score"] == expected_v0
        assert on["full_score"] == expected_full
        assert on["gate_source"] == "full"
        assert on["allow_trade"] is False
        assert "market_breadth" in on["weights_used"]
        assert "vwap_trend" in on["weights_used"]
        assert set(full_weights) == set(on["weights_used"])
        stored = conn.execute(
            """
            SELECT score, v0_score, full_score, gate_source
            FROM market_activity_evaluations
            ORDER BY id
            """
        ).fetchall()
        assert stored[0]["score"] == expected_v0
        assert stored[0]["v0_score"] == expected_v0
        assert stored[0]["full_score"] == expected_full
        assert stored[0]["gate_source"] == "v0"
        assert stored[1]["score"] == expected_full
        assert stored[1]["gate_source"] == "full"
    finally:
        conn.close()


def test_reading_label_on_a_closed_day():
    assert market_reading_label(datetime(2026, 12, 11, 10, 30, tzinfo=ET)) is None
    assert market_reading_label(datetime(2026, 12, 12, 11, 0, tzinfo=ET)) == "Last close read (2026-12-11)"
    assert market_reading_label(datetime(2026, 12, 13, 11, 0, tzinfo=ET)) == "Last close read (2026-12-11)"
    assert market_reading_label(datetime(2026, 12, 25, 11, 0, tzinfo=ET)) == "Last close read (2026-12-24)"
    assert market_reading_label(datetime(2026, 12, 11, 16, 5, tzinfo=ET)) == "Last close read (2026-12-11)"
    assert market_reading_label(WHEN_OPEN) is None


def test_migration_is_additive_and_idempotent():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    path = Path(tmp.name)
    tmp.close()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE market_activity_evaluations (
          id INTEGER PRIMARY KEY,
          session_date_et TEXT NOT NULL,
          captured_at TEXT NOT NULL,
          slot TEXT,
          score INTEGER NOT NULL,
          band TEXT NOT NULL,
          allow_trade INTEGER NOT NULL DEFAULT 0,
          bull_gate_ok INTEGER NOT NULL DEFAULT 0,
          exit_alert INTEGER NOT NULL DEFAULT 0,
          components_json TEXT,
          summary TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO market_activity_evaluations
          (session_date_et, captured_at, slot, score, band, allow_trade,
           bull_gate_ok, exit_alert, components_json, summary)
        VALUES ('2026-08-03', '2026-08-03T14:00:00+00:00', 'plus_15m', 61,
                'average', 1, 1, 0, '{}', 'kept')
        """
    )
    conn.commit()
    _apply_migrations(conn)
    _apply_migrations(conn)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(market_activity_evaluations)")}
    for name in ("v0_score", "full_score", "full_band", "gate_source", "component_detail_json"):
        assert name in cols
    kept = conn.execute(
        "SELECT score, summary, v0_score, full_score FROM market_activity_evaluations"
    ).fetchone()
    assert kept["score"] == 61
    assert kept["summary"] == "kept"
    assert kept["v0_score"] is None
    assert kept["full_score"] is None
    conn.close()

    fresh = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    fresh_path = Path(fresh.name)
    fresh.close()
    init_db(fresh_path)
    again = sqlite3.connect(fresh_path)
    again.execute(
        """
        INSERT INTO market_activity_evaluations
          (session_date_et, captured_at, score, band, allow_trade, summary)
        VALUES ('2026-08-04', '2026-08-04T14:00:00+00:00', 58, 'below_average', 0, 'fresh')
        """
    )
    again.commit()
    again.close()
    init_db(fresh_path)
    check = sqlite3.connect(fresh_path)
    check.row_factory = sqlite3.Row
    row = check.execute(
        "SELECT score, summary, full_score FROM market_activity_evaluations"
    ).fetchone()
    assert row["score"] == 58
    assert row["summary"] == "fresh"
    assert row["full_score"] is None
    check.close()


def test_shadow_compare_reports_a_verdict_change_and_missing_history():
    conn = _conn()
    try:
        conn.execute(
            """
            INSERT INTO market_activity_evaluations
              (session_date_et, captured_at, slot, score, band, allow_trade,
               bull_gate_ok, exit_alert, components_json, summary,
               v0_score, full_score, gate_source)
            VALUES
              ('2026-08-03', '2026-08-03T14:00:00+00:00', 'plus_15m', 62, 'average',
               1, 1, 0, '{}', 'a', 62, 46, 'v0'),
              ('2026-08-04', '2026-08-04T14:00:00+00:00', 'plus_15m', 70, 'above_average',
               1, 1, 0, '{}', 'b', 70, 72, 'v0'),
              ('2026-08-05', '2026-08-05T14:00:00+00:00', 'plus_15m', 55, 'below_average',
               1, 1, 0, '{}', 'c', NULL, NULL, NULL)
            """
        )
        conn.commit()
        report = shadow_compare(conn, day_gate_mode="produce")
        text = format_shadow_report(report)
        assert report["verdicts_that_differ"] == 1
        assert "60 days" in VWAP_HISTORY_NOTE
        assert "60 days" in text
        assert "2026-08-03" in text and "yes" in text
        assert "2026-08-04" in text
        by_day = {row["session_date_et"]: row for row in report["sessions"]}
        assert by_day["2026-08-03"]["gate_score"] == 62
        assert by_day["2026-08-03"]["full_score"] == 46
        assert by_day["2026-08-03"]["verdict_differs"] is True
        assert by_day["2026-08-04"]["verdict_differs"] is False
        assert by_day["2026-08-05"]["full_score"] is None
        assert by_day["2026-08-05"]["verdict_differs"] is None
    finally:
        conn.close()

    missing = Path(tempfile.mkdtemp()) / "missing.db"
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "market_activity_shadow_compare.py"),
            "--db",
            str(missing),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "not on disk" in proc.stdout
    assert "60 days" in proc.stdout
    assert not missing.exists()


# 2026-12-17 is a Thursday. Morning ingest has already written a partial SPY
# bar by 10:06 ET; that volume is not refreshed until after the close.
_VOLUME_TODAY = date(2026, 12, 17)
_VOLUME_PRIOR = date(2026, 12, 16)
_VOLUME_FULL = 80_000_000
_VOLUME_PARTIAL = 4_000_000  # 5% of a full session
_VOLUME_HEAVY = 120_000_000
_VOLUME_INTRADAY = datetime(2026, 12, 17, 10, 6, tzinfo=ET)
_VOLUME_PREOPEN = datetime(2026, 12, 17, 8, 0, tzinfo=ET)
_VOLUME_CLOSE = datetime(2026, 12, 17, 16, 0, tzinfo=ET)
_VOLUME_AFTER = datetime(2026, 12, 17, 16, 30, tzinfo=ET)
_VOLUME_PRIOR_MORNING = datetime(2026, 12, 16, 10, 6, tzinfo=ET)


def _volume_ratio_score(latest: int, average: int) -> float:
    return max(0.0, min(100.0, 50.0 + (latest / average - 1.0) * 35.0))


def _seed_spy_volume(conn: sqlite3.Connection, volumes_by_date: dict[str, int]) -> None:
    rows = []
    for day, volume in sorted(volumes_by_date.items()):
        rows.append(
            {
                "ticker": "SPY",
                "date": day,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": volume,
                "source": "test",
            }
        )
    insert_ohlcv_rows(conn, rows)


def _completed_volume_days(end: date, count: int, volume: int) -> dict[str, int]:
    return {
        (end - timedelta(days=count - 1 - i)).isoformat(): volume for i in range(count)
    }


def _patch_volume_clock(when: datetime):
    """Hold the other gate inputs still so only SPY volume can move the score."""
    stack = ExitStack()
    stack.enter_context(
        patch("investment_agent.market_activity.now_et", return_value=when)
    )
    stack.enter_context(
        patch.dict(os.environ, {"MARKET_ACTIVITY_FULL_COMPONENTS": "0"})
    )
    for name in (
        "score_market_direction",
        "score_volatility_component",
        "score_index_momentum",
        "score_sector_participation",
        "score_news_catalysts",
    ):
        stack.enter_context(
            patch(f"investment_agent.market_activity.{name}", return_value=50.0)
        )
    return stack


def test_intraday_partial_spy_volume_uses_last_completed_day():
    """A 10:06 ET partial bar at 5% of average must not score ~16.6."""
    partial_score = _volume_ratio_score(_VOLUME_PARTIAL, _VOLUME_FULL)
    assert partial_score < 20.0
    assert abs(partial_score - 16.6) < 1.0

    completed = _completed_volume_days(_VOLUME_PRIOR, 21, _VOLUME_FULL)
    with_today = dict(completed)
    with_today[_VOLUME_TODAY.isoformat()] = _VOLUME_PARTIAL

    conn_partial = _conn()
    conn_missing = _conn()
    try:
        _seed_spy_volume(conn_partial, with_today)
        _seed_spy_volume(conn_missing, completed)
        with _patch_volume_clock(_VOLUME_INTRADAY):
            direct = score_market_volume(
                conn_partial,
                when=_VOLUME_INTRADAY,
                session_date_et=_VOLUME_TODAY.isoformat(),
            )
            missing = score_market_volume(
                conn_missing,
                when=_VOLUME_INTRADAY,
                session_date_et=_VOLUME_TODAY.isoformat(),
            )
            preopen = score_market_volume(
                conn_partial,
                when=_VOLUME_PREOPEN,
                session_date_et=_VOLUME_TODAY.isoformat(),
            )
            evaluated = evaluate_market_activity(
                conn_partial, when=_VOLUME_INTRADAY, persist=False
            )
            evaluated_missing = evaluate_market_activity(
                conn_missing, when=_VOLUME_INTRADAY, persist=False
            )
        assert direct == 50.0
        assert missing == 50.0
        assert preopen == 50.0
        assert direct != partial_score
        assert evaluated["components"]["market_volume"] == 50.0
        assert evaluated_missing["components"]["market_volume"] == 50.0
        assert evaluated["score"] == evaluated_missing["score"] == 50
        assert evaluated["score"] > partial_score
    finally:
        conn_partial.close()
        conn_missing.close()


def test_after_close_spy_volume_uses_todays_completed_bar():
    volumes = _completed_volume_days(_VOLUME_PRIOR, 21, _VOLUME_FULL)
    volumes[_VOLUME_TODAY.isoformat()] = _VOLUME_HEAVY
    expected = _volume_ratio_score(_VOLUME_HEAVY, _VOLUME_FULL)
    assert expected == 67.5

    conn = _conn()
    try:
        _seed_spy_volume(conn, volumes)
        for when in (_VOLUME_CLOSE, _VOLUME_AFTER):
            with _patch_volume_clock(when):
                direct = score_market_volume(
                    conn, when=when, session_date_et=_VOLUME_TODAY.isoformat()
                )
                evaluated = evaluate_market_activity(conn, when=when, persist=False)
            assert direct == expected
            assert evaluated["components"]["market_volume"] == expected
            assert evaluated["score"] == 54
    finally:
        conn.close()


def test_prior_day_spy_volume_uses_that_completed_bar():
    volumes = _completed_volume_days(_VOLUME_PRIOR, 21, _VOLUME_FULL)
    volumes[_VOLUME_PRIOR.isoformat()] = _VOLUME_HEAVY
    volumes[_VOLUME_TODAY.isoformat()] = _VOLUME_PARTIAL
    expected = _volume_ratio_score(_VOLUME_HEAVY, _VOLUME_FULL)
    assert expected == 67.5

    conn = _conn()
    try:
        _seed_spy_volume(conn, volumes)
        # Wall clock is the next morning, while a partial bar for today exists.
        # The replay is 10:06 ET on the prior session and must keep that bar.
        with _patch_volume_clock(_VOLUME_INTRADAY):
            direct = score_market_volume(
                conn,
                when=_VOLUME_PRIOR_MORNING,
                session_date_et=_VOLUME_PRIOR.isoformat(),
            )
            evaluated = evaluate_market_activity(
                conn, when=_VOLUME_PRIOR_MORNING, persist=False
            )
        assert direct == expected
        assert evaluated["session_date_et"] == _VOLUME_PRIOR.isoformat()
        assert evaluated["components"]["market_volume"] == expected
        assert evaluated["score"] == 54
    finally:
        conn.close()


# 2026-12-17 14:27 ET is the live session that stayed pinned to the 09:46 snapshot.
_LIVE_TODAY = datetime(2026, 12, 17, 14, 27, tzinfo=ET)
_LIVE_SESSION = "2026-12-17"
_REPLAY_SESSION = "2026-08-03"
_REPLAY_WHEN = datetime(2026, 8, 3, 14, 27, tzinfo=ET)


def _index_price(change_pct: float, open_px: float = 100.0) -> float:
    return open_px * (1.0 + change_pct / 100.0)


def _seed_index_slot(
    conn: sqlite3.Connection,
    *,
    session: str,
    slot: str,
    prices: dict[str, float],
    captured_at: str,
    open_px: float = 100.0,
) -> None:
    for sym, price in prices.items():
        upsert_quote_snapshot(
            conn,
            session_date_et=session,
            slot=slot,
            ticker=sym,
            captured_at=captured_at,
            price=price,
            open_px=open_px,
            prev_close=open_px,
        )


def _seed_index_quote(
    conn: sqlite3.Connection,
    ticker: str,
    *,
    price: float,
    captured_at: str,
    open_px: float = 100.0,
) -> None:
    insert_quote(
        conn,
        {
            "ticker": ticker,
            "captured_at": captured_at,
            "price": price,
            "open": open_px,
            "high": price,
            "low": price,
            "prev_close": open_px,
            "source": "test",
        },
    )


def _seed_regime_quotes(
    conn: sqlite3.Connection,
    prices: dict[str, float],
    captured_at: str | dict[str, str],
    *,
    open_px: float = 100.0,
) -> None:
    for sym, price in prices.items():
        stamp = captured_at[sym] if isinstance(captured_at, dict) else captured_at
        _seed_index_quote(
            conn, sym, price=price, captured_at=stamp, open_px=open_px
        )


def test_live_session_fresher_quotes_override_plus_15m():
    """After 09:45, a newer same-day quotes row replaces the frozen snapshot."""
    conn = _conn()
    try:
        frozen = {
            "SPY": _index_price(0.765),
            "DIA": _index_price(0.427),
            "QQQ": _index_price(1.019),
        }
        live_px = {
            "SPY": _index_price(1.5),
            "DIA": _index_price(0.9),
            "QQQ": _index_price(1.8),
        }
        _seed_index_slot(
            conn,
            session=_LIVE_SESSION,
            slot="plus_15m",
            prices=frozen,
            captured_at="2026-12-17T14:46:00+00:00",
        )
        _seed_regime_quotes(conn, live_px, "2026-12-17T19:00:00+00:00")
        conn.commit()
        with patch("investment_agent.market_activity.now_et", return_value=_LIVE_TODAY):
            quotes, slot = _resolve_index_quotes(
                conn, session_date_et=_LIVE_SESSION, when=_LIVE_TODAY
            )
            result = evaluate_market_activity(conn, when=_LIVE_TODAY, persist=False)
        assert slot is None
        assert quotes["SPY"]["price"] == live_px["SPY"]
        assert quotes["DIA"]["price"] == live_px["DIA"]
        assert quotes["QQQ"]["price"] == live_px["QQQ"]
        assert result["snapshot_slot"] is None
        assert result["index_changes"]["SPY"] == 1.5
        assert result["index_changes"]["DIA"] == 0.9
        assert result["index_changes"]["QQQ"] == 1.8
        assert result["authoritative"] is True
        assert "SPY +0.77%" not in (result["summary"] or "")
        assert "SPY +1.50%" in (result["summary"] or "")
    finally:
        conn.close()


def test_live_session_keeps_snapshot_when_quotes_are_older_missing_or_prior_day():
    conn = _conn()
    try:
        frozen = {
            "SPY": _index_price(0.765),
            "DIA": _index_price(0.427),
            "QQQ": _index_price(1.019),
        }
        _seed_index_slot(
            conn,
            session=_LIVE_SESSION,
            slot="plus_15m",
            prices=frozen,
            captured_at="2026-12-17T14:46:00+00:00",
        )
        # 09:32 ET, before the snapshot, plus a prior-evening UTC stamp whose
        # calendar date is already the 17th.
        _seed_regime_quotes(
            conn,
            {"SPY": 110.0, "DIA": 110.0, "QQQ": 110.0},
            "2026-12-17T14:32:00+00:00",
        )
        _seed_regime_quotes(
            conn,
            {"SPY": 120.0, "DIA": 120.0, "QQQ": 120.0},
            "2026-12-17T03:30:00+00:00",
        )
        conn.commit()
        with patch("investment_agent.market_activity.now_et", return_value=_LIVE_TODAY):
            quotes, slot = _resolve_index_quotes(
                conn, session_date_et=_LIVE_SESSION, when=_LIVE_TODAY
            )
        assert slot == "plus_15m"
        assert quotes["SPY"]["price"] == frozen["SPY"]
        assert quotes["DIA"]["price"] == frozen["DIA"]
        assert quotes["QQQ"]["price"] == frozen["QQQ"]

        _seed_regime_quotes(
            conn,
            {"SPY": 130.0, "QQQ": 130.0},
            "2026-12-17T19:05:00+00:00",
        )
        conn.commit()
        with patch("investment_agent.market_activity.now_et", return_value=_LIVE_TODAY):
            missing, missing_slot = _resolve_index_quotes(
                conn, session_date_et=_LIVE_SESSION, when=_LIVE_TODAY
            )
        assert missing_slot == "plus_15m"
        assert missing["DIA"]["price"] == frozen["DIA"]
    finally:
        conn.close()


def test_prior_day_utc_stamp_is_not_a_same_day_live_quote():
    """A UTC date of today can still be yesterday evening in New York."""
    conn = _conn()
    try:
        _seed_regime_quotes(
            conn,
            {"SPY": 111.0, "DIA": 111.0, "QQQ": 111.0},
            "2026-12-17T03:30:00+00:00",
        )
        conn.commit()
        with patch("investment_agent.market_activity.now_et", return_value=_LIVE_TODAY):
            quotes, slot = _resolve_index_quotes(
                conn, session_date_et=_LIVE_SESSION, when=_LIVE_TODAY
            )
        assert slot is None
        assert quotes == {}
    finally:
        conn.close()


def test_mixed_timezone_strings_use_the_later_eastern_instant():
    """String order picks 14:46Z; Eastern time picks the 11:00 ET print."""
    conn = _conn()
    try:
        snapshot_px = {
            "SPY": _index_price(0.4),
            "DIA": _index_price(0.2),
            "QQQ": _index_price(0.3),
        }
        stale_string_max = {
            "SPY": _index_price(0.5),
            "DIA": _index_price(0.5),
            "QQQ": _index_price(0.5),
        }
        fresh = {
            "SPY": _index_price(1.25),
            "DIA": _index_price(0.8),
            "QQQ": _index_price(1.7),
        }
        _seed_index_slot(
            conn,
            session=_LIVE_SESSION,
            slot="plus_15m",
            prices=snapshot_px,
            captured_at="2026-12-17T09:46:00-05:00",
        )
        # 09:40 ET stored as UTC. Lexicographic max beats both the ET snapshot
        # and the later ET quote below, and it is not newer than the snapshot.
        _seed_regime_quotes(conn, stale_string_max, "2026-12-17T14:40:00+00:00")
        _seed_regime_quotes(
            conn,
            fresh,
            {
                "SPY": "2026-12-17T11:00:00-05:00",
                "DIA": "2026-12-17T16:00:00Z",
                "QQQ": "2026-12-17T16:05:00+00:00",
            },
        )
        conn.commit()
        with patch("investment_agent.market_activity.now_et", return_value=_LIVE_TODAY):
            quotes, slot = _resolve_index_quotes(
                conn, session_date_et=_LIVE_SESSION, when=_LIVE_TODAY
            )
        assert slot is None
        assert quotes["SPY"]["price"] == fresh["SPY"]
        assert quotes["DIA"]["price"] == fresh["DIA"]
        assert quotes["QQQ"]["price"] == fresh["QQQ"]
        assert quotes["DIA"]["captured_at"] == "2026-12-17T16:00:00Z"
    finally:
        conn.close()


def test_quotes_after_the_evaluation_clock_do_not_override():
    conn = _conn()
    try:
        snapshot_px = {"SPY": 100.4, "DIA": 100.2, "QQQ": 100.3}
        _seed_index_slot(
            conn,
            session=_LIVE_SESSION,
            slot="plus_15m",
            prices=snapshot_px,
            captured_at="2026-12-17T14:46:00+00:00",
        )
        as_of = datetime(2026, 12, 17, 10, 15, tzinfo=ET)
        _seed_regime_quotes(
            conn,
            {"SPY": 103.0, "DIA": 103.0, "QQQ": 103.0},
            "2026-12-17T16:30:00+00:00",
        )
        conn.commit()
        with patch("investment_agent.market_activity.now_et", return_value=as_of):
            quotes, slot = _resolve_index_quotes(
                conn, session_date_et=_LIVE_SESSION, when=as_of
            )
        assert slot == "plus_15m"
        assert quotes["SPY"]["price"] == snapshot_px["SPY"]
    finally:
        conn.close()


def test_historical_replay_keeps_quote_snapshots():
    conn = _conn()
    try:
        snapshot_px = {"SPY": 100.4, "DIA": 100.2, "QQQ": 100.3}
        _seed_index_slot(
            conn,
            session=_REPLAY_SESSION,
            slot="plus_15m",
            prices=snapshot_px,
            captured_at="2026-08-03T13:46:00+00:00",
        )
        _seed_regime_quotes(
            conn,
            {"SPY": 120.0, "DIA": 120.0, "QQQ": 120.0},
            "2026-12-17T19:00:00+00:00",
        )
        conn.commit()
        with patch("investment_agent.market_activity.now_et", return_value=_LIVE_TODAY):
            quotes, slot = _resolve_index_quotes(
                conn, session_date_et=_REPLAY_SESSION, when=_REPLAY_WHEN
            )
            result = evaluate_market_activity(conn, when=_REPLAY_WHEN, persist=False)
        assert slot == "plus_15m"
        assert quotes["SPY"]["price"] == snapshot_px["SPY"]
        assert result["session_date_et"] == _REPLAY_SESSION
        assert result["snapshot_slot"] == "plus_15m"
        assert result["index_changes"]["SPY"] == 0.4
        assert result["index_changes"]["DIA"] == 0.2
        assert result["index_changes"]["QQQ"] == 0.3
    finally:
        conn.close()


def test_weekend_keeps_the_quotes_fallback_when_today_has_no_snapshot():
    """A closed Saturday is not a live session, so Friday's last print remains."""
    conn = _conn()
    try:
        saturday = datetime(2026, 12, 19, 11, 0, tzinfo=ET)
        _seed_regime_quotes(
            conn,
            {"SPY": 105.0, "DIA": 104.0, "QQQ": 106.0},
            "2026-12-18T20:00:00+00:00",
        )
        conn.commit()
        with patch("investment_agent.market_activity.now_et", return_value=saturday):
            quotes, slot = _resolve_index_quotes(
                conn, session_date_et="2026-12-19", when=saturday
            )
        assert slot is None
        assert quotes["SPY"]["price"] == 105.0
        assert quotes["DIA"]["price"] == 104.0
        assert quotes["QQQ"]["price"] == 106.0
    finally:
        conn.close()


def test_historical_replay_without_snapshots_still_reads_quotes():
    conn = _conn()
    try:
        _seed_regime_quotes(
            conn,
            {"SPY": 101.0, "DIA": 102.0, "QQQ": 103.0},
            "2026-08-03T15:00:00+00:00",
        )
        conn.commit()
        with patch("investment_agent.market_activity.now_et", return_value=_LIVE_TODAY):
            quotes, slot = _resolve_index_quotes(
                conn, session_date_et=_REPLAY_SESSION, when=_REPLAY_WHEN
            )
        assert slot is None
        assert quotes["SPY"]["price"] == 101.0
        assert quotes["DIA"]["price"] == 102.0
        assert quotes["QQQ"]["price"] == 103.0
    finally:
        conn.close()
