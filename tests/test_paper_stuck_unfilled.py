"""Unfilled in_progress rows close after the entry deadline without moving cash."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import connect, init_db
from investment_agent.execution import paper_runner
from investment_agent.execution.paper_ledger import (
    ACCOUNT_ALL,
    ACCOUNT_GATE,
    ensure_paper_accounts,
    get_session_log,
    upsert_session_log,
)
from investment_agent.execution.paper_runner import run_paper_tick
from investment_agent.execution.paper_shadow import (
    ensure_shadow_schema,
    ledger_fingerprint,
    record_shadow_session,
)

ET = ZoneInfo("America/New_York")


def _bar(day: str, *, low: float, high: float, offset: str = "-04:00") -> dict:
    mid = (low + high) / 2
    return {
        "ts": f"{day}T10:00:00{offset}",
        "open": mid,
        "high": high,
        "low": low,
        "close": mid,
    }


def _shadow(conn, day: str, rank: int) -> dict | None:
    row = conn.execute(
        """
        SELECT * FROM paper_shadow_ranks
        WHERE session_date_et = ? AND rank = ?
        """,
        (day, rank),
    ).fetchone()
    return dict(row) if row else None


class StuckUnfilledCloseoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = connect(init_db(Path(self.tmp.name) / "t.db"))
        ensure_paper_accounts(self.conn, starting_cash=15_000)
        ensure_shadow_schema(self.conn)
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _tick(
        self,
        day: str,
        when: datetime,
        *,
        signal: dict,
        bars_for,
    ) -> dict:
        with (
            patch.object(paper_runner, "is_kill_switch_active", return_value=False),
            patch.object(paper_runner, "datetime") as clock,
            patch.object(paper_runner, "_plan_signal", return_value=signal),
            patch.object(paper_runner, "_fetch_day_bars", side_effect=bars_for),
        ):
            clock.now.return_value = when
            return run_paper_tick(self.conn, session_date_et=day)

    def test_dropped_shadow_rank_finalizes_only_after_the_deadline(self) -> None:
        day = "2026-10-21"
        names = [
            {"rank": 1, "ticker": "AAA", "limit_buy": 99.5, "limit_sell": 101.0, "stop": 98.75},
            {"rank": 2, "ticker": "SPXC", "limit_buy": 50.0, "limit_sell": 50.75, "stop": 49.62},
            {"rank": 3, "ticker": "ZBRA", "limit_buy": 20.0, "limit_sell": 20.3, "stop": 19.85},
        ]
        # Price never trades down to any limit.
        bars = [_bar(day, low=120.0, high=121.0)]

        def bars_for(ticker: str, session_date: str, lookback_days: int = 10) -> list:
            return bars

        def signal(selection: list[dict]) -> dict:
            top = selection[0]
            return {
                "ok": True,
                "session_date_et": day,
                "ticker": top["ticker"],
                "limit_buy": top["limit_buy"],
                "limit_sell": top["limit_sell"],
                "stop": top["stop"],
                "shares": 10,
                "deploy": 1000.0,
                "allow_trade": True,
                "ma_score": 70,
                "selection": {"scored": selection},
            }

        before = ledger_fingerprint(self.conn)
        self._tick(
            day,
            datetime(2026, 10, 21, 10, 15, tzinfo=ET),
            signal=signal(names),
            bars_for=bars_for,
        )
        self.assertEqual(_shadow(self.conn, day, 2)["status"], "in_progress")
        self.assertEqual(_shadow(self.conn, day, 3)["status"], "in_progress")
        self.assertFalse(_shadow(self.conn, day, 2)["filled"])

        kept = [names[0]]
        self._tick(
            day,
            datetime(2026, 10, 21, 11, 0, tzinfo=ET),
            signal=signal(kept),
            bars_for=bars_for,
        )
        self.assertEqual(_shadow(self.conn, day, 2)["status"], "in_progress")
        self.assertEqual(_shadow(self.conn, day, 2)["ticker"], "SPXC")
        self.assertEqual(_shadow(self.conn, day, 3)["status"], "in_progress")

        # 12:30 ET is still inside the entry window.
        self._tick(
            day,
            datetime(2026, 10, 21, 12, 30, tzinfo=ET),
            signal=signal(kept),
            bars_for=bars_for,
        )
        self.assertEqual(_shadow(self.conn, day, 2)["status"], "in_progress")
        self.assertEqual(_shadow(self.conn, day, 3)["status"], "in_progress")

        # An open fill that dropped out of the selection must stay untouched.
        self.conn.execute(
            """
            UPDATE paper_shadow_ranks
            SET filled = 1, status = 'in_progress', scenario = 'open_waiting_exit',
                net_pnl = NULL, detail = 'Filled; waiting for target/stop/EOD'
            WHERE session_date_et = ? AND rank = 2
            """,
            (day,),
        )
        filled_open = _shadow(self.conn, day, 2)

        self._tick(
            day,
            datetime(2026, 10, 21, 12, 31, tzinfo=ET),
            signal=signal(kept),
            bars_for=bars_for,
        )
        closed = _shadow(self.conn, day, 3)
        assert closed is not None
        self.assertEqual(closed["status"], "complete")
        self.assertEqual(closed["scenario"], "no_fill_by_1130")
        self.assertFalse(closed["filled"])
        self.assertEqual(closed["ticker"], "ZBRA")
        self.assertIn("Limit $20.00", closed["detail"])
        self.assertEqual(_shadow(self.conn, day, 2), filled_open)
        self.assertEqual(ledger_fingerprint(self.conn), before)
        stuck = self._tick(
            day,
            datetime(2026, 10, 21, 12, 45, tzinfo=ET),
            signal=signal(kept),
            bars_for=bars_for,
        )
        self.assertTrue(stuck["stuck_rows"]["shadow"]["capital_unchanged"])
        self.assertEqual(_shadow(self.conn, day, 3)["updated_at"], closed["updated_at"])
        self.assertEqual(ledger_fingerprint(self.conn), before)

    def test_all_signals_repropose_fail_finalizes_after_the_deadline(self) -> None:
        day = "2026-10-21"
        bars = [_bar(day, low=50.0, high=50.4)]
        live = {
            "ok": True,
            "session_date_et": day,
            "ticker": "PPC",
            "limit_buy": 40.0,
            "limit_sell": 40.6,
            "stop": 39.7,
            "shares": 20,
            "deploy": 800.0,
            "allow_trade": True,
            "ma_score": 62,
        }
        failed = {
            "ok": False,
            "error": "No top pick available to propose",
            "session_date_et": day,
        }

        def bars_for(ticker: str, session_date: str, lookback_days: int = 10) -> list:
            return bars

        before = ledger_fingerprint(self.conn)
        self._tick(
            day,
            datetime(2026, 10, 21, 10, 30, tzinfo=ET),
            signal=live,
            bars_for=bars_for,
        )
        armed = get_session_log(self.conn, day, ACCOUNT_ALL)
        assert armed is not None
        self.assertEqual(armed["status"], "in_progress")
        self.assertEqual(armed["ticker"], "PPC")
        self.assertFalse(armed["filled"])
        stored = json.loads(armed["payload_json"])
        self.assertEqual(stored["limit_buy"], 40.0)
        self.assertEqual(stored["limit_sell"], 40.6)
        self.assertEqual(stored["stop"], 39.7)

        self._tick(
            day,
            datetime(2026, 10, 21, 11, 15, tzinfo=ET),
            signal=failed,
            bars_for=bars_for,
        )
        still = get_session_log(self.conn, day, ACCOUNT_ALL)
        assert still is not None
        self.assertEqual(still["status"], "in_progress")
        self.assertEqual(still["ticker"], "PPC")

        self._tick(
            day,
            datetime(2026, 10, 21, 12, 45, tzinfo=ET),
            signal=failed,
            bars_for=bars_for,
        )
        closed = get_session_log(self.conn, day, ACCOUNT_ALL)
        assert closed is not None
        self.assertEqual(closed["status"], "complete")
        self.assertEqual(closed["scenario"], "no_fill_by_1130")
        self.assertFalse(closed["filled"])
        self.assertEqual(closed["ticker"], "PPC")
        self.assertIn("Limit $40.00", closed["detail"])
        self.assertEqual(closed["settled_cash_after"], armed["settled_cash_after"])
        self.assertEqual(closed["equity_after"], armed["equity_after"])
        self.assertEqual(ledger_fingerprint(self.conn), before)

    def test_past_day_sweep_finalizes_both_tables_and_leaves_today_open(self) -> None:
        # The Dec 14–15 rows that stayed in_progress after the session ended.
        levels = {"limit_buy": 100.0, "limit_sell": 101.5, "stop": 99.25}
        for day, rank, ticker in (
            ("2026-12-14", 2, "SPXC"),
            ("2026-12-14", 3, "ZBRA"),
            ("2026-12-15", 3, "JBS"),
        ):
            record_shadow_session(
                self.conn,
                session_date_et=day,
                names=[{"rank": rank, "ticker": ticker, **levels}],
                bars_for=lambda _ticker, d=day: [_bar(d, low=110.0, high=111.0, offset="-05:00")],
                as_of_et=datetime(int(day[:4]), int(day[5:7]), int(day[8:10]), 10, 30, tzinfo=ET),
            )
        self.assertEqual(_shadow(self.conn, "2026-12-14", 2)["status"], "in_progress")
        self.assertEqual(_shadow(self.conn, "2026-12-15", 3)["status"], "in_progress")

        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-12-14",
                "account_name": ACCOUNT_ALL,
                "ticker": "DXCM",
                "status": "in_progress",
                "scenario": "waiting_for_fill",
                "filled": False,
                "entry_price": 100.0,
                "shares": 10,
                "detail": "Limit not touched yet",
                "settled_cash_before": 15_000.0,
                "settled_cash_after": 15_000.0,
                "equity_after": 15_000.0,
                "payload_json": {"limit_buy": 100.0, "limit_sell": 101.5, "stop": 99.25},
            },
        )
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-12-15",
                "account_name": ACCOUNT_ALL,
                "ticker": "PPC",
                "status": "in_progress",
                "scenario": "waiting_for_bars",
                "filled": False,
                "entry_price": 40.0,
                "shares": 10,
                "detail": "No 5m bars yet",
                "settled_cash_before": 15_000.0,
                "settled_cash_after": 15_000.0,
                "equity_after": 15_000.0,
            },
        )
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-12-14",
                "account_name": ACCOUNT_GATE,
                "status": "waiting_signal",
                "scenario": "propose_failed",
                "filled": False,
                "detail": "Waiting for morning prep / top pick",
                "settled_cash_before": 15_000.0,
                "settled_cash_after": 15_000.0,
                "equity_after": 15_000.0,
            },
        )
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-12-15",
                "account_name": ACCOUNT_GATE,
                "ticker": "FOX",
                "status": "skipped_gate",
                "scenario": "gate_blocked",
                "filled": False,
                "detail": "allow_trade=false — gate_approved book skips",
                "settled_cash_before": 15_000.0,
                "settled_cash_after": 15_000.0,
                "equity_after": 15_000.0,
            },
        )
        gate_kept = dict(get_session_log(self.conn, "2026-12-15", ACCOUNT_GATE) or {})

        def bars_for(ticker: str, session_date: str, lookback_days: int = 10) -> list:
            if ticker == "ZBRA":
                return []
            if session_date[:10] in {"2026-12-14", "2026-12-15"}:
                return [_bar(session_date[:10], low=110.0, high=111.0, offset="-05:00")]
            return []

        before = ledger_fingerprint(self.conn)
        out = self._tick(
            "2026-12-16",
            datetime(2026, 12, 16, 10, 0, tzinfo=ET),
            signal={
                "ok": False,
                "error": "No top pick available to propose",
                "session_date_et": "2026-12-16",
            },
            bars_for=bars_for,
        )
        self.assertTrue(out["ok"])
        self.assertTrue(out["stuck_rows"]["shadow"]["capital_unchanged"])
        self.assertTrue(out["stuck_rows"]["sessions"]["capital_unchanged"])

        for day, rank, ticker in (
            ("2026-12-14", 2, "SPXC"),
            ("2026-12-14", 3, "ZBRA"),
            ("2026-12-15", 3, "JBS"),
        ):
            row = _shadow(self.conn, day, rank)
            assert row is not None
            self.assertEqual(row["status"], "complete", ticker)
            self.assertEqual(row["scenario"], "no_fill_by_1130")
            self.assertFalse(row["filled"])
            self.assertEqual(row["ticker"], ticker)
        self.assertIn("Limit $100.00", _shadow(self.conn, "2026-12-14", 2)["detail"])
        self.assertIn("No 5m bars", _shadow(self.conn, "2026-12-14", 3)["detail"])
        self.assertIn("Limit $100.00", _shadow(self.conn, "2026-12-15", 3)["detail"])

        dxcm = get_session_log(self.conn, "2026-12-14", ACCOUNT_ALL)
        ppc = get_session_log(self.conn, "2026-12-15", ACCOUNT_ALL)
        waiting = get_session_log(self.conn, "2026-12-14", ACCOUNT_GATE)
        assert dxcm is not None and ppc is not None and waiting is not None
        self.assertEqual(dxcm["status"], "complete")
        self.assertEqual(dxcm["scenario"], "no_fill_by_1130")
        self.assertFalse(dxcm["filled"])
        self.assertEqual(dxcm["ticker"], "DXCM")
        self.assertIn("Limit $100.00", dxcm["detail"])
        self.assertEqual(dxcm["settled_cash_after"], 15_000.0)
        self.assertEqual(ppc["status"], "complete")
        self.assertEqual(ppc["scenario"], "no_fill_by_1130")
        self.assertFalse(ppc["filled"])
        self.assertEqual(ppc["ticker"], "PPC")
        self.assertIn("Stored entry", ppc["detail"])
        self.assertEqual(waiting["status"], "complete")
        self.assertEqual(waiting["scenario"], "no_fill_by_1130")
        self.assertFalse(waiting["filled"])
        self.assertEqual(get_session_log(self.conn, "2026-12-15", ACCOUNT_GATE), gate_kept)

        # Today's entry window is still open, so this tick's own wait is not closed.
        today_gate = get_session_log(self.conn, "2026-12-16", ACCOUNT_GATE)
        assert today_gate is not None
        self.assertEqual(today_gate["status"], "waiting_signal")

        stamp = _shadow(self.conn, "2026-12-14", 2)["updated_at"]
        dxcm_stamp = dxcm["updated_at"]
        self._tick(
            "2026-12-16",
            datetime(2026, 12, 16, 10, 5, tzinfo=ET),
            signal={
                "ok": False,
                "error": "No top pick available to propose",
                "session_date_et": "2026-12-16",
            },
            bars_for=bars_for,
        )
        self.assertEqual(_shadow(self.conn, "2026-12-14", 2)["updated_at"], stamp)
        self.assertEqual(get_session_log(self.conn, "2026-12-14", ACCOUNT_ALL)["updated_at"], dxcm_stamp)
        self.assertEqual(ledger_fingerprint(self.conn), before)

    def test_filled_rows_and_capital_stay_put_even_if_resim_would_fill(self) -> None:
        day = "2026-12-14"
        payload = json.dumps(
            {"name": {"rank": 1, "ticker": "AAA", "limit_buy": 100.0, "limit_sell": 101.5, "stop": 99.25}}
        )
        created = "2026-12-14T16:05:00-05:00"
        self.conn.execute(
            """
            INSERT INTO paper_shadow_ranks (
              session_date_et, rank, ticker, status, scenario, filled, fill_ts, exit_ts,
              exit_reason, entry_price, exit_price, shares, deploy, net_pnl, detail,
              payload_json, created_at, updated_at
            ) VALUES (?, 1, 'AAA', 'complete', 'exit_target', 1, ?, ?, 'target',
                      100.0, 101.5, 10, 1000.0, 12.5, 'booked fill', ?, ?, ?)
            """,
            (day, created, created, payload, created, created),
        )
        self.conn.execute(
            """
            INSERT INTO paper_shadow_ranks (
              session_date_et, rank, ticker, status, scenario, filled, shares, deploy,
              entry_price, net_pnl, detail, payload_json, created_at, updated_at
            ) VALUES (?, 2, 'SPXC', 'in_progress', 'waiting_for_fill', 0, 10, 1000.0,
                      100.0, NULL, 'still working', ?, ?, ?)
            """,
            (
                day,
                json.dumps(
                    {
                        "name": {
                            "rank": 2,
                            "ticker": "SPXC",
                            "limit_buy": 100.0,
                            "limit_sell": 101.5,
                            "stop": 99.25,
                        }
                    }
                ),
                created,
                created,
            ),
        )
        upsert_session_log(
            self.conn,
            {
                "session_date_et": day,
                "account_name": ACCOUNT_GATE,
                "ticker": "HUM",
                "status": "in_progress",
                "scenario": "open_waiting_exit",
                "filled": True,
                "entry_price": 100.0,
                "shares": 10,
                "net_pnl": None,
                "detail": "Filled; waiting for target/stop/EOD",
                "settled_cash_before": 15_000.0,
                "settled_cash_after": 14_000.0,
                "equity_after": 15_010.0,
                "payload_json": {"limit_buy": 100.0, "limit_sell": 101.5, "stop": 99.25},
            },
        )
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-12-11",
                "account_name": ACCOUNT_ALL,
                "ticker": "OLD",
                "status": "complete",
                "scenario": "exit_target",
                "filled": True,
                "entry_price": 10.0,
                "exit_price": 10.15,
                "shares": 5,
                "net_pnl": 0.75,
                "detail": "booked fill",
                "settled_cash_before": 15_000.0,
                "settled_cash_after": 14_950.0,
                "equity_after": 15_000.75,
            },
        )
        # Give the books a non-flat balance so a silent reset would show up.
        self.conn.execute(
            """
            UPDATE paper_balances
            SET settled_cash = 14000, unsettled_cash = 500, equity = 14500
            WHERE account_name = ?
            """,
            (ACCOUNT_GATE,),
        )
        self.conn.execute(
            """
            UPDATE paper_balances
            SET settled_cash = 15000, unsettled_cash = 0, equity = 15000
            WHERE account_name = ?
            """,
            (ACCOUNT_ALL,),
        )
        filled_shadow = _shadow(self.conn, day, 1)
        filled_gate = dict(get_session_log(self.conn, day, ACCOUNT_GATE) or {})
        filled_old = dict(get_session_log(self.conn, "2026-12-11", ACCOUNT_ALL) or {})
        before = ledger_fingerprint(self.conn)

        def bars_for(ticker: str, session_date: str, lookback_days: int = 10) -> list:
            # Trades through the $100 limit, so a naive re-sim would book a fill.
            return [_bar(session_date[:10], low=99.0, high=102.0, offset="-05:00")]

        self._tick(
            "2026-12-16",
            datetime(2026, 12, 16, 16, 0, tzinfo=ET),
            signal={
                "ok": False,
                "error": "No top pick available to propose",
                "session_date_et": "2026-12-16",
            },
            bars_for=bars_for,
        )
        orphan = _shadow(self.conn, day, 2)
        assert orphan is not None and filled_shadow is not None
        self.assertEqual(orphan["status"], "complete")
        self.assertEqual(orphan["scenario"], "no_fill_by_1130")
        self.assertFalse(orphan["filled"])
        self.assertEqual(orphan["net_pnl"], 0.0)
        self.assertIn("without booking", orphan["detail"])
        self.assertEqual(orphan["ticker"], "SPXC")
        self.assertEqual(_shadow(self.conn, day, 1), filled_shadow)
        self.assertEqual(get_session_log(self.conn, day, ACCOUNT_GATE), filled_gate)
        self.assertEqual(get_session_log(self.conn, "2026-12-11", ACCOUNT_ALL), filled_old)
        self.assertEqual(ledger_fingerprint(self.conn), before)
        fills = self.conn.execute("SELECT COUNT(*) AS n FROM paper_fills").fetchone()["n"]
        self.assertEqual(fills, 0)


if __name__ == "__main__":
    unittest.main()
