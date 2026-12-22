"""Tier-lot sizing, the $50 stop-risk cap, proposal reasons, and the trading calendar."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.confirmation import (
    CONFIRMATION_PASS_CAUTION_MIN,
    CONFIRMATION_PASS_MIN,
)
from investment_agent.db import connect, init_db
from investment_agent.execution.armed_plan import get_armed_plan_for_session
from investment_agent.execution.paper_ledger import (
    ACCOUNT_GATE,
    ensure_paper_accounts,
    get_session_log,
)
from investment_agent.execution.paper_runner import run_paper_tick
from investment_agent.execution.propose import (
    closed_market_message,
    describe_propose_failure,
    propose_armed_plan,
)
from investment_agent.finance import position_notional, tier_threshold_for_equity
from investment_agent.market_activity import FLIP_EXIT_MIN, PRODUCE_TRADE_MIN, TRADE_MIN
from investment_agent.opportunity_score import OPPORTUNITY_FLOOR
from investment_agent.risk_engine import (
    RISK_DAILY_LOSS_LIMIT_PCT,
    RISK_MAX_DRAWDOWN_PCT,
    RISK_MAX_OPEN_POSITIONS,
    RISK_MIN_RR,
    RISK_WEEKLY_LOSS_LIMIT_PCT,
    MarketSnapshot,
    PortfolioSnapshot,
    TradeProposalPlan,
    evaluate_proposal,
)
from investment_agent.dashboard.readouts import why_no_fill
from investment_agent.strategy import (
    MAX_STOP_RISK_DOLLARS,
    STOP_PCT,
    TARGET_PCT,
    max_shares_for_stop_risk,
    size_position_at_entry,
)
from investment_agent.trading_day import compute_trade_plan


EQUITY = 14_889.12
PRICE = 100.0


def _portfolio(equity: float) -> PortfolioSnapshot:
    return PortfolioSnapshot(
        tradable_cash=equity,
        open_positions=[],
        today_realized_net=0.0,
        weekly_realized_net=0.0,
        buys_today=0,
        high_water_mark=equity,
        current_equity=equity,
        drawdown_pct=0.0,
        kill_switch_active=False,
    )


def _market() -> MarketSnapshot:
    return MarketSnapshot(block_new_longs=False, regime_summary="Regime OK")


class ThresholdFreezeTests(unittest.TestCase):
    def test_named_limits_are_the_current_rules(self) -> None:
        self.assertEqual(OPPORTUNITY_FLOOR, 65)
        self.assertEqual(PRODUCE_TRADE_MIN, 50)
        self.assertEqual(TRADE_MIN, 60)
        self.assertEqual(FLIP_EXIT_MIN, 45)
        self.assertEqual(CONFIRMATION_PASS_MIN, 75)
        self.assertEqual(CONFIRMATION_PASS_CAUTION_MIN, 70)
        self.assertEqual(TARGET_PCT, 1.50)
        self.assertEqual(STOP_PCT, 0.75)
        self.assertEqual(MAX_STOP_RISK_DOLLARS, 50.0)
        self.assertEqual(RISK_MIN_RR, 1.5)
        self.assertEqual(RISK_MAX_OPEN_POSITIONS, 2)
        self.assertEqual(RISK_DAILY_LOSS_LIMIT_PCT, 2.0)
        self.assertEqual(RISK_WEEKLY_LOSS_LIMIT_PCT, 5.0)
        self.assertEqual(RISK_MAX_DRAWDOWN_PCT, 10.0)


class TierLotSizingTests(unittest.TestCase):
    def test_fourteen_eight_eight_nine_clears_the_risk_engine(self) -> None:
        self.assertEqual(tier_threshold_for_equity(EQUITY), 10_000)
        self.assertEqual(position_notional(EQUITY), 10_000.0)
        # Before: $150 spread across all $14,889.12 at $100.
        old_shares = int(EQUITY / PRICE)
        old_target = PRICE + 150.0 / old_shares
        old_stop = PRICE * (1.0 - STOP_PCT / 100.0)
        old_rr = (old_target - PRICE) / (PRICE - old_stop)
        self.assertEqual(old_shares, 148)
        self.assertLess(old_rr, 1.5)

        plan = size_position_at_entry(PRICE, EQUITY)
        reward = plan["target_price"] - PRICE
        risk = PRICE - plan["stop_price"]
        rr = reward / risk
        self.assertGreaterEqual(rr, 1.5)
        self.assertAlmostEqual(rr, 2.0, places=2)
        self.assertEqual(plan["target_pct"], 1.5)
        self.assertEqual(plan["stop_pct"], 0.75)
        self.assertEqual(plan["target_price"], 101.50)
        self.assertEqual(plan["stop_price"], 99.25)
        self.assertEqual(plan["shares"], 66)
        self.assertEqual(plan["net_target"], 99.0)
        self.assertLessEqual(plan["stop_risk_dollars"], MAX_STOP_RISK_DOLLARS)
        self.assertEqual(
            plan["shares"],
            max_shares_for_stop_risk(PRICE, stop=plan["stop_price"]),
        )

        decision = evaluate_proposal(
            proposal=TradeProposalPlan(
                ticker="TEST",
                entry_price=plan["entry_price"],
                stop_price=plan["stop_price"],
                target_price=plan["target_price"],
                shares=plan["shares"],
            ),
            portfolio=_portfolio(EQUITY),
            market=_market(),
        )
        self.assertEqual(decision.verdict, "approved", decision.blockers)
        self.assertGreaterEqual(decision.reward_risk_ratio, 1.5)

        same = compute_trade_plan(entry_price=PRICE, deploy_dollar=EQUITY, net_target=150)
        self.assertEqual(same["shares"], plan["shares"])
        self.assertEqual(same["target_price"], plan["target_price"])
        self.assertEqual(same["stop_price"], plan["stop_price"])

    def test_stop_risk_cap_still_limits_shares(self) -> None:
        plan = size_position_at_entry(PRICE, EQUITY)
        uncapped = int(position_notional(EQUITY) / PRICE)
        self.assertEqual(uncapped, 100)
        self.assertLess(plan["shares"], uncapped)
        self.assertLessEqual(plan["shares"] * (PRICE - plan["stop_price"]), MAX_STOP_RISK_DOLLARS + 0.01)
        # One more share would break the cap.
        self.assertGreater(
            (plan["shares"] + 1) * (PRICE - plan["stop_price"]),
            MAX_STOP_RISK_DOLLARS,
        )

    def test_equity_at_or_above_15k_keeps_the_price_target(self) -> None:
        for equity in (15_000.0, 20_000.0, 25_000.0):
            plan = size_position_at_entry(PRICE, equity)
            self.assertEqual(plan["sizing_notional"], float(tier_threshold_for_equity(equity)))
            self.assertEqual(plan["sizing_notional"], equity)
            self.assertEqual(plan["target_price"], 101.50)
            self.assertEqual(plan["stop_price"], 99.25)
            self.assertEqual(plan["target_pct"], 1.5)
            self.assertAlmostEqual(
                (plan["target_price"] - PRICE) / (PRICE - plan["stop_price"]),
                2.0,
                places=2,
            )
        # At $15,000 and $100 the old plan was 150 shares at the same 1.50% / 0.75%.
        # The cap, which paper fills already applied, is what changes the share count.
        legacy_shares = int(15_000 / PRICE)
        self.assertEqual(legacy_shares, 150)
        capped = size_position_at_entry(PRICE, 15_000)
        self.assertEqual(capped["shares"], min(legacy_shares, max_shares_for_stop_risk(PRICE)))
        self.assertEqual(capped["target_price"], round(PRICE * (1 + TARGET_PCT / 100), 2))

    def test_risk_engine_still_rejects_a_bad_reward_to_risk(self) -> None:
        decision = evaluate_proposal(
            proposal=TradeProposalPlan(
                ticker="BAD",
                entry_price=100.0,
                stop_price=99.25,
                target_price=101.00,
                shares=66,
            ),
            portfolio=_portfolio(EQUITY),
            market=_market(),
        )
        self.assertEqual(decision.verdict, "rejected")
        self.assertTrue(any("Reward:risk" in blocker for blocker in decision.blockers))
        self.assertLess(decision.reward_risk_ratio, RISK_MIN_RR)


class ProposeReasonTests(unittest.TestCase):
    def test_failure_text_names_the_risk_engine_rule(self) -> None:
        text = describe_propose_failure(
            {"pick_risk": {"blockers": ["Reward:risk 1.34 below minimum 1.5"]}},
            skipped=[{"ticker": "AAPL", "reason": "Reward:risk 1.34 below minimum 1.5"}],
        )
        self.assertIn("AAPL", text)
        self.assertIn("Risk Engine", text)
        self.assertIn("1.34", text)
        self.assertIn("1.5", text)

    def test_session_log_and_why_keep_the_reason(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = connect(init_db(Path(tmp.name) / "t.db"))
        self.addCleanup(conn.close)
        ensure_paper_accounts(conn, starting_cash=15_000)
        reason = "AAPL: Risk Engine: Reward:risk 1.34 below minimum 1.5"
        with patch(
            "investment_agent.execution.paper_runner._plan_signal",
            return_value={
                "ok": False,
                "error": reason,
                "rejection_reason": reason,
                "session_date_et": "2026-12-03",
            },
        ):
            out = run_paper_tick(conn, session_date_et="2026-12-03")
        self.assertTrue(out["ok"])
        row = get_session_log(conn, "2026-12-03", ACCOUNT_GATE)
        assert row is not None
        self.assertEqual(row["scenario"], "propose_failed")
        self.assertIn("Reward:risk 1.34", row["detail"])
        self.assertIn("Risk Engine", row["detail"])
        shown = why_no_fill(conn, row)
        self.assertEqual(shown["why_no_fill"], reason)
        self.assertNotEqual(shown["why_no_fill"], "propose_failed")


class TradingCalendarTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = connect(init_db(Path(self.tmp.name) / "t.db"))
        ensure_paper_accounts(self.conn, starting_cash=15_000)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _assert_nothing_written(self, day: str) -> None:
        self.assertIsNone(get_session_log(self.conn, day, ACCOUNT_GATE))
        self.assertIsNone(get_armed_plan_for_session(self.conn, day))
        n = self.conn.execute("SELECT COUNT(*) AS n FROM paper_session_logs").fetchone()["n"]
        self.assertEqual(n, 0)

    def test_sunday_writes_no_pick_or_session_and_names_monday(self) -> None:
        out = run_paper_tick(self.conn, session_date_et="2026-12-13")
        self.assertTrue(out["ok"])
        self.assertTrue(out["skipped"])
        self.assertEqual(out["reason"], "market_closed")
        self.assertEqual(out["next_trading_day"], "2026-12-14")
        self._assert_nothing_written("2026-12-13")
        proposed = propose_armed_plan(self.conn, session_date_et="2026-12-13")
        self.assertFalse(proposed["ok"])
        self.assertEqual(proposed["next_trading_day"], "2026-12-14")
        self.assertIn("2026-12-14", proposed["error"])
        self._assert_nothing_written("2026-12-13")
        self.assertIn("2026-12-14", closed_market_message("2026-12-13"))

    def test_christmas_writes_nothing_and_targets_the_next_session(self) -> None:
        out = run_paper_tick(self.conn, session_date_et="2026-12-25")
        self.assertEqual(out["reason"], "market_closed")
        self.assertEqual(out["next_trading_day"], "2026-12-28")
        self._assert_nothing_written("2026-12-25")
        self.assertIsNone(closed_market_message("2026-12-14"))


if __name__ == "__main__":
    unittest.main()
