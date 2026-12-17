"""Paper-worker index quotes: 5-minute SPY/DIA/QQQ refresh during NYSE hours."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import connect, init_db
from investment_agent.index_quote_refresh import (
    HISTORY_LOCKED_LINE,
    INDEX_QUOTE_REFRESH_INTERVAL_SEC,
    LOCKED_LINE,
    NO_KEY_LINE,
    IndexQuoteRefreshState,
    index_quote_refresh_interval_sec,
    refresh_regime_index_quotes,
)
from investment_agent.market_activity import (
    _resolve_index_quotes,
    evaluate_market_activity,
    list_recent_evaluations,
)
from investment_agent.quote_snapshots import upsert_quote_snapshot
from investment_agent.regime import REGIME_SYMBOLS

ET = ZoneInfo("America/New_York")
SECRET = "fh-test-secret-key"


def _et(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=ET)


def _db(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "ia.db"
    init_db(path)
    return connect(path, timeout=1.0)


class _Settings:
    def __init__(self, key: str = "test-key") -> None:
        self.finnhub_api_key = key


class _Client:
    def __init__(
        self,
        prices: dict[str, float] | None = None,
        *,
        error: BaseException | None = None,
        fail_symbols: set[str] | None = None,
    ) -> None:
        self.prices = prices or {"SPY": 101.5, "DIA": 100.9, "QQQ": 101.8}
        self.error = error
        self.fail_symbols = fail_symbols or set()
        self.symbols: list[str] = []
        self.closed = False

    def get_quote(self, symbol: str) -> dict:
        self.symbols.append(symbol)
        if self.error is not None and (not self.fail_symbols or symbol in self.fail_symbols):
            raise self.error
        price = self.prices[symbol]
        return {
            "c": price,
            "o": 100.0,
            "h": price + 0.4,
            "l": price - 0.4,
            "pc": 99.0,
        }

    def close(self) -> None:
        self.closed = True


class _Clock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _refresh(conn: sqlite3.Connection, client: _Client, **overrides):
    kwargs = dict(
        now=_et(2026, 12, 15, 11, 0),
        state=IndexQuoteRefreshState(),
        settings=_Settings(),
        client_factory=lambda _settings: client,
        monotonic=_Clock(),
        record_evaluation=False,
        busy_timeout_ms=200,
    )
    kwargs.update(overrides)
    return refresh_regime_index_quotes(conn, **kwargs)


def _load_worker():
    path = ROOT / "scripts" / "run_paper_worker.py"
    spec = importlib.util.spec_from_file_location("run_paper_worker_index_quotes", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _index_price(change_pct: float, open_px: float = 100.0) -> float:
    return open_px * (1.0 + change_pct / 100.0)


def test_interval_constant_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    assert INDEX_QUOTE_REFRESH_INTERVAL_SEC == 300
    monkeypatch.delenv("INDEX_QUOTE_REFRESH_SEC", raising=False)
    assert index_quote_refresh_interval_sec() == 300
    monkeypatch.setenv("INDEX_QUOTE_REFRESH_SEC", "120")
    assert index_quote_refresh_interval_sec() == 120
    monkeypatch.setenv("INDEX_QUOTE_REFRESH_SEC", "nope")
    assert index_quote_refresh_interval_sec() == 300
    monkeypatch.setenv("INDEX_QUOTE_REFRESH_SEC", "0")
    assert index_quote_refresh_interval_sec() == 300


def test_refresh_during_market_hours_writes_quote_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = _db(tmp_path)
    client = _Client()
    try:
        result = _refresh(conn, client)
        assert result["ran"] is True
        assert result["skipped"] is None
        assert result["updated"] == ["SPY", "DIA", "QQQ"]
        assert client.closed is True
        assert client.symbols == ["SPY", "DIA", "QQQ"]
        rows = conn.execute(
            """
            SELECT ticker, price, open, high, low, prev_close, captured_at, source
            FROM quotes
            ORDER BY ticker
            """
        ).fetchall()
        assert [row["ticker"] for row in rows] == ["DIA", "QQQ", "SPY"]
        by_ticker = {row["ticker"]: row for row in rows}
        spy = by_ticker["SPY"]
        assert spy["price"] == 101.5
        assert spy["open"] == 100.0
        assert spy["high"] == 101.9
        assert spy["low"] == 101.1
        assert spy["prev_close"] == 99.0
        assert spy["captured_at"] == "2026-12-15T16:00:00+00:00"
        assert spy["source"] == "finnhub"
        assert "paper-worker: index quotes updated SPY, DIA, QQQ" in capsys.readouterr().out
    finally:
        conn.close()


def test_throttled_until_five_minutes_elapse(
    tmp_path: Path,
) -> None:
    conn = _db(tmp_path)
    client = _Client()
    state = IndexQuoteRefreshState()
    clock = _Clock(1_000.0)
    now = _et(2026, 12, 15, 10, 0)
    try:
        first = _refresh(
            conn, client, now=now, state=state, monotonic=clock, interval_sec=300
        )
        assert first["ran"] is True
        clock.now += 299
        second = _refresh(
            conn, client, now=now, state=state, monotonic=clock, interval_sec=300
        )
        assert second["skipped"] == "throttled"
        assert second["ran"] is False
        assert client.symbols == ["SPY", "DIA", "QQQ"]
        clock.now += 1
        third = _refresh(
            conn, client, now=now, state=state, monotonic=clock, interval_sec=300
        )
        assert third["ran"] is True
        assert client.symbols == ["SPY", "DIA", "QQQ", "SPY", "DIA", "QQQ"]
    finally:
        conn.close()


def test_explicit_interval_overrides_a_shorter_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INDEX_QUOTE_REFRESH_SEC", "1")
    conn = _db(tmp_path)
    client = _Client()
    state = IndexQuoteRefreshState()
    clock = _Clock(50.0)
    try:
        _refresh(conn, client, state=state, monotonic=clock, interval_sec=300)
        clock.now += 30
        skipped = _refresh(conn, client, state=state, monotonic=clock, interval_sec=300)
        assert skipped["skipped"] == "throttled"
        assert len(client.symbols) == 3
    finally:
        conn.close()


@pytest.mark.parametrize(
    "moment",
    [
        _et(2026, 12, 15, 9, 29),
        _et(2026, 12, 15, 16, 0),
        _et(2026, 12, 12, 11, 0),
        _et(2026, 12, 13, 11, 0),
        _et(2026, 12, 25, 11, 0),
        _et(2026, 7, 3, 12, 0),
    ],
)
def test_skipped_outside_regular_hours_weekends_and_holidays(
    tmp_path: Path, moment: datetime
) -> None:
    conn = _db(tmp_path)
    client = _Client()
    try:
        result = _refresh(conn, client, now=moment)
        assert result["skipped"] == "outside_hours"
        assert result["ran"] is False
        assert client.symbols == []
        assert client.closed is False
        count = conn.execute("SELECT COUNT(*) AS n FROM quotes").fetchone()["n"]
        assert count == 0
    finally:
        conn.close()


def test_open_and_last_minute_of_the_session_run(tmp_path: Path) -> None:
    for moment in (_et(2026, 12, 15, 9, 30), _et(2026, 12, 15, 15, 59)):
        conn = _db(tmp_path)
        client = _Client()
        try:
            result = _refresh(conn, client, now=moment, state=IndexQuoteRefreshState())
            assert result["ran"] is True
            assert result["updated"] == list(REGIME_SYMBOLS)
        finally:
            conn.close()


def test_missing_api_key_logs_once_and_does_not_fetch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = _db(tmp_path)
    client = _Client()
    state = IndexQuoteRefreshState()
    try:
        first = _refresh(conn, client, state=state, settings=_Settings(key=""))
        second = _refresh(conn, client, state=state, settings=_Settings(key="   "))
        assert first["skipped"] == "no_key"
        assert second["skipped"] == "no_key"
        assert client.symbols == []
        out = capsys.readouterr().out
        assert out.count(NO_KEY_LINE) == 1
        assert "Traceback" not in out
        assert SECRET not in out
    finally:
        conn.close()


def test_finnhub_error_is_redacted_and_throttled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = _db(tmp_path)
    boom = TimeoutError(
        f"timed out token={SECRET} https://finnhub.io/api/v1/quote?symbol=SPY&token={SECRET}"
    )
    client = _Client(error=boom)
    state = IndexQuoteRefreshState()
    clock = _Clock(10.0)
    try:
        result = _refresh(
            conn,
            client,
            state=state,
            monotonic=clock,
            settings=_Settings(key=SECRET),
        )
        assert result["ran"] is True
        assert result["updated"] == []
        assert result["evaluation_recorded"] is False
        assert client.closed is True
        text = capsys.readouterr().out
        logged = conn.execute("SELECT detail FROM ingest_log").fetchall()
        blob = text + " ".join(row["detail"] for row in logged)
        assert SECRET not in blob
        assert "token=[redacted]" in blob
        assert "Traceback" not in text
        clock.now += 60
        again = _refresh(
            conn,
            client,
            state=state,
            monotonic=clock,
            settings=_Settings(key=SECRET),
        )
        assert again["skipped"] == "throttled"
        assert client.symbols == ["SPY", "DIA", "QQQ"]
    finally:
        conn.close()


def test_partial_symbol_failure_does_not_record_evaluation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = _db(tmp_path)
    client = _Client(
        error=RuntimeError(f"rate limit token={SECRET}"),
        fail_symbols={"DIA"},
    )
    try:
        result = _refresh(
            conn,
            client,
            settings=_Settings(key=SECRET),
            record_evaluation=True,
        )
        assert result["updated"] == ["SPY", "QQQ"]
        assert result["evaluation_recorded"] is False
        stored = {
            row["ticker"]
            for row in conn.execute("SELECT ticker FROM quotes").fetchall()
        }
        assert stored == {"SPY", "QQQ"}
        history = conn.execute(
            "SELECT COUNT(*) AS n FROM market_activity_evaluations"
        ).fetchone()["n"]
        assert history == 0
        blob = capsys.readouterr().out
        assert SECRET not in blob
        assert "Traceback" not in blob
    finally:
        conn.close()


def test_database_lock_does_not_raise_and_retries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = _db(tmp_path)
    locker = sqlite3.connect(tmp_path / "ia.db", timeout=0.1)
    locker.execute("BEGIN EXCLUSIVE")
    client = _Client()
    state = IndexQuoteRefreshState()
    clock = _Clock(5.0)
    try:
        locked = _refresh(
            conn,
            client,
            state=state,
            monotonic=clock,
            busy_timeout_ms=200,
        )
        assert locked["locked"] is True
        assert locked["skipped"] == "locked"
        assert locked["ran"] is False
        assert state.last_attempt_monotonic is None
        assert LOCKED_LINE in capsys.readouterr().out
        locker.rollback()
        clock.now += 1
        retried = _refresh(conn, client, state=state, monotonic=clock)
        assert retried["ran"] is True
        assert retried["updated"] == ["SPY", "DIA", "QQQ"]
    finally:
        locker.close()
        conn.close()


def test_history_lock_keeps_the_quotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def locked(_conn, *, when=None, persist=False):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(
        "investment_agent.market_activity.evaluate_market_activity",
        locked,
    )
    conn = _db(tmp_path)
    client = _Client()
    try:
        result = _refresh(conn, client, record_evaluation=True)
        assert result["ran"] is True
        assert result["updated"] == ["SPY", "DIA", "QQQ"]
        assert result["evaluation_recorded"] is False
        assert result["locked"] is True
        count = conn.execute("SELECT COUNT(*) AS n FROM quotes").fetchone()["n"]
        assert count == 3
        assert HISTORY_LOCKED_LINE in capsys.readouterr().out
        assert "Traceback" not in capsys.readouterr().out
    finally:
        conn.close()


def test_fresher_quotes_update_market_activity(tmp_path: Path) -> None:
    """A 5-minute refresh replaces the frozen plus_15m index direction."""
    conn = _db(tmp_path)
    session = "2026-12-17"
    when = _et(2026, 12, 17, 14, 27)
    frozen = {
        "SPY": _index_price(0.765),
        "DIA": _index_price(0.427),
        "QQQ": _index_price(1.019),
    }
    live = {"SPY": 101.5, "DIA": 100.9, "QQQ": 101.8}
    for symbol, price in frozen.items():
        upsert_quote_snapshot(
            conn,
            session_date_et=session,
            slot="plus_15m",
            ticker=symbol,
            captured_at="2026-12-17T14:46:00+00:00",
            price=price,
            open_px=100.0,
            prev_close=100.0,
        )
    conn.commit()
    client = _Client(live)
    try:
        with patch("investment_agent.market_activity.now_et", return_value=when):
            result = _refresh(conn, client, now=when, record_evaluation=True)
            quotes, slot = _resolve_index_quotes(
                conn, session_date_et=session, when=when
            )
            evaluated = evaluate_market_activity(conn, when=when, persist=False)
        assert result["ran"] is True
        assert result["evaluation_recorded"] is True
        assert slot is None
        assert quotes["SPY"]["price"] == 101.5
        assert quotes["DIA"]["open"] == 100.0
        assert quotes["QQQ"]["prev_close"] == 99.0
        assert quotes["SPY"]["captured_at"] == "2026-12-17T19:27:00+00:00"
        assert evaluated["index_changes"]["SPY"] == 1.5
        assert evaluated["index_changes"]["DIA"] == 0.9
        assert evaluated["index_changes"]["QQQ"] == 1.8
        assert "SPY +1.50%" in (evaluated["summary"] or "")
        assert "SPY +0.77%" not in (evaluated["summary"] or "")
        recent = list_recent_evaluations(conn, session, limit=5)
        assert len(recent) == 1
        assert "SPY +1.50%" in (recent[0]["summary"] or "")
        assert recent[0]["captured_at"].startswith("2026-12-17T14:27:00")
    finally:
        conn.close()


def test_loop_refreshes_before_the_tick_and_survives_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = _load_worker()
    monkeypatch.setenv("INDEX_QUOTE_REFRESH_IN_TESTS", "1")
    order: list[str] = []

    def refresh(_conn, **kwargs):
        order.append("refresh")
        assert kwargs.get("interval_sec") == 300
        if len(order) == 1:
            raise RuntimeError(f"token={SECRET}")
        return {"ran": False}

    def tick(_conn, **_kwargs):
        order.append("tick")
        return {
            "ok": True,
            "session_date_et": "2026-12-15",
            "signal": {},
            "balances": {},
        }

    monkeypatch.setattr(worker, "refresh_regime_index_quotes", refresh)
    monkeypatch.setattr(worker, "_pull_ia_results_quietly", lambda _conn: order.append("pull"))
    monkeypatch.setattr(worker, "run_paper_tick", tick)
    db = tmp_path / "paper.db"
    worker.init_db(db)
    conn = worker.connect(db, timeout=1.0)
    try:
        worker.run_paper_worker_loop(
            conn,
            once=False,
            loop=True,
            interval=60,
            session_date_et="2026-12-15",
            starting_cash=15_000.0,
            force_complete=False,
            use_minute_bars=False,
            json_out=False,
            sleep=lambda _seconds: None,
            max_cycles=2,
            index_quote_interval_sec=300,
        )
        out = capsys.readouterr().out
        assert order == ["refresh", "pull", "tick", "refresh", "pull", "tick"]
        assert SECRET not in out
        assert "Traceback" not in out
        assert "index quotes skipped" in out
    finally:
        conn.close()


def test_pytest_loop_does_not_call_finnhub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _load_worker()
    monkeypatch.delenv("INDEX_QUOTE_REFRESH_IN_TESTS", raising=False)
    called = {"n": 0}

    def refresh(_conn, **_kwargs):
        called["n"] += 1
        return {"ran": False}

    monkeypatch.setattr(worker, "refresh_regime_index_quotes", refresh)
    monkeypatch.setattr(worker, "_pull_ia_results_quietly", lambda _conn: None)
    monkeypatch.setattr(
        worker,
        "run_paper_tick",
        lambda _conn, **_kwargs: {
            "ok": True,
            "session_date_et": "2026-12-15",
            "signal": {},
            "balances": {},
        },
    )
    db = tmp_path / "paper.db"
    worker.init_db(db)
    conn = worker.connect(db, timeout=1.0)
    try:
        worker.run_paper_worker_loop(
            conn,
            once=True,
            loop=False,
            interval=60,
            session_date_et="2026-12-15",
            starting_cash=15_000.0,
            force_complete=False,
            use_minute_bars=False,
            json_out=False,
            max_cycles=1,
        )
        assert called["n"] == 0
    finally:
        conn.close()
