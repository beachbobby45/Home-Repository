"""15-minute quote refresh: plist calendar, market-hours exit, DB lock, health."""

from __future__ import annotations

import plistlib
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.close_report import save_rank_snapshot
from investment_agent.db import connect, init_db
from investment_agent.execution.health_check import (
    QUOTES_LABEL,
    quotes_agent_check,
    run_health_check,
)
from investment_agent.execution.paper_ledger import (
    ACCOUNT_ALL,
    ACCOUNT_GATE,
    upsert_session_log,
)
from investment_agent.quote_refresh import (
    BUSY_LINE,
    MAX_SYMBOLS_PER_RUN,
    OUTSIDE_HOURS_LINE,
    execute_quote_refresh,
    quote_refresh_symbols,
)

ET = ZoneInfo("America/New_York")
INSTALLER = ROOT / "scripts" / "install_quote_refresh_mac.sh"
RUNNER = ROOT / "scripts" / "run_quote_refresh_mac.sh"


def _et(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=ET)


class _Settings:
    finnhub_api_key = "test-key"


class _Client:
    def __init__(self) -> None:
        self.symbols: list[str] = []
        self.closed = False

    def get_quote(self, symbol: str) -> dict:
        self.symbols.append(symbol)
        return {"c": 100.5, "o": 99.0, "h": 101.0, "l": 98.0, "pc": 97.0}

    def close(self) -> None:
        self.closed = True


def _plist(*extra: str) -> dict:
    proc = subprocess.run(
        ["bash", str(INSTALLER), "--print-plist", *extra],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return plistlib.loads(proc.stdout.encode("utf-8"))


def _expected_slots(*, pacific: bool) -> set[tuple[int, int]]:
    slots: set[tuple[int, int]] = set()
    for hour in range(9, 17):
        for minute in (0, 15, 30, 45):
            if hour == 9 and minute < 30:
                continue
            if hour == 16 and minute > 0:
                continue
            shifted = hour - 3 if pacific else hour
            slots.add((shifted, minute))
    return slots


def _calendar(plist: dict) -> dict[tuple[int, int], list[int]]:
    interval = plist["StartCalendarInterval"]
    assert isinstance(interval, list)
    found: dict[tuple[int, int], list[int]] = {}
    for entry in interval:
        assert isinstance(entry, dict)
        assert set(entry) == {"Weekday", "Hour", "Minute"}
        weekday = int(entry["Weekday"])
        assert weekday in {1, 2, 3, 4, 5}
        found.setdefault((int(entry["Hour"]), int(entry["Minute"])), []).append(weekday)
    return found


def test_installer_syntax() -> None:
    proc = subprocess.run(
        ["bash", "-n", str(INSTALLER)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    proc = subprocess.run(
        ["bash", "-n", str(RUNNER)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_et_plist_is_weekday_only_every_15_minutes() -> None:
    plist = _plist()
    assert plist["Label"] == "com.investment-agent.quotes15m"
    assert plist["ProgramArguments"] == [
        "/bin/bash",
        str(ROOT / "scripts" / "run_quote_refresh_mac.sh"),
    ]
    assert str(plist["StandardOutPath"]).endswith("/quotes15m.out.log")
    assert str(plist["StandardErrorPath"]).endswith("/quotes15m.err.log")
    found = _calendar(plist)
    assert set(found) == _expected_slots(pacific=False)
    assert (9, 30) in found
    assert (16, 0) in found
    assert (9, 0) not in found
    assert (16, 15) not in found
    for days in found.values():
        assert sorted(days) == [1, 2, 3, 4, 5]
    assert len(plist["StartCalendarInterval"]) == 27 * 5


def test_pacific_plist_shifts_three_hours() -> None:
    plist = _plist("--pacific")
    found = _calendar(plist)
    assert set(found) == _expected_slots(pacific=True)
    assert (6, 30) in found
    assert (13, 0) in found
    # 12:30 ET lands at 9:30 PT. 16:00 ET lands at 13:00, so 16:00 is gone.
    assert (16, 0) not in found
    for days in found.values():
        assert sorted(days) == [1, 2, 3, 4, 5]
    assert len(plist["StartCalendarInterval"]) == 27 * 5


def test_plist_runs_the_project_interpreter_via_the_shell() -> None:
    plist = _plist()
    script = Path(plist["ProgramArguments"][1])
    text = script.read_text(encoding="utf-8")
    assert 'source "$ROOT/scripts/_resolve_python_env.sh"' in text
    assert '"$PY"' in text
    assert "python3" not in text
    joined = " ".join(plist["ProgramArguments"])
    assert "python3" not in joined
    assert "python" not in Path(plist["ProgramArguments"][0]).name


def test_outside_market_hours_exits_without_opening_the_db(capsys: pytest.CaptureFixture[str]) -> None:
    def connect_fn(*_args, **_kwargs):
        raise AssertionError("database should stay closed")

    outside = [
        _et(2026, 12, 15, 9, 29),
        _et(2026, 12, 15, 16, 0),
        _et(2026, 12, 12, 11, 0),
        _et(2026, 12, 25, 11, 0),
    ]
    for moment in outside:
        code = execute_quote_refresh(
            now=moment,
            settings=_Settings(),
            connect_fn=connect_fn,
            client_factory=lambda _settings: (_ for _ in ()).throw(AssertionError("no fetch")),
        )
        assert code == 0
    out = capsys.readouterr().out
    assert out.count(OUTSIDE_HOURS_LINE) == len(outside)
    assert "Traceback" not in out


def test_open_and_inside_hours_write_quotes_only(tmp_path: Path) -> None:
    db = tmp_path / "ia.db"
    init_db(db)
    client = _Client()
    code = execute_quote_refresh(
        now=_et(2026, 12, 15, 9, 30),
        db_path=db,
        settings=_Settings(),
        client_factory=lambda _settings: client,
    )
    assert code == 0
    assert client.closed is True
    assert "SPY" in client.symbols
    conn = connect(db)
    try:
        rows = conn.execute(
            "SELECT ticker, price, source FROM quotes ORDER BY ticker"
        ).fetchall()
        stored = {row["ticker"]: (row["price"], row["source"]) for row in rows}
        assert stored["SPY"] == (100.5, "finnhub")
        assert conn.execute("SELECT COUNT(*) FROM regime_snapshots").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM market_activity_evaluations").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM quote_snapshots").fetchone()[0] == 0
    finally:
        conn.close()


def test_symbols_are_the_trade_refresh_set(tmp_path: Path) -> None:
    db = tmp_path / "ia.db"
    init_db(db)
    conn = connect(db)
    day = "2026-12-15"
    try:
        save_rank_snapshot(
            conn,
            day,
            [{"ticker": f"R{i}"} for i in range(12)],
        )
        upsert_session_log(
            conn,
            {
                "session_date_et": day,
                "account_name": ACCOUNT_GATE,
                "ticker": "NVDA",
                "status": "open",
                "filled": True,
                "fill_ts": "2026-12-15T15:00:00-05:00",
                "exit_ts": None,
            },
        )
        upsert_session_log(
            conn,
            {
                "session_date_et": "2026-12-14",
                "account_name": ACCOUNT_ALL,
                "ticker": "IBM",
                "status": "complete",
                "filled": True,
                "fill_ts": "2026-12-14T15:00:00-05:00",
                "exit_ts": "2026-12-14T15:30:00-05:00",
            },
        )
        conn.execute(
            "INSERT INTO queue_items (ticker, state) VALUES ('AMD', 'watching')"
        )
        conn.execute(
            "INSERT INTO queue_items (ticker, state) VALUES ('INTC', 'closed')"
        )
        conn.execute(
            """
            INSERT INTO trade_journal (ticker, side, shares, price, executed_at)
            VALUES ('F', 'BUY', 1, 10, '2026-12-15T15:00:00+00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO trade_proposals (
              proposal_uuid, strategy_version, model_version, created_at,
              session_date_et, ticker, opportunity_score, factor_scores_json,
              plan_json, risk_verdict, risk_checks_json, status
            ) VALUES (
              'u1', 't', 't', '2026-12-15T15:00:00+00:00', ?, 'TSLA',
              70, '{}', '{}', 'pass', '[]', 'proposed'
            )
            """,
            (day,),
        )
        symbols = quote_refresh_symbols(conn, session_date=day)
    finally:
        conn.close()

    assert symbols[0] == "SPY"
    assert "DIA" in symbols and "QQQ" in symbols
    assert "NVDA" in symbols
    assert "F" in symbols
    assert "TSLA" in symbols
    assert "AMD" in symbols
    assert "R0" in symbols
    assert "R9" in symbols
    assert "R10" not in symbols
    assert "IBM" not in symbols
    assert "INTC" not in symbols
    assert len(symbols) < MAX_SYMBOLS_PER_RUN


def test_symbol_list_stays_under_the_finnhub_cap(tmp_path: Path) -> None:
    db = tmp_path / "ia.db"
    init_db(db)
    conn = connect(db)
    try:
        for index in range(40):
            conn.execute(
                "INSERT INTO queue_items (ticker, state) VALUES (?, 'watching')",
                (f"Z{index:02d}",),
            )
        symbols = quote_refresh_symbols(conn, session_date="2026-12-15")
    finally:
        conn.close()
    assert symbols[0] == "SPY"
    assert len(symbols) == MAX_SYMBOLS_PER_RUN
    assert "Z00" in symbols
    assert "Z20" in symbols
    assert "Z21" not in symbols


def test_connect_lock_logs_one_line_and_exits_0(capsys: pytest.CaptureFixture[str]) -> None:
    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    code = execute_quote_refresh(
        now=_et(2026, 12, 15, 10, 0),
        settings=_Settings(),
        connect_fn=locked,
        client_factory=lambda _settings: (_ for _ in ()).throw(AssertionError("no fetch")),
    )
    assert code == 0
    out = capsys.readouterr().out
    assert out.count(BUSY_LINE) == 1
    assert "Traceback" not in out


def test_locked_database_logs_one_line_and_exits_0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "ia.db"
    init_db(db)
    locker = sqlite3.connect(db)
    locker.execute("BEGIN EXCLUSIVE")
    client = _Client()
    try:
        code = execute_quote_refresh(
            now=_et(2026, 12, 15, 10, 0),
            db_path=db,
            settings=_Settings(),
            timeout=0.2,
            client_factory=lambda _settings: client,
        )
    finally:
        locker.rollback()
        locker.close()
    assert code == 0
    assert client.symbols == []
    out = capsys.readouterr().out
    assert out.count(BUSY_LINE) == 1
    assert "Traceback" not in out
    check = sqlite3.connect(db)
    try:
        assert check.execute("SELECT COUNT(*) FROM quotes").fetchone()[0] == 0
    finally:
        check.close()


def test_non_lock_database_error_still_raises() -> None:
    def boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("no such table: quotes")

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        execute_quote_refresh(
            now=_et(2026, 12, 15, 10, 0),
            settings=_Settings(),
            connect_fn=boom,
        )


def test_missing_api_key_exits_before_the_database() -> None:
    class _Empty:
        finnhub_api_key = ""

    def connect_fn(*_args, **_kwargs):
        raise AssertionError("database should stay closed")

    code = execute_quote_refresh(
        now=_et(2026, 12, 15, 10, 0),
        settings=_Empty(),
        connect_fn=connect_fn,
    )
    assert code == 2


def test_quotes_agent_check_is_informational() -> None:
    assert QUOTES_LABEL == "com.investment-agent.quotes15m"
    absent = quotes_agent_check(False)
    assert absent["ok"] is True
    assert absent["informational"] is True
    assert "not installed" in absent["detail"]
    assert quotes_agent_check(True)["detail"] == "loaded"
    assert quotes_agent_check(None)["detail"] == "skipped (not macOS)"


def test_missing_quotes_agent_does_not_fail_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import platform

    db = tmp_path / "ia.db"
    init_db(db)
    conn = connect(db)
    monkeypatch.setattr(platform, "system", lambda: "Darwin")

    def loaded(label: str) -> bool:
        return label != QUOTES_LABEL

    monkeypatch.setattr(
        "investment_agent.execution.health_check._launchctl_loaded",
        loaded,
    )
    try:
        result = run_health_check(conn, send_notify=False)
    finally:
        conn.close()
    quotes = next(item for item in result["checks"] if item["name"] == "quotes_15m")
    assert quotes["ok"] is True
    assert quotes["informational"] is True
    assert "quotes_15m" not in result["failed"]
