"""Read-only Robinhood account snapshot: validation, idempotency, stale, empty, masking."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from investment_agent.broker.client import StubBrokerClient, fixture_paper_snapshot
from investment_agent.broker import ia_snapshot as ia_snapshot_mod
from investment_agent.broker.ia_snapshot import (
    EMPTY_MESSAGE,
    SnapshotRejected,
    in_market_hours,
    load_account_snapshot,
    pull_and_load_ia_results,
    robinhood_mirror,
    snapshot_is_stale,
    validate_snapshot,
)
from investment_agent.broker.sync import sync_account_snapshot
from investment_agent.broker.sync import sync_from_client
from investment_agent.dashboard.app import app
from investment_agent.db import connect, init_db

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
FIXTURE = ROOT / "tests" / "fixtures" / "account_snapshot_example.json"


def _et(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=ET)


def _load_example() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class StaleLogicTests(unittest.TestCase):
    def test_market_hours_boundary(self) -> None:
        self.assertTrue(in_market_hours(_et(2026, 12, 15, 9, 30)))
        self.assertTrue(in_market_hours(_et(2026, 12, 15, 15, 59)))
        self.assertFalse(in_market_hours(_et(2026, 12, 15, 9, 29)))
        self.assertFalse(in_market_hours(_et(2026, 12, 15, 16, 0)))
        self.assertFalse(in_market_hours(_et(2026, 12, 12, 11, 0)))
        self.assertFalse(in_market_hours(_et(2026, 12, 25, 11, 0)))

    def test_stale_during_market_hours_and_off_hours(self) -> None:
        as_of = _et(2026, 12, 15, 10, 0)
        self.assertFalse(snapshot_is_stale(as_of, as_of + timedelta(minutes=10)))
        self.assertFalse(snapshot_is_stale(as_of, as_of + timedelta(minutes=9)))
        self.assertTrue(snapshot_is_stale(as_of, as_of + timedelta(minutes=10, seconds=1)))

        weekend = _et(2026, 12, 12, 11, 0)
        self.assertFalse(snapshot_is_stale(weekend - timedelta(hours=2), weekend))
        self.assertTrue(snapshot_is_stale(weekend - timedelta(hours=2, seconds=1), weekend))
        self.assertFalse(snapshot_is_stale(weekend - timedelta(minutes=11), weekend))

        holiday = _et(2026, 12, 25, 11, 0)
        self.assertFalse(in_market_hours(holiday))
        self.assertFalse(snapshot_is_stale(holiday - timedelta(minutes=30), holiday))
        self.assertTrue(snapshot_is_stale(holiday - timedelta(hours=3), holiday))

        after_close = _et(2026, 12, 15, 16, 30)
        self.assertFalse(snapshot_is_stale(after_close - timedelta(minutes=20), after_close))
        self.assertTrue(snapshot_is_stale(after_close - timedelta(hours=3), after_close))


class SnapshotLoadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "t.db"
        init_db(self.db)
        self.conn = connect(self.db)
        self.directory = Path(self.tmp.name) / "ia-results"
        self.directory.mkdir()
        self.snapshot_path = self.directory / "account_snapshot.json"

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _write(self, payload: dict) -> None:
        self.snapshot_path.write_text(json.dumps(payload), encoding="utf-8")

    def test_example_fixture_is_labeled_and_loads(self) -> None:
        raw = FIXTURE.read_text(encoding="utf-8")
        self.assertIn("example data", raw)
        payload = _load_example()
        self.assertTrue(payload["example"])
        self.assertEqual(payload["label"], "example data")
        self._write(payload)
        result = load_account_snapshot(self.conn, directory=self.directory)
        self.conn.commit()
        self.assertTrue(result["ok"])
        self.assertFalse(result["idempotent"])
        self.assertEqual(result["accounts"], 2)

        mirror = robinhood_mirror(
            self.conn,
            now=_et(2026, 12, 15, 10, 30),
        )
        self.assertFalse(mirror["empty"])
        self.assertTrue(mirror["example"])
        self.assertEqual(mirror["example_label"], "example data")
        self.assertTrue(mirror["header"].startswith("Robinhood as of "))
        self.assertIn("Dec 11, 2026", mirror["header"])
        self.assertIn("10:15 AM ET", mirror["header"])
        self.assertTrue(mirror["stale"])
        self.assertIn("10 minutes", mirror["stale_message"])
        self.assertEqual(mirror["accounts"][0]["external_account_id"], "agentic")
        self.assertTrue(mirror["accounts"][0]["is_agentic"])
        self.assertEqual(mirror["accounts"][0]["account_last4"], "4821")
        self.assertEqual(mirror["accounts"][1]["external_account_id"], "default")
        self.assertTrue(mirror["accounts"][1]["read_only"])
        self.assertTrue(mirror["accounts"][1]["is_default"])
        agentic = mirror["accounts"][0]
        self.assertEqual(agentic["balances"]["settled_cash"], 8600.20)
        self.assertEqual(agentic["balances"]["unsettled_cash"], 1510.00)
        self.assertEqual(agentic["positions"][0]["symbol"], "AAPL")
        self.assertEqual(agentic["positions"][0]["last_price"], 256.50)
        self.assertEqual(agentic["positions"][0]["day_return_pct"], 1.71)
        self.assertEqual(agentic["orders"][0]["order_id"], "ex-ord-1002")
        self.assertEqual(len(agentic["value_history"]), 4)
        stored_ids = {
            row["external_account_id"]
            for row in self.conn.execute("SELECT external_account_id FROM broker_accounts")
        }
        self.assertEqual(stored_ids, {"agentic", "default"})
        for row in self.conn.execute("SELECT account_last4 FROM broker_accounts"):
            self.assertEqual(len(row["account_last4"]), 4)

    def test_idempotent_on_as_of(self) -> None:
        self._write(_load_example())
        load_account_snapshot(self.conn, directory=self.directory)
        again = load_account_snapshot(self.conn, directory=self.directory)
        self.conn.commit()
        self.assertTrue(again["ok"])
        self.assertTrue(again["idempotent"])
        self.assertEqual(self._count("broker_balances"), 2)
        self.assertEqual(self._count("broker_positions"), 2)
        self.assertEqual(self._count("broker_orders"), 2)
        self.assertEqual(self._count("broker_value_history"), 6)

    def test_orders_sort_newest_first_even_when_file_is_reversed(self) -> None:
        payload = _load_example()
        payload["accounts"][0]["orders"].reverse()
        self._write(payload)
        load_account_snapshot(self.conn, directory=self.directory)
        self.conn.commit()
        orders = robinhood_mirror(self.conn)["accounts"][0]["orders"]
        self.assertEqual([item["order_id"] for item in orders], ["ex-ord-1002", "ex-ord-1001"])

    def test_missing_and_invalid_file_do_not_raise(self) -> None:
        missing = load_account_snapshot(self.conn, directory=self.directory)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["reason"], "missing")
        self.assertEqual(self._count("broker_balances"), 0)

        self.snapshot_path.write_text("{", encoding="utf-8")
        invalid = load_account_snapshot(self.conn, directory=self.directory)
        self.assertFalse(invalid["ok"])
        self.assertEqual(invalid["reason"], "invalid")
        self.assertEqual(self._count("broker_balances"), 0)

        mirror = robinhood_mirror(self.conn)
        self.assertTrue(mirror["empty"])
        self.assertEqual(mirror["message"], EMPTY_MESSAGE)

    def test_masking_rejects_account_numbers_longer_than_four_digits(self) -> None:
        long_last4 = _load_example()
        long_last4["accounts"][0]["account_last4"] = "123456789"
        with self.assertRaises(SnapshotRejected):
            validate_snapshot(long_last4)

        extra = _load_example()
        extra["accounts"][1]["account_number"] = "555001234"
        with self.assertRaises(SnapshotRejected):
            validate_snapshot(extra)

        nickname = _load_example()
        nickname["accounts"][0]["nickname"] = "123456789"
        with self.assertRaises(SnapshotRejected):
            validate_snapshot(nickname)

        self._write(long_last4)
        refused = load_account_snapshot(self.conn, directory=self.directory)
        self.conn.commit()
        self.assertFalse(refused["ok"])
        self.assertNotIn("123456789", refused["warning"])
        self.assertEqual(self._count("broker_accounts"), 0)

        numeric_order = _load_example()
        numeric_order["accounts"][0]["orders"][0]["order_id"] = "99887766"
        self._write(numeric_order)
        allowed = load_account_snapshot(self.conn, directory=self.directory)
        self.assertTrue(allowed["ok"], allowed)

    def test_personal_data_is_refused(self) -> None:
        payload = _load_example()
        payload["accounts"][0]["ssn"] = "000-00-0000"
        with self.assertRaises(SnapshotRejected):
            validate_snapshot(payload)

    def test_paper_fixture_is_not_the_robinhood_mirror(self) -> None:
        sync_from_client(self.conn, StubBrokerClient(fixture_paper_snapshot()))
        self.conn.commit()
        mirror = robinhood_mirror(self.conn)
        self.assertTrue(mirror["empty"])
        self.assertEqual(mirror["message"], EMPTY_MESSAGE)

    def test_off_hours_mirror_uses_the_two_hour_rule(self) -> None:
        self._write(_load_example())
        load_account_snapshot(self.conn, directory=self.directory)
        self.conn.commit()
        during_session = robinhood_mirror(self.conn, now=_et(2026, 12, 11, 10, 20))
        self.assertFalse(during_session["stale"])
        after_close = robinhood_mirror(self.conn, now=_et(2026, 12, 11, 18, 0))
        self.assertFalse(in_market_hours(_et(2026, 12, 11, 18, 0)))
        self.assertTrue(after_close["stale"])
        self.assertIn("2 hours", after_close["stale_message"])

    def _count(self, table: str) -> int:
        return int(self.conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])


class SnapshotApiTests(unittest.TestCase):
    def test_empty_state_and_loaded_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            init_db(db_path)
            directory = Path(tmp) / "ia-results"
            directory.mkdir()

            def fake_connect(path=None):
                conn = sqlite3.connect(db_path)
                conn.row_factory = sqlite3.Row
                return conn

            with patch("investment_agent.dashboard.app.connect", fake_connect):
                with patch("investment_agent.dashboard.app.init_db", lambda: db_path):
                    client = TestClient(app)
                    empty = client.get("/api/broker/robinhood")
                    self.assertEqual(empty.status_code, 200)
                    body = empty.json()
                    self.assertTrue(body["empty"])
                    self.assertEqual(body["message"], EMPTY_MESSAGE)
                    html = client.get("/").text
                    self.assertIn("Awaiting first Robinhood snapshot", html)
                    self.assertIn('id="rh-mirror"', html)
                    self.assertIn('id="acct-paper-equity"', html)
                    self.assertIn('id="view-plan"', html)

            conn = connect(db_path)
            try:
                (directory / "account_snapshot.json").write_text(
                    FIXTURE.read_text(encoding="utf-8"),
                    encoding="utf-8",
                )
                loaded = load_account_snapshot(conn, directory=directory)
                self.assertTrue(loaded["ok"])
                conn.commit()
            finally:
                conn.close()

            with patch("investment_agent.dashboard.app.connect", fake_connect):
                with patch("investment_agent.dashboard.app.init_db", lambda: db_path):
                    client = TestClient(app)
                    filled = client.get("/api/broker/robinhood")
                    self.assertEqual(filled.status_code, 200)
                    data = filled.json()
                    self.assertFalse(data["empty"])
                    self.assertTrue(data["example"])
                    self.assertEqual(data["example_label"], "example data")
                    self.assertEqual(data["selected_id"], "agentic")
                    self.assertTrue(data["header"].startswith("Robinhood as of "))


_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_TOKEN = "ghp_SUPERSECRETTOKENVALUE"
_ACCOUNT = "555001234567"


def _git(directory: Path, *args: str) -> None:
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "snapshot-test"
    env["GIT_AUTHOR_EMAIL"] = "snapshot-test@example.com"
    env["GIT_COMMITTER_NAME"] = "snapshot-test"
    env["GIT_COMMITTER_EMAIL"] = "snapshot-test@example.com"
    proc = subprocess.run(
        ["git", "-C", str(directory), *args],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {args[0]} failed: {proc.stderr}")


class SnapshotFailureLoggingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "t.db"
        init_db(self.db)
        self.conn = connect(self.db)
        self.directory = Path(self.tmp.name) / "ia-results"
        self.directory.mkdir()
        self.snapshot_path = self.directory / "account_snapshot.json"
        self.snapshot_path.write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
        ia_snapshot_mod._LOADED_SNAPSHOTS.clear()

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()
        ia_snapshot_mod._LOADED_SNAPSHOTS.clear()

    def test_locked_and_busy_errors_are_a_quiet_retry(self) -> None:
        for message in ("database is locked", "database is busy", "SQLITE_BUSY"):
            with self.subTest(message=message):
                ia_snapshot_mod._LOADED_SNAPSHOTS.clear()

                def boom(_conn, _validated, message=message):
                    raise sqlite3.OperationalError(message)

                with patch("investment_agent.broker.ia_snapshot._apply_snapshot", boom):
                    with self.assertNoLogs("investment_agent.broker.ia_snapshot", level="WARNING"):
                        result = load_account_snapshot(self.conn, directory=self.directory)
                self.assertFalse(result["ok"])
                self.assertEqual(result["reason"], "busy")
                self.assertTrue(result["retry"])
                self.assertIsNone(result["warning"])
                self.conn.rollback()

    def test_real_sqlite_lock_is_a_quiet_retry(self) -> None:
        self.conn.commit()
        self.conn.execute("PRAGMA busy_timeout = 0")
        locker = sqlite3.connect(self.db, timeout=0.1)
        locker.execute("BEGIN EXCLUSIVE")
        try:
            with self.assertNoLogs("investment_agent.broker.ia_snapshot", level="WARNING"):
                result = load_account_snapshot(self.conn, directory=self.directory)
            self.assertEqual(result["reason"], "busy")
            self.assertTrue(result["retry"])
            self.assertIsNone(result["warning"])
        finally:
            locker.rollback()
            locker.close()
            self.conn.rollback()

    def test_non_lock_error_logs_a_timestamped_sanitized_message(self) -> None:
        detail = f"sync failed token={_TOKEN} bearer {_TOKEN} account {_ACCOUNT}"

        def boom(_conn, _validated):
            raise RuntimeError(detail)

        with patch("investment_agent.broker.ia_snapshot._apply_snapshot", boom):
            with self.assertLogs("investment_agent.broker.ia_snapshot", level="WARNING") as captured:
                result = load_account_snapshot(self.conn, directory=self.directory)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "invalid")
        message = result["warning"]
        self.assertIsInstance(message, str)
        self.assertRegex(message, _STAMP)
        self.assertIn("RuntimeError", message)
        self.assertIn("account snapshot load failed", message)
        self.assertNotEqual(message, "account snapshot load failed (RuntimeError)")
        self.assertNotEqual(message, "RuntimeError")
        self.assertNotIn(_TOKEN, message)
        self.assertNotIn(_ACCOUNT, message)
        self.assertIn("***4567", message)
        self.assertIn("[redacted]", message)
        logged = "\n".join(captured.output)
        self.assertIn(message, logged)
        self.assertNotIn(_TOKEN, logged)
        self.assertNotIn(_ACCOUNT, logged)
        for record in captured.records:
            self.assertNotEqual(record.getMessage(), "account snapshot load failed (RuntimeError)")
            self.assertRegex(record.getMessage(), _STAMP)

    def test_non_lock_operational_error_is_logged(self) -> None:
        def boom(_conn, _validated):
            raise sqlite3.OperationalError("no such table: broker_accounts")

        with patch("investment_agent.broker.ia_snapshot._apply_snapshot", boom):
            with self.assertLogs("investment_agent.broker.ia_snapshot", level="WARNING") as captured:
                result = load_account_snapshot(self.conn, directory=self.directory)
        self.assertFalse(result["ok"])
        self.assertNotEqual(result["reason"], "busy")
        message = result["warning"]
        self.assertRegex(message, _STAMP)
        self.assertIn("OperationalError", message)
        self.assertIn("no such table: broker_accounts", message)
        self.assertNotEqual(message, "account snapshot load failed (OperationalError)")
        self.assertIn(message, "\n".join(captured.output))

    def test_unchanged_head_and_snapshot_skip_reload_and_changes_load(self) -> None:
        init = subprocess.run(
            ["git", "init", "-b", "main", str(self.directory)],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(init.returncode, 0, init.stderr)
        _git(self.directory, "add", "account_snapshot.json")
        _git(self.directory, "commit", "-m", "snapshot")

        calls = {"n": 0}
        pulls = {"n": 0}

        def spy(conn, snapshot, **kwargs):
            calls["n"] += 1
            return sync_account_snapshot(conn, snapshot, **kwargs)

        def fake_pull(directory=None):
            pulls["n"] += 1
            return {"ok": True, "warning": None}

        with patch("investment_agent.broker.ia_snapshot.sync_account_snapshot", spy):
            with patch("investment_agent.broker.ia_snapshot.pull_ia_results", fake_pull):
                first = pull_and_load_ia_results(self.conn, directory=self.directory)
                self.conn.commit()
                self.assertTrue(first["ok"], first)
                self.assertFalse(first.get("unchanged"))
                self.assertEqual(calls["n"], 2)
                self.assertEqual(pulls["n"], 1)
                mirror = robinhood_mirror(self.conn)
                self.assertEqual(mirror["accounts"][0]["balances"]["equity"], 15240.55)

                second = pull_and_load_ia_results(self.conn, directory=self.directory)
                self.assertTrue(second["ok"], second)
                self.assertTrue(second["unchanged"])
                self.assertTrue(second["skipped_reload"])
                self.assertEqual(calls["n"], 2)
                self.assertEqual(pulls["n"], 2)

                _git(self.directory, "commit", "--allow-empty", "-m", "new head")
                third = pull_and_load_ia_results(self.conn, directory=self.directory)
                self.conn.commit()
                self.assertTrue(third["ok"], third)
                self.assertFalse(third.get("unchanged"))
                self.assertEqual(calls["n"], 4)

                payload = _load_example()
                payload["as_of"] = "2026-12-16T18:00:00Z"
                payload["accounts"][0]["balances"]["equity"] = 16000.0
                payload["accounts"][0]["balances"]["portfolio_value"] = 16000.0
                self.snapshot_path.write_text(json.dumps(payload), encoding="utf-8")
                fourth = pull_and_load_ia_results(self.conn, directory=self.directory)
                self.conn.commit()
                self.assertTrue(fourth["ok"], fourth)
                self.assertFalse(fourth.get("unchanged"))
                self.assertEqual(calls["n"], 6)
                refreshed = robinhood_mirror(self.conn)
                self.assertEqual(refreshed["accounts"][0]["balances"]["equity"], 16000.0)
                self.assertEqual(refreshed["as_of"], "2026-12-16T18:00:00Z")

                fifth = pull_and_load_ia_results(self.conn, directory=self.directory)
                self.assertTrue(fifth["unchanged"])
                self.assertEqual(calls["n"], 6)


class PullScriptTests(unittest.TestCase):
    def test_script_syntax_and_worker_hook(self) -> None:
        script = ROOT / "scripts" / "pull_ia_results.sh"
        proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = script.read_text(encoding="utf-8")
        self.assertIn("git pull --ff-only", text)
        self.assertIn("git@github.com:beachbobby45/ia-results.git", text)
        worker = (ROOT / "scripts" / "run_paper_worker.py").read_text(encoding="utf-8")
        self.assertIn("pull_and_load_ia_results", worker)
        self.assertIn("--interval", worker)
        self.assertIn("60", worker)


if __name__ == "__main__":
    unittest.main()
