"""Tests for overnight research funnel + Special Watch morning handoff."""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import init_db, insert_ohlcv_rows, insert_ticker_metrics
from investment_agent.market_activity import PRODUCE_TRADE_MIN, TRADE_MIN
from investment_agent.overnight_funnel import (
    SPECIAL_WATCH_PRESET,
    build_shortlist_rows,
    load_special_watch_tickers,
    morning_assessment_tickers,
    run_overnight_funnel,
    save_overnight_handoff,
    stage0_filter_eligible,
    union_special_watch_into_shortlist,
)
from investment_agent.watchlist import (
    add_special_watch_ticker,
    load_preset_into_watchlist,
    load_preset_tickers,
    upsert_tickers,
)


def _seed_symbol(
    conn: sqlite3.Connection,
    ticker: str,
    *,
    adv: float,
    avg_range: float,
    close: float = 100.0,
    days: int = 30,
) -> None:
    end = datetime.now(timezone.utc).date()
    rows = []
    for i in range(days):
        d = (end - timedelta(days=days - i)).isoformat()
        rows.append(
            {
                "ticker": ticker,
                "date": d,
                "open": close * 0.99,
                "high": close * 1.02,
                "low": close * 0.98,
                "close": close,
                "volume": int(adv / close / 20),
                "source": "test",
            }
        )
    insert_ohlcv_rows(conn, rows)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    insert_ticker_metrics(
        conn,
        {
            "ticker": ticker,
            "computed_at": now,
            "adv_dollar": adv,
            "avg_range_pct": avg_range,
            "liquidity_cap": adv * 0.01 * 0.8,
            "last_close": close,
            "last_quote": close,
            "meets_liquidity_min": 1 if adv >= 2_000_000 else 0,
            "near_swing_target": 1 if 2.0 <= avg_range <= 4.0 else 0,
        },
    )


def test_ma_gate_not_loosened():
    """Funnel must not move the paper-branch day gate.

    Equality pins the calibrated floors. Main's produce/flip pair is 55/55.
    Accepting that pair, or dropping these floors, fails this test.
    Preserve still requires score ≥60 and SPY 20d > 0 (bull_gate_ok).
    """
    from investment_agent.confirmation import (
        CONFIRMATION_PASS_CAUTION_MIN,
        CONFIRMATION_PASS_MIN,
    )
    from investment_agent.market_activity import FLIP_EXIT_MIN, authorize_trade, band_for_score
    from investment_agent.risk_engine import RISK_MAX_DRAWDOWN_PCT, RISK_MIN_RR
    from investment_agent.strategy import MAX_STOP_RISK_DOLLARS

    assert TRADE_MIN == 60
    assert PRODUCE_TRADE_MIN == 50
    assert FLIP_EXIT_MIN == 45
    assert FLIP_EXIT_MIN < PRODUCE_TRADE_MIN < TRADE_MIN

    average = band_for_score(60)
    assert average.allow_trade is True
    assert band_for_score(59).allow_trade is False
    assert authorize_trade(
        score=80,
        band=band_for_score(80),
        bull_gate_ok=False,
        day_gate_mode="preserve",
    ) is False
    assert authorize_trade(
        score=60,
        band=average,
        bull_gate_ok=True,
        day_gate_mode="preserve",
    ) is True
    assert authorize_trade(
        score=59,
        band=band_for_score(59),
        bull_gate_ok=True,
        day_gate_mode="preserve",
    ) is False
    assert authorize_trade(
        score=50,
        band=band_for_score(50),
        bull_gate_ok=False,
        day_gate_mode="produce",
    ) is True
    assert authorize_trade(
        score=49,
        band=band_for_score(49),
        bull_gate_ok=True,
        day_gate_mode="produce",
    ) is False

    assert CONFIRMATION_PASS_MIN == 75
    assert CONFIRMATION_PASS_CAUTION_MIN == 70
    assert MAX_STOP_RISK_DOLLARS == 50.0
    assert RISK_MIN_RR == 1.5
    assert RISK_MAX_DRAWDOWN_PCT == 10.0

    source = (ROOT / "src/investment_agent/overnight_funnel.py").read_text(encoding="utf-8")
    assert "PRODUCE_TRADE_MIN =" not in source
    assert "TRADE_MIN =" not in source
    assert "FLIP_EXIT_MIN =" not in source


def test_special_watch_preset_is_datacenter_us():
    assert SPECIAL_WATCH_PRESET == "datacenter_us"
    tickers = load_preset_tickers("datacenter_us")
    assert len(tickers) >= 90
    assert "VRT" in tickers


def test_r1000_preset_loads():
    tickers = load_preset_tickers("r1000")
    assert len(tickers) >= 900
    assert "AAPL" in tickers
    assert "SPY" in tickers
    assert "DIA" in tickers
    assert "QQQ" in tickers


def test_stage0_filters_and_keeps_regime():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "funnel.db"
        init_db(path)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        upsert_tickers(conn, ["AAA", "BBB", "CCC", "SPY"])
        _seed_symbol(conn, "AAA", adv=8_000_000, avg_range=3.0, close=50)
        _seed_symbol(conn, "BBB", adv=1_000_000, avg_range=3.0, close=50)  # low ADV
        _seed_symbol(conn, "CCC", adv=8_000_000, avg_range=0.5, close=50)  # quiet
        _seed_symbol(conn, "SPY", adv=1e9, avg_range=1.0, close=500)
        conn.commit()

        out = stage0_filter_eligible(
            conn, ["AAA", "BBB", "CCC", "SPY"], adv_min=5_000_000
        )
        tickers = {e["ticker"] for e in out["eligible"]}
        assert "AAA" in tickers
        assert "SPY" in tickers
        assert "BBB" not in tickers
        assert "CCC" not in tickers
        conn.close()


def test_build_shortlist_forces_special_watch():
    scored = [
        {
            "ticker": f"T{i:02d}",
            "opportunity_score": 90 - i,
            "score": 0.8,
            "dollar_hit_rate_pct": 50,
            "adv_dollar": 10_000_000,
            "plan_complete": i < 5,
        }
        for i in range(25)
    ]
    special = ["VRT", "NBIS", "ZZZZ"]
    shortlist = build_shortlist_rows(scored, special_watch=special, target_size=30)
    trade = [r for r in shortlist if not r.get("regime_only")]
    tickers = {r["ticker"] for r in trade}
    assert "VRT" in tickers
    assert "NBIS" in tickers
    assert "ZZZZ" in tickers
    forced = [r for r in trade if r.get("forced_special_watch")]
    assert any(r["ticker"] == "ZZZZ" for r in forced)
    assert any(r["ticker"] == "SPY" for r in shortlist)


def test_run_overnight_funnel_includes_special_watch_every_day():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "funnel.db"
        init_db(path)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        load_preset_into_watchlist(conn, "starter10")
        # Seed starter names + one special-watch name that may not be in starter10.
        for t in ("AAPL", "MSFT", "NVDA", "AMD", "META", "SPY", "DIA", "QQQ", "VRT"):
            _seed_symbol(conn, t, adv=20_000_000, avg_range=3.1, close=120)
        add_special_watch_ticker(conn, "datacenter_us", "TESTY")
        _seed_symbol(conn, "TESTY", adv=6_000_000, avg_range=2.5, close=40)
        conn.commit()

        handoff = run_overnight_funnel(
            conn,
            shortlist_size=25,
            persist=True,
            db_path=path,
        )
        trade = [r for r in handoff["shortlist"] if not r.get("regime_only")]
        tickers = {r["ticker"] for r in trade}
        special = load_special_watch_tickers(conn)
        assert "VRT" in special
        assert "TESTY" in special
        # Every special-watch name must be on the morning shortlist.
        for t in special:
            assert t in tickers, f"missing special watch ticker {t}"
        assert handoff["special_watch_included"] is True
        assert handoff["forced_special_watch_count"] >= 1
        assert handoff["shortlist_size"] >= len(special)

        # File + settings persistence
        from investment_agent.overnight_funnel import handoff_path, load_overnight_handoff

        assert handoff_path(path).is_file()
        loaded = load_overnight_handoff(conn, db_path=path)
        assert loaded is not None
        assert loaded["session_date_et"] == handoff["session_date_et"]

        morning = morning_assessment_tickers(conn, refresh_if_missing=False)
        assert morning["special_watch_included"] is True
        for t in special:
            assert t in morning["tickers"]

        conn.close()


def _open_funnel_db(tmp: str) -> tuple[sqlite3.Connection, Path]:
    path = Path(tmp) / "funnel.db"
    init_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    add_special_watch_ticker(conn, "datacenter_us", "KEEPME")
    conn.commit()
    return conn, path


def _store_handoff(conn: sqlite3.Connection, path: Path, generated_at: str, ticker: str) -> None:
    save_overnight_handoff(
        conn,
        {
            "generated_at": generated_at,
            "session_date_et": "2026-12-01",
            "shortlist": [{"ticker": ticker, "opportunity_score": 80, "plan_complete": True}],
        },
        db_path=path,
    )
    conn.commit()


def test_stale_handoff_rebuilds_and_keeps_special_watch(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        conn, path = _open_funnel_db(tmp)
        old = (datetime.now(timezone.utc) - timedelta(hours=48)).replace(microsecond=0).isoformat()
        _store_handoff(conn, path, old, "OLDNAME")
        calls: list[dict] = []

        def fake_run(conn_arg, **kwargs):
            calls.append(kwargs)
            return {
                "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                "stale": False,
                "shortlist": [{"ticker": "NEWNAME", "opportunity_score": 90, "plan_complete": True}],
            }

        monkeypatch.setattr("investment_agent.overnight_funnel.run_overnight_funnel", fake_run)
        skipped = morning_assessment_tickers(conn, refresh_if_missing=False)
        assert calls == []
        assert "OLDNAME" in skipped["tickers"]
        assert "KEEPME" in skipped["tickers"]
        assert skipped["from_overnight"] is False

        morning = morning_assessment_tickers(conn, refresh_if_missing=True)
        assert len(calls) == 1
        assert calls[0]["persist"] is True
        assert calls[0]["force_special_watch"] is True
        assert calls[0]["special_watch_preset"] == SPECIAL_WATCH_PRESET
        assert "NEWNAME" in morning["tickers"]
        assert "OLDNAME" not in morning["tickers"]
        assert "KEEPME" in morning["tickers"]
        assert morning["special_watch_included"] is True
        assert morning["from_overnight"] is True
        conn.close()


def test_fresh_handoff_does_not_rebuild(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        conn, path = _open_funnel_db(tmp)
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        _store_handoff(conn, path, now, "FRESH")
        calls: list[dict] = []
        monkeypatch.setattr(
            "investment_agent.overnight_funnel.run_overnight_funnel",
            lambda *args, **kwargs: calls.append(kwargs),
        )
        morning = morning_assessment_tickers(conn, refresh_if_missing=True)
        assert calls == []
        assert "FRESH" in morning["tickers"]
        assert "KEEPME" in morning["tickers"]
        assert morning["special_watch_included"] is True
        assert morning["from_overnight"] is True
        assert morning["handoff"]["stale"] is False
        conn.close()


def test_unparseable_handoff_age_does_not_rebuild(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        conn, path = _open_funnel_db(tmp)
        _store_handoff(conn, path, "not-a-timestamp", "KEPT")
        calls: list[dict] = []
        monkeypatch.setattr(
            "investment_agent.overnight_funnel.run_overnight_funnel",
            lambda *args, **kwargs: calls.append(kwargs),
        )
        morning = morning_assessment_tickers(conn, refresh_if_missing=True)
        assert calls == []
        assert morning["handoff"]["stale"] is None
        assert "KEPT" in morning["tickers"]
        assert "KEEPME" in morning["tickers"]
        conn.close()


def test_rebuild_failure_keeps_stale_handoff_and_special_watch(monkeypatch, caplog):
    with tempfile.TemporaryDirectory() as tmp:
        conn, path = _open_funnel_db(tmp)
        old = (datetime.now(timezone.utc) - timedelta(hours=48)).replace(microsecond=0).isoformat()
        _store_handoff(conn, path, old, "OLDNAME")

        def boom(*args, **kwargs):
            raise RuntimeError("funnel down")

        monkeypatch.setattr("investment_agent.overnight_funnel.run_overnight_funnel", boom)
        with caplog.at_level(logging.WARNING, logger="investment_agent.overnight_funnel"):
            morning = morning_assessment_tickers(conn, refresh_if_missing=True)
        assert "OLDNAME" in morning["tickers"]
        assert "KEEPME" in morning["tickers"]
        assert morning["special_watch_included"] is True
        assert morning["from_overnight"] is False
        assert morning["handoff"]["stale"] is True
        assert "stale" in caplog.text.lower()
        conn.close()


def test_missing_handoff_rebuild_failure_does_not_crash(monkeypatch, caplog):
    with tempfile.TemporaryDirectory() as tmp:
        conn, _path = _open_funnel_db(tmp)
        # A handoff file next to the default database must not satisfy this case.
        monkeypatch.setattr(
            "investment_agent.overnight_funnel.load_overnight_handoff",
            lambda *args, **kwargs: None,
        )

        def boom(*args, **kwargs):
            raise RuntimeError("funnel down")

        monkeypatch.setattr("investment_agent.overnight_funnel.run_overnight_funnel", boom)
        with caplog.at_level(logging.WARNING, logger="investment_agent.overnight_funnel"):
            morning = morning_assessment_tickers(conn, refresh_if_missing=True)
        assert morning["handoff"] is None
        assert "KEEPME" in morning["tickers"]
        assert morning["special_watch_included"] is True
        assert morning["from_overnight"] is False
        assert "missing" in caplog.text.lower()
        conn.close()


def test_union_special_watch_idempotent():
    base = [{"ticker": "AAPL", "opportunity_score": 70, "plan_complete": True}]
    special = ["AAPL", "VRT"]
    once = union_special_watch_into_shortlist(base, special)
    twice = union_special_watch_into_shortlist(once, special)
    trade_once = [r["ticker"] for r in once if not r.get("regime_only")]
    trade_twice = [r["ticker"] for r in twice if not r.get("regime_only")]
    assert trade_once.count("AAPL") == 1
    assert "VRT" in trade_twice
    assert trade_twice.count("VRT") == 1


def test_ensure_special_watch_for_morning_activates_tickers():
    from investment_agent.db import get_active_watchlist
    from investment_agent.overnight_funnel import ensure_special_watch_for_morning

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "funnel.db"
        init_db(path)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        load_preset_into_watchlist(conn, "starter10")
        for t in ("AAPL", "MSFT", "SPY", "DIA", "QQQ"):
            _seed_symbol(conn, t, adv=20_000_000, avg_range=3.0, close=100)
        add_special_watch_ticker(conn, "datacenter_us", "FORCEX")
        _seed_symbol(conn, "FORCEX", adv=7_000_000, avg_range=2.8, close=55)
        # Deactivate FORCEX to prove morning re-activates it.
        conn.execute("UPDATE watchlist SET active = 0 WHERE ticker = 'FORCEX'")
        conn.commit()

        assessment = ensure_special_watch_for_morning(conn, refresh_if_missing=True)
        active = set(get_active_watchlist(conn))
        assert "FORCEX" in active
        assert assessment["special_watch_included"] is True
        assert "FORCEX" in assessment["tickers"]
        conn.close()
