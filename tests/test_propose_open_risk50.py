"""Propose-on-open: CAUTION soft-score, preserve armed/skipped_gate, $50 stop-risk."""

from __future__ import annotations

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
from investment_agent.execution.armed_plan import (
    AllocationMode,
    ArmedLeg,
    ArmedPlan,
    PlanStatus,
    save_armed_plan,
)
from investment_agent.execution.paper_ledger import (
    ACCOUNT_GATE,
    ensure_paper_accounts,
    get_session_log,
    upsert_session_log,
)
from investment_agent.execution import paper_runner
from investment_agent.execution.paper_runner import (
    _plan_signal,
    _resize_shares_for_cash,
    _should_preserve_on_propose_fail,
    run_paper_tick,
)
from investment_agent.execution.propose import collect_propose_candidates
from investment_agent.strategy import (
    MAX_STOP_RISK_DOLLARS,
    STOP_PCT,
    max_shares_for_stop_risk,
    stop_price_from_entry,
)
from investment_agent.trading_day import resolve_actionable_picks

ET = ZoneInfo("America/New_York")


class CautionSoftScoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "t.db"
        self.conn = connect(init_db(self.db))

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_resolve_actionable_hard_drops_caution_by_default(self) -> None:
        row = {
            "ticker": "META",
            "score": 90,
            "avg_range_pct": 2.0,
            "dollar_hit_rate_pct": 55,
            "last_quote": 500.0,
        }
        plan = {
            "limit_buy_price": 495.0,
            "limit_sell_price": 505.0,
            "stop_price": 491.29,
            "shares": 10,
            "notional": 4950.0,
        }
        trad = {"verdict": "CAUTION", "detail": "goal stretch", "expected_net_at_typical_high": 40}

        with (
            patch(
                "investment_agent.trading_day._live_ranked_candidates",
                return_value=[row],
            ),
            patch(
                "investment_agent.trading_day._assess_pick_tradability",
                return_value=(plan, trad, {}),
            ),
        ):
            selected, skipped = resolve_actionable_picks(
                self.conn,
                quotes={"META": {"price": 500.0}},
                deploy=15_000.0,
                net_target=225.0,
                limit=3,
            )
        self.assertEqual(selected, [])
        self.assertEqual(skipped[0]["verdict"], "CAUTION")

    def test_resolve_actionable_allow_caution_keeps_complete_plan(self) -> None:
        row = {
            "ticker": "META",
            "score": 90,
            "avg_range_pct": 2.0,
            "dollar_hit_rate_pct": 55,
            "last_quote": 500.0,
        }
        plan = {
            "limit_buy_price": 495.0,
            "limit_sell_price": 505.0,
            "stop_price": 491.29,
            "shares": 10,
            "notional": 4950.0,
        }
        trad = {"verdict": "CAUTION", "detail": "goal stretch", "expected_net_at_typical_high": 40}

        with (
            patch(
                "investment_agent.trading_day._live_ranked_candidates",
                return_value=[row],
            ),
            patch(
                "investment_agent.trading_day._assess_pick_tradability",
                return_value=(plan, trad, {}),
            ),
        ):
            selected, skipped = resolve_actionable_picks(
                self.conn,
                quotes={"META": {"price": 500.0}},
                deploy=15_000.0,
                net_target=225.0,
                limit=3,
                allow_caution=True,
            )
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["ticker"], "META")
        self.assertEqual(selected[0]["limit_buy_price"], 495.0)
        self.assertEqual(skipped, [])

    def test_resolve_actionable_allow_caution_still_drops_not_tradable(self) -> None:
        row = {"ticker": "BAD", "score": 80, "avg_range_pct": 1.0, "dollar_hit_rate_pct": 10}
        plan = {"limit_buy_price": 10.0, "shares": 1}
        trad = {"verdict": "NOT_TRADABLE", "detail": "blocked"}

        with (
            patch(
                "investment_agent.trading_day._live_ranked_candidates",
                return_value=[row],
            ),
            patch(
                "investment_agent.trading_day._assess_pick_tradability",
                return_value=(plan, trad, {}),
            ),
        ):
            selected, skipped = resolve_actionable_picks(
                self.conn,
                quotes={"BAD": {"price": 10.0}},
                deploy=15_000.0,
                net_target=225.0,
                limit=3,
                allow_caution=True,
            )
        self.assertEqual(selected, [])
        self.assertEqual(skipped[0]["verdict"], "NOT_TRADABLE")

    def test_collect_propose_candidates_passes_allow_caution(self) -> None:
        status = {"top_pick": None, "second_pick": None, "market_activity": {"allow_trade": True}}
        caution_pick = {
            "ticker": "CSCO",
            "prep_rank": 1,
            "limit_buy_price": 48.0,
            "limit_sell_price": 49.0,
            "stop_price": 47.64,
            "shares": 100,
            "source": "ranked_#1",
        }
        with (
            patch(
                "investment_agent.execution.propose.build_trading_day_status",
                return_value=status,
            ),
            patch(
                "investment_agent.execution.propose.build_dashboard_summary",
            ) as summ,
            patch(
                "investment_agent.execution.propose.resolve_actionable_picks",
                return_value=([caution_pick], []),
            ) as resolve,
            patch(
                "investment_agent.trading_day._live_ranked_candidates",
                return_value=[],
            ),
            patch(
                "investment_agent.trading_day._latest_quote_rows",
                return_value={},
            ),
            patch(
                "investment_agent.trading_day.compute_today_realized_net",
                return_value=0.0,
            ),
        ):
            summ.return_value.tradable_cash = 15_000.0
            summ.return_value.daily_target = 225.0
            summ.return_value.block_new_longs = False
            selected, _status = collect_propose_candidates(
                self.conn, session_date_et="2026-12-03", limit=3
            )
        self.assertEqual(selected[0]["ticker"], "CSCO")
        self.assertTrue(resolve.call_args.kwargs.get("allow_caution"))


class PreserveOnProposeFailTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "t.db"
        self.conn = connect(init_db(self.db))
        ensure_paper_accounts(self.conn, starting_cash=15_000.0)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_should_preserve_skipped_gate_with_ticker(self) -> None:
        self.assertTrue(
            _should_preserve_on_propose_fail(
                {"status": "skipped_gate", "ticker": "FOX", "scenario": "gate_blocked"}
            )
        )
        self.assertTrue(
            _should_preserve_on_propose_fail(
                {"status": "in_progress", "ticker": "HUM", "filled": True}
            )
        )
        self.assertFalse(
            _should_preserve_on_propose_fail(
                {"status": "waiting_signal", "ticker": None, "scenario": "propose_failed"}
            )
        )

    def test_empty_propose_does_not_erase_skipped_gate(self) -> None:
        upsert_session_log(
            self.conn,
            {
                "session_date_et": "2026-11-12",
                "account_name": ACCOUNT_GATE,
                "status": "skipped_gate",
                "scenario": "gate_blocked",
                "ticker": "FOX",
                "filled": False,
                "net_pnl": 0.0,
                "detail": "allow_trade=false — gate_approved book skips",
                "settled_cash_before": 15_000.0,
                "settled_cash_after": 15_000.0,
                "equity_after": 15_000.0,
            },
        )
        morning = datetime(2026, 11, 12, 10, 30, tzinfo=ET)
        with (
            patch.object(paper_runner, "is_kill_switch_active", return_value=False),
            patch.object(
                paper_runner,
                "_plan_signal",
                return_value={
                    "ok": False,
                    "error": "No top pick available to propose",
                    "session_date_et": "2026-11-12",
                },
            ),
            patch.object(paper_runner, "datetime") as dt_mod,
        ):
            dt_mod.now.return_value = morning
            out = run_paper_tick(self.conn, session_date_et="2026-11-12")
        self.assertTrue(out["ok"])
        gate = get_session_log(self.conn, "2026-11-12", ACCOUNT_GATE)
        assert gate is not None
        self.assertEqual(gate["status"], "skipped_gate")
        self.assertEqual(gate["ticker"], "FOX")
        self.assertNotEqual(gate.get("scenario"), "propose_failed")

    def test_plan_signal_falls_back_to_existing_armed_plan(self) -> None:
        plan = ArmedPlan(
            session_date_et="2026-11-12",
            allocation_mode=AllocationMode.BEST_TRADABLE_TOP3,
            status=PlanStatus.ARMED,
            legs=[
                ArmedLeg(
                    rank=1,
                    ticker="INTU",
                    limit_buy=650.0,
                    limit_sell=660.0,
                    stop=645.12,
                    shares=10,
                    deploy=6500.0,
                )
            ],
            allow_trade=True,
            ma_score=62,
            day_gate_mode="produce",
        )
        save_armed_plan(self.conn, plan)
        with patch(
            "investment_agent.execution.paper_runner.propose_armed_plan",
            return_value={"ok": False, "error": "No top pick available to propose"},
        ):
            signal = _plan_signal(self.conn, "2026-11-12", persist_plan=True)
        self.assertTrue(signal["ok"])
        self.assertEqual(signal["ticker"], "INTU")
        self.assertEqual(signal["limit_buy"], 650.0)
        self.assertTrue(signal.get("from_existing_plan"))


class MaxStopRiskSizingTests(unittest.TestCase):
    def test_tpr_style_share_cap_at_50_dollars(self) -> None:
        entry = 131.80
        stop = stop_price_from_entry(entry, STOP_PCT)
        self.assertAlmostEqual(stop, 130.81, places=2)
        cap = max_shares_for_stop_risk(entry, stop=stop, max_risk_dollars=MAX_STOP_RISK_DOLLARS)
        self.assertEqual(cap, 50)
        self.assertLessEqual(cap * (entry - stop), MAX_STOP_RISK_DOLLARS + 0.01)

    def test_resize_shares_caps_stop_risk_not_full_cash(self) -> None:
        entry = 131.80
        stop = stop_price_from_entry(entry)
        # Full $15k cash would buy ~113 shares; $50 risk caps at 50.
        shares, deploy = _resize_shares_for_cash(
            15_000.0,
            entry,
            15_000.0,
            stop=stop,
        )
        self.assertEqual(shares, 50)
        self.assertAlmostEqual(shares * (entry - stop), 49.50, places=2)
        self.assertLess(deploy, 15_000.0)

    def test_resize_still_binds_to_settled_cash(self) -> None:
        entry = 50.0
        stop = stop_price_from_entry(entry)
        shares, _deploy = _resize_shares_for_cash(
            15_000.0,
            entry,
            500.0,
            stop=stop,
        )
        # Cash binds first: floor((500 - fee) / 50) with RH $0 fee → 10
        self.assertEqual(shares, 10)
        self.assertLessEqual(shares * (entry - stop), MAX_STOP_RISK_DOLLARS)


if __name__ == "__main__":
    unittest.main()
