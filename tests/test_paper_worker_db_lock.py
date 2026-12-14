"""Paper worker: a locked database skips one tick and the next tick retries."""

from __future__ import annotations

import importlib.util
import inspect
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _load_worker():
    path = ROOT / "scripts" / "run_paper_worker.py"
    spec = importlib.util.spec_from_file_location("run_paper_worker_db_lock", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


WORKER = _load_worker()


def _ok() -> dict:
    return {
        "ok": True,
        "session_date_et": "2026-12-14",
        "signal": {},
        "balances": {},
    }


def _conn(tmp_path: Path, timeout: float = 10.0) -> sqlite3.Connection:
    db = tmp_path / "paper.db"
    WORKER.init_db(db)
    return WORKER.connect(db, timeout=timeout)


def _silence(monkeypatch: pytest.MonkeyPatch, tick) -> None:
    monkeypatch.setattr(WORKER, "_pull_ia_results_quietly", lambda conn: None)
    monkeypatch.setattr(WORKER, "run_paper_tick", tick)


def _loop(conn: sqlite3.Connection, **overrides) -> None:
    kwargs = dict(
        once=False,
        loop=True,
        interval=60,
        session_date_et="2026-12-14",
        starting_cash=15_000.0,
        force_complete=False,
        use_minute_bars=False,
        json_out=False,
        max_cycles=1,
    )
    kwargs.update(overrides)
    WORKER.run_paper_worker_loop(conn, **kwargs)


def test_tick_lines_flush_plain_and_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """launchd block-buffers stdout. Each tick print must flush."""
    seen: list[object] = []

    def capture(*_args: object, **kwargs: object) -> None:
        seen.append(kwargs.get("flush"))

    monkeypatch.setattr("builtins.print", capture)
    WORKER._print_tick(_ok(), json_out=False)
    WORKER._print_tick(_ok(), json_out=True)
    assert seen == [True, True]


def test_worker_busy_timeout_is_10s_and_shared_default_stays_60s(tmp_path: Path) -> None:
    assert WORKER.PAPER_WORKER_BUSY_TIMEOUT_SEC == 10.0
    assert "timeout=PAPER_WORKER_BUSY_TIMEOUT_SEC" in inspect.getsource(WORKER.main)
    shared = _conn(tmp_path, timeout=60.0)
    try:
        assert shared.execute("PRAGMA busy_timeout").fetchone()[0] == 60_000
    finally:
        shared.close()
    worker = _conn(tmp_path, timeout=WORKER.PAPER_WORKER_BUSY_TIMEOUT_SEC)
    try:
        assert worker.execute("PRAGMA busy_timeout").fetchone()[0] == 10_000
    finally:
        worker.close()


def test_locked_tick_logs_one_line_and_the_loop_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lock mid-tick rolls back. The next cycle writes, and nothing else raises."""
    state = {"n": 0}

    def tick(conn: sqlite3.Connection, **_kwargs) -> dict:
        state["n"] += 1
        conn.execute("CREATE TABLE IF NOT EXISTS probe (n INTEGER)")
        conn.execute("INSERT INTO probe (n) VALUES (?)", (state["n"],))
        if state["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return _ok()

    _silence(monkeypatch, tick)
    conn = _conn(tmp_path)
    sleeps: list[float] = []
    try:
        _loop(conn, sleep=sleeps.append, max_cycles=2)
        out = capsys.readouterr()
        assert out.out.count(WORKER.DB_BUSY_SKIP_LINE) == 1
        assert "Traceback" not in out.out
        assert "Traceback" not in out.err
        assert sleeps == [60]
        rows = [row[0] for row in conn.execute("SELECT n FROM probe ORDER BY n")]
        assert rows == [2]
    finally:
        conn.close()


def test_real_sqlite_lock_skips_then_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def tick(conn: sqlite3.Connection, **_kwargs) -> dict:
        conn.execute("CREATE TABLE IF NOT EXISTS probe (n INTEGER)")
        conn.execute("INSERT INTO probe (n) VALUES (1)")
        return _ok()

    _silence(monkeypatch, tick)
    conn = _conn(tmp_path, timeout=0.2)
    locker = sqlite3.connect(tmp_path / "paper.db")
    locker.execute("BEGIN EXCLUSIVE")

    def release(_seconds: float) -> None:
        locker.rollback()

    try:
        _loop(conn, sleep=release, max_cycles=2)
        out = capsys.readouterr()
        assert out.out.count(WORKER.DB_BUSY_SKIP_LINE) == 1
        assert "Traceback" not in out.out
        assert "Traceback" not in out.err
        assert conn.execute("SELECT COUNT(*) FROM probe").fetchone()[0] == 1
    finally:
        locker.close()
        conn.close()


def test_busy_message_and_commit_failure_do_not_keep_partial_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """'database is busy' on commit rolls back the insert. The next tick keeps it."""

    class _CommitLocks:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner
            self.lock_commit = True

        def execute(self, *args, **kwargs):
            return self._inner.execute(*args, **kwargs)

        def commit(self) -> None:
            if self.lock_commit:
                raise sqlite3.OperationalError("database is busy")
            self._inner.commit()

        def rollback(self) -> None:
            self._inner.rollback()

        def close(self) -> None:
            self._inner.close()

    def tick(conn: sqlite3.Connection, **_kwargs) -> dict:
        conn.execute("CREATE TABLE IF NOT EXISTS probe (n INTEGER)")
        conn.execute("INSERT INTO probe (n) VALUES (1)")
        return _ok()

    _silence(monkeypatch, tick)
    wrapped = _CommitLocks(_conn(tmp_path))
    try:
        _loop(wrapped, max_cycles=1)
        out = capsys.readouterr()
        assert out.out.count(WORKER.DB_BUSY_SKIP_LINE) == 1
        assert "Traceback" not in out.out
        assert "Traceback" not in out.err
        assert wrapped.execute("SELECT COUNT(*) FROM probe").fetchone()[0] == 0
        wrapped.lock_commit = False
        _loop(wrapped, max_cycles=1)
        assert wrapped.execute("SELECT COUNT(*) FROM probe").fetchone()[0] == 1
    finally:
        wrapped.close()


def test_committed_row_survives_a_later_locked_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state = {"n": 0}

    def tick(conn: sqlite3.Connection, **_kwargs) -> dict:
        state["n"] += 1
        conn.execute("CREATE TABLE IF NOT EXISTS probe (n INTEGER)")
        conn.execute("INSERT INTO probe (n) VALUES (?)", (state["n"],))
        if state["n"] == 2:
            raise sqlite3.OperationalError("SQLITE_BUSY")
        return _ok()

    _silence(monkeypatch, tick)
    conn = _conn(tmp_path)
    try:
        _loop(conn, sleep=lambda _seconds: None, max_cycles=3)
        rows = [row[0] for row in conn.execute("SELECT n FROM probe ORDER BY n")]
        assert rows == [1, 3]
        assert capsys.readouterr().out.count(WORKER.DB_BUSY_SKIP_LINE) == 1
    finally:
        conn.close()


def test_other_operational_error_still_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def tick(conn: sqlite3.Connection, **_kwargs) -> dict:
        raise sqlite3.OperationalError("no such table: paper_accounts")

    _silence(monkeypatch, tick)
    conn = _conn(tmp_path)
    try:
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            _loop(conn, max_cycles=2)
        assert WORKER.DB_BUSY_SKIP_LINE not in capsys.readouterr().out
    finally:
        conn.close()


def test_other_exception_still_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def tick(conn: sqlite3.Connection, **_kwargs) -> dict:
        raise RuntimeError("score blew up")

    _silence(monkeypatch, tick)
    conn = _conn(tmp_path)
    try:
        with pytest.raises(RuntimeError, match="score blew up"):
            _loop(conn)
        assert WORKER.DB_BUSY_SKIP_LINE not in capsys.readouterr().out
    finally:
        conn.close()
