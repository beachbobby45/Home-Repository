"""A ticker is one row in ranked candidates, actionable picks, and shadow ranks."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.db import connect, init_db
from investment_agent.execution.paper_ledger import ensure_paper_accounts
from investment_agent.execution.paper_shadow import (
    candidates_from_selection,
    record_shadow_session,
)
from investment_agent.period_screener import build_ranked_candidates
from investment_agent.stock_team import AnalysisCard
from investment_agent.trading_day import resolve_actionable_picks


def _period(ticker: str, *, days: int, opportunity: float) -> dict:
    return {
        "ticker": ticker,
        "days_screened": days,
        "simulated_targets": 4,
        "simulated_stops": 1,
        "simulated_neither": 0,
        "dollar_targets": 4,
        "dollar_stops": 1,
        "dollar_neither": 0,
        "hit_rate_pct": 80.0,
        "dollar_hit_rate_pct": 80.0,
        "avg_net_at_high": 180.0,
        "avg_range_pct": 3.0,
        "last_screened_date": "2026-12-14",
        "live_pass_today": True,
        "period_trading_days": 14,
        "requested_trading_days": 14,
        "score": 0.4,
        "opportunity_score": opportunity,
    }


def _card(ticker: str, *, avg_range: float) -> AnalysisCard:
    return AnalysisCard(
        ticker=ticker,
        last_quote=30.0,
        avg_range_pct=avg_range,
        liquidity_cap=1000.0,
        suggested_size=1000.0,
        entry_price=30.0,
        target_price=31.0,
        stop_price=29.0,
        thesis_summary="live",
    )


def _keep_opportunity(conn, row, **kwargs):
    del conn, kwargs
    opportunity = row.get("opportunity_score")
    if opportunity is None:
        opportunity = float(row.get("days_screened") or 0)
    return {
        **row,
        "opportunity_score": opportunity,
        "passes_opportunity_floor": True,
        "factor_scores": {},
    }


def _norm(value: object) -> str:
    return str(value or "").strip().upper()


def _levels(rank: int, ticker: str, buy: float = 50.0) -> dict:
    return {
        "rank": rank,
        "ticker": ticker,
        "limit_buy": buy,
        "limit_sell": round(buy * 1.015, 2),
        "stop": round(buy * 0.9925, 2),
    }


class RankedCandidateDedupeTests(unittest.TestCase):
    def test_duplicate_period_rows_and_live_cards_keep_one_ticker(self) -> None:
        period = {
            "candidates": [
                _period("ppc", days=1, opportunity=10),
                _period("PPC", days=9, opportunity=90),
                _period("JBS", days=6, opportunity=70),
                _period("JBS", days=2, opportunity=20),
            ],
            "trading_days_in_period": 14,
            "days_evaluated": 14,
        }
        live = [
            _card(" jbs ", avg_range=3.0),
            _card("JBS", avg_range=1.0),
            _card("xom", avg_range=8.0),
            _card("XOM", avg_range=3.0),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            conn = connect(init_db(Path(tmp) / "t.db"))
            try:
                with (
                    patch(
                        "investment_agent.account.build_dashboard_summary",
                        return_value=SimpleNamespace(tradable_cash=15_000.0, daily_target=225.0),
                    ),
                    patch(
                        "investment_agent.period_screener.list_trading_dates",
                        return_value=["2026-12-15"],
                    ),
                    patch(
                        "investment_agent.period_screener.date_range_for_period",
                        return_value=("2026-11-24", "2026-12-15"),
                    ),
                    patch(
                        "investment_agent.period_screener.run_period_screener",
                        return_value=period,
                    ),
                    patch(
                        "investment_agent.period_screener.screen_candidates",
                        return_value=live,
                    ),
                    patch(
                        "investment_agent.period_screener._metrics_map",
                        return_value={},
                    ),
                    patch(
                        "investment_agent.period_screener.attach_opportunity_score",
                        side_effect=_keep_opportunity,
                    ),
                ):
                    result = build_ranked_candidates(
                        conn,
                        period_days=14,
                        require_dollar_rank_gate=False,
                        require_opportunity_floor=False,
                    )
            finally:
                conn.close()

        ranked = result["ranked"]
        tickers = [row["ticker"] for row in ranked]
        self.assertEqual(tickers, ["PPC", "JBS", "XOM"])
        self.assertEqual(len(tickers), len(set(tickers)))
        by_ticker = {row["ticker"]: row for row in ranked}
        self.assertEqual(by_ticker["PPC"]["days_screened"], 9)
        self.assertEqual(by_ticker["JBS"]["days_screened"], 6)
        self.assertEqual(by_ticker["XOM"]["avg_range_pct"], 3.0)
        self.assertTrue(all(row["ticker"] == row["ticker"].strip().upper() for row in ranked))
        excluded = {_norm(row["ticker"]) for row in result["excluded"]}
        self.assertTrue(excluded.isdisjoint(tickers))


class ActionablePickDedupeTests(unittest.TestCase):
    def test_resolve_actionable_picks_assigns_one_rank_per_ticker(self) -> None:
        rows = [
            {"ticker": "PPC", "score": 90, "avg_range_pct": 3, "dollar_hit_rate_pct": 70},
            {"ticker": "JBS", "score": 80, "avg_range_pct": 3, "dollar_hit_rate_pct": 70},
            {"ticker": " jbs ", "score": 80, "avg_range_pct": 3, "dollar_hit_rate_pct": 70},
            {"ticker": "XOM", "score": 70, "avg_range_pct": 3, "dollar_hit_rate_pct": 70},
        ]
        plan = {
            "limit_buy_price": 30.0,
            "limit_sell_price": 31.0,
            "stop_price": 29.5,
            "shares": 10,
            "notional": 300.0,
        }
        trad = {"verdict": "TRADABLE", "detail": "ok", "expected_net_at_typical_high": 40}
        quotes = {
            "PPC": {"price": 30.0},
            "JBS": {"price": 30.0},
            "XOM": {"price": 30.0},
        }
        with tempfile.TemporaryDirectory() as tmp:
            conn = connect(init_db(Path(tmp) / "t.db"))
            try:
                with (
                    patch(
                        "investment_agent.trading_day._live_ranked_candidates",
                        return_value=rows,
                    ),
                    patch(
                        "investment_agent.trading_day._assess_pick_tradability",
                        return_value=(plan, trad, {}),
                    ),
                ):
                    selected, skipped = resolve_actionable_picks(
                        conn,
                        quotes=quotes,
                        deploy=15_000.0,
                        net_target=225.0,
                        limit=3,
                        allow_caution=True,
                    )
            finally:
                conn.close()

        self.assertEqual([row["ticker"] for row in selected], ["PPC", "JBS", "XOM"])
        self.assertEqual([row["prep_rank"] for row in selected], [1, 2, 3])
        self.assertEqual(len({row["ticker"] for row in selected}), 3)
        self.assertFalse(any(str(row.get("ticker", "")).strip().upper() == "JBS" for row in skipped))


class ShadowSelectionDedupeTests(unittest.TestCase):
    def test_candidates_from_selection_rewrites_ranks_after_a_duplicate(self) -> None:
        chosen = candidates_from_selection(
            {
                "scored": [
                    _levels(1, "JBS"),
                    _levels(2, " jbs "),
                    _levels(3, "PPC"),
                ]
            }
        )
        self.assertEqual([(row["rank"], row["ticker"]) for row in chosen], [(1, "JBS"), (2, "PPC")])

    def test_same_rank_number_for_a_different_ticker_keeps_later_ranks(self) -> None:
        chosen = candidates_from_selection(
            {
                "scored": [
                    _levels(1, "AAA", 99.5),
                    _levels(1, "BBB", 50.0),
                    _levels(3, "CCC", 20.0),
                ]
            }
        )
        self.assertEqual([(row["rank"], row["ticker"]) for row in chosen], [(1, "AAA"), (3, "CCC")])

    def test_shadow_session_stores_unique_tickers_on_contiguous_ranks(self) -> None:
        names = [
            _levels(1, "PPC", 99.5),
            _levels(2, "JBS", 50.0),
            _levels(3, "JBS", 50.0),
        ]
        day = "2026-12-15"
        bars = [
            {
                "ts": f"{day}T10:00:00-05:00",
                "open": 100.0,
                "high": 100.2,
                "low": 99.0,
                "close": 99.6,
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            conn = connect(init_db(Path(tmp) / "t.db"))
            ensure_paper_accounts(conn, starting_cash=15_000)
            try:
                result = record_shadow_session(
                    conn,
                    session_date_et=day,
                    names=names,
                    bars_for=lambda _ticker: bars,
                )
                conn.commit()
                stored = conn.execute(
                    "SELECT rank, ticker FROM paper_shadow_ranks ORDER BY rank"
                ).fetchall()
            finally:
                conn.close()

        self.assertEqual([(row["rank"], row["ticker"]) for row in result["rows"]], [(1, "PPC"), (2, "JBS")])
        self.assertEqual([(row["rank"], row["ticker"]) for row in stored], [(1, "PPC"), (2, "JBS")])
        self.assertEqual(len({row["ticker"] for row in stored}), len(stored))
        self.assertTrue(result["capital_unchanged"])


if __name__ == "__main__":
    unittest.main()
