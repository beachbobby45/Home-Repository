"""Paper Market Activity gate demotion (DAY_GATE_MODE=context_only)."""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_agent.account import (
    DAY_GATE_CONTEXT_ONLY,
    TRADING_MODE_LIVE,
    get_day_gate_mode,
    set_day_gate_mode,
    set_trading_mode,
)
from investment_agent.confirmation import (
    CONFIRMATION_CONTEXT_MIN,
    CONFIRMATION_PASS_CAUTION_MIN,
    CONFIRMATION_PASS_MIN,
    confirmation_pass_threshold,
    evaluate_ticker_confirmation,
)
from investment_agent.dashboard.readouts import market_activity_attribution
from investment_agent.dashboard.today_view import build_today_view
from investment_agent.db import init_db, insert_quote
from investment_agent.execution.paper_ledger import ACCOUNT_GATE, upsert_session_log
from investment_agent.market_activity import (
    EXTREME_PANIC_SCORE,
    EXTREME_PANIC_SPY_PCT,
    MARKET_CONTEXT_DELTA_MAX,
    OPENING_DRIVE_CONTEXT_MIN,
    authorize_trade,
    band_for_score,
    blocks_new_proposals,
    extreme_panic_state,
    market_context_delta,
)
from investment_agent.opening_drive import (
    context_only_opening_drive_blocked,
    evaluate_opening_drive,
    opening_drive_day_allows,
)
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
from investment_agent.strategy import MAX_STOP_RISK_DOLLARS, STOP_PCT, TARGET_PCT
from investment_agent.trade_proposal import generate_proposals

ET = ZoneInfo("America/New_York")


def _conn() -> tuple[sqlite3.Connection, Path]:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    path = Path(tmp.name)
    tmp.close()
    init_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn, path


def _close(conn: sqlite3.Connection, path: Path) -> None:
    conn.close()
    path.unlink(missing_ok=True)


@pytest.mark.parametrize(
    ("score", "expected"),
    [
        (0, -6.0),
        (25, -3.0),
        (35, -1.8),
        (50, 0.0),
        (75, 3.0),
        (100, 6.0),
    ],
)
def test_market_context_delta_math(score: float, expected: float) -> None:
    assert market_context_delta(score) == pytest.approx(expected)
    assert abs(market_context_delta(score)) <= MARKET_CONTEXT_DELTA_MAX


def test_context_delta_is_clamped() -> None:
    assert market_context_delta(-20) == -6.0
    assert market_context_delta(180) == 6.0


def test_paper_defaults_to_context_only_and_live_stays_on_produce() -> None:
    conn, path = _conn()
    try:
        assert get_day_gate_mode(conn) == DAY_GATE_CONTEXT_ONLY
        set_trading_mode(conn, TRADING_MODE_LIVE)
        conn.execute("DELETE FROM app_settings WHERE key = 'day_gate_mode'")
        conn.commit()
        assert get_day_gate_mode(conn) == "produce"
        assert set_day_gate_mode(conn, "hard_veto") == "hard_veto"
        assert set_day_gate_mode(conn, "context_only") == "context_only"
    finally:
        _close(conn, path)


def test_env_day_gate_mode_overrides_the_stored_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, path = _conn()
    try:
        set_day_gate_mode(conn, "produce")
        monkeypatch.setenv("DAY_GATE_MODE", "preserve")
        assert get_day_gate_mode(conn) == "preserve"
        monkeypatch.setenv("DAY_GATE_MODE", "not-a-mode")
        assert get_day_gate_mode(conn) == "produce"
    finally:
        _close(conn, path)
        os.environ.pop("DAY_GATE_MODE", None)


def test_legacy_modes_keep_the_hard_veto() -> None:
    below = band_for_score(55)
    assert authorize_trade(score=55, band=below, bull_gate_ok=True, day_gate_mode="preserve") is False
    assert authorize_trade(score=55, band=below, bull_gate_ok=True, day_gate_mode="hard_veto") is False
    assert authorize_trade(score=65, band=band_for_score(65), bull_gate_ok=False, day_gate_mode="hard_veto") is False
    assert authorize_trade(score=65, band=band_for_score(65), bull_gate_ok=True, day_gate_mode="hard_veto") is True
    assert authorize_trade(score=50, band=band_for_score(50), bull_gate_ok=False, day_gate_mode="produce") is True
    assert authorize_trade(score=49, band=band_for_score(49), bull_gate_ok=True, day_gate_mode="produce") is False
    # context_only telemetry stays on the produce rule
    assert authorize_trade(score=42, band=band_for_score(42), bull_gate_ok=True, day_gate_mode="context_only") is False
    assert authorize_trade(score=50, band=band_for_score(50), bull_gate_ok=False, day_gate_mode="context_only") is True


def _tape(**overrides) -> dict:
    score = overrides.pop("score", 42)
    band = band_for_score(int(score))
    payload = {
        "day_gate_mode": "context_only",
        "score": score,
        "band": band.key,
        "band_label": band.label,
        "allow_trade": int(score) >= 50,
        "preserve_allow_trade": False,
        "market_context_delta": market_context_delta(score),
        "market_context_score": score,
        "market_context_band": band.key,
        "extreme_panic_pause": False,
        "panic_reason": None,
        "index_changes": {"SPY": 0.2, "DIA": 0.1, "QQQ": 0.3},
    }
    payload.update(overrides)
    return payload


def test_context_only_does_not_hard_block_a_soft_tape() -> None:
    tape = _tape(score=42)
    assert tape["allow_trade"] is False
    assert blocks_new_proposals(tape) is False
    assert blocks_new_proposals(tape, "preserve") is True
    assert blocks_new_proposals(tape, "produce") is True
    assert blocks_new_proposals(tape, "hard_veto") is True
    # A caller that omits the mode still hard-blocks.
    legacy = dict(tape)
    legacy.pop("day_gate_mode")
    assert blocks_new_proposals(legacy, None) is True


def test_extreme_panic_floor_pauses_new_longs() -> None:
    assert EXTREME_PANIC_SCORE == 25
    assert EXTREME_PANIC_SPY_PCT == -2.5
    low, low_reason = extreme_panic_state(24, 0.4)
    assert low is True
    assert low_reason and "24" in low_reason
    spy, spy_reason = extreme_panic_state(60, -2.5)
    assert spy is True
    assert spy_reason and "SPY" in spy_reason
    ok, reason = extreme_panic_state(25, -2.49)
    assert ok is False
    assert reason is None
    paused = _tape(score=24, extreme_panic_pause=True, panic_reason="Market Activity 24 < 25")
    assert blocks_new_proposals(paused) is True
    crashed = _tape(score=55, index_changes={"SPY": -2.5})
    crashed["extreme_panic_pause"] = None
    assert blocks_new_proposals(crashed, "context_only") is True


def test_confirmation_threshold_stays_two_step_on_legacy_modes() -> None:
    assert confirmation_pass_threshold({"band": "average", "score": 65, "day_gate_mode": "produce"}) == CONFIRMATION_PASS_CAUTION_MIN
    assert confirmation_pass_threshold({"band": "above_average", "score": 72, "day_gate_mode": "preserve"}) == CONFIRMATION_PASS_MIN
    assert confirmation_pass_threshold({"score": 42, "day_gate_mode": "context_only"}) == CONFIRMATION_CONTEXT_MIN


def test_strong_stock_on_a_soft_tape_is_not_blocked() -> None:
    conn, path = _conn()
    try:
        tape = _tape(score=42)
        with patch("investment_agent.confirmation.composite_opportunity_score", return_value=(73, {})):
            result = evaluate_ticker_confirmation(conn, "AAPL", market_activity=tape)
        assert result["market_context_delta"] == pytest.approx(-0.96)
        assert result["context_adjusted_score"] == pytest.approx(72.04)
        assert result["context_adjusted_score"] >= CONFIRMATION_CONTEXT_MIN
        assert result["blocked_by_day"] is False
        assert result["passes"] is True
    finally:
        _close(conn, path)


def test_weak_stock_on_a_soft_tape_is_filtered() -> None:
    conn, path = _conn()
    try:
        tape = _tape(score=42)
        with patch("investment_agent.confirmation.composite_opportunity_score", return_value=(70, {})):
            result = evaluate_ticker_confirmation(conn, "AAPL", market_activity=tape)
        assert result["context_adjusted_score"] == pytest.approx(69.04)
        assert result["context_adjusted_score"] < CONFIRMATION_CONTEXT_MIN
        assert result["blocked_by_day"] is False
        assert result["passes"] is False
        assert "FAIL" in result["summary"]
    finally:
        _close(conn, path)


def test_panic_blocks_confirmation_even_when_the_stock_is_strong() -> None:
    conn, path = _conn()
    try:
        tape = _tape(
            score=20,
            extreme_panic_pause=True,
            panic_reason="Market Activity 20 < 25",
        )
        with patch("investment_agent.confirmation.composite_opportunity_score", return_value=(90, {})):
            result = evaluate_ticker_confirmation(conn, "AAPL", market_activity=tape)
        assert result["passes"] is False
        assert result["blocked_by_day"] is True
        assert "PANIC PAUSE" in result["summary"]
    finally:
        _close(conn, path)


def test_opening_drive_requires_ma_45_in_context_only() -> None:
    assert OPENING_DRIVE_CONTEXT_MIN == 45
    when = datetime(2026, 8, 4, 9, 40, tzinfo=ET)
    soft = _tape(score=44)
    assert opening_drive_day_allows(soft) is False
    assert context_only_opening_drive_blocked(soft, when) is True
    firm = _tape(score=45)
    assert opening_drive_day_allows(firm) is True
    assert context_only_opening_drive_blocked(firm, datetime(2026, 8, 4, 10, 15, tzinfo=ET)) is False
    panic = _tape(score=60, extreme_panic_pause=True, index_changes={"SPY": -3.0})
    assert opening_drive_day_allows(panic) is False
    # Legacy no-trade day is unchanged.
    assert opening_drive_day_allows({"allow_trade": False, "score": 80, "day_gate_mode": "produce"}) is False
    assert opening_drive_day_allows({"allow_trade": True, "score": 40, "day_gate_mode": "produce"}) is True


def test_opening_drive_evaluation_blocks_a_soft_context_tape() -> None:
    conn, path = _conn()
    try:
        when = datetime(2026, 8, 4, 9, 40, tzinfo=ET)
        quote = {"price": 101.2, "open": 100.5, "high": 101.5, "low": 100.4, "prev_close": 99.8}
        with patch(
            "investment_agent.opening_drive.assess_entry_tradability",
            return_value={"verdict": "TRADABLE", "checks": []},
        ), patch(
            "investment_agent.opening_drive.composite_opportunity_score",
            return_value=(80, {}),
        ):
            blocked = evaluate_opening_drive(
                conn,
                "AAPL",
                quote=quote,
                spy_quote=quote,
                market_activity=_tape(score=42),
                deploy_dollar=10_000,
                net_target=150,
                when=when,
            )
            allowed = evaluate_opening_drive(
                conn,
                "AAPL",
                quote=quote,
                spy_quote=quote,
                market_activity=_tape(score=48),
                deploy_dollar=10_000,
                net_target=150,
                when=when,
            )
        assert blocked["eligible_early_entry"] is False
        assert blocked["verdict"] == "blocked"
        assert "45" in blocked["summary"]
        assert allowed["day_allows"] is True
        assert allowed["verdict"] == "pass"
    finally:
        _close(conn, path)


def test_generate_proposals_allows_a_soft_context_tape() -> None:
    conn, path = _conn()
    try:
        tape = _tape(score=42)
        tape.update(
            {
                "session_date_et": "2026-08-03",
                "captured_at": "2026-08-03T15:00:00+00:00",
                "bull_gate_ok": True,
                "summary": "CONTEXT ONLY",
                "components": {},
            }
        )
        with patch("investment_agent.trading_day.session_phase", return_value="trade_window"), patch(
            "investment_agent.market_activity.evaluate_market_activity",
            return_value=tape,
        ), patch(
            "investment_agent.trade_proposal.build_ranked_candidates",
            return_value={"ranked": [], "excluded": []},
        ):
            result = generate_proposals(conn, max_proposals=1)
        assert result["ok"] is True
        assert "DO NOT TRADE" not in (result.get("error") or "")
    finally:
        _close(conn, path)


def test_generate_proposals_still_pauses_on_extreme_panic() -> None:
    conn, path = _conn()
    try:
        tape = _tape(score=18, extreme_panic_pause=True, panic_reason="Market Activity 18 < 25")
        tape.update(
            {
                "session_date_et": "2026-08-03",
                "captured_at": "2026-08-03T15:00:00+00:00",
                "bull_gate_ok": False,
                "summary": "PANIC PAUSE",
                "components": {},
            }
        )
        with patch("investment_agent.trading_day.session_phase", return_value="trade_window"), patch(
            "investment_agent.market_activity.evaluate_market_activity",
            return_value=tape,
        ):
            result = generate_proposals(conn, max_proposals=1)
        assert result["ok"] is False
        assert "PANIC PAUSE" in result["error"]
        assert "DO NOT TRADE" in result["error"]
    finally:
        _close(conn, path)


def test_risk_engine_still_rejects_a_bad_trade_in_context_only() -> None:
    assert TARGET_PCT == 1.50
    assert STOP_PCT == 0.75
    assert MAX_STOP_RISK_DOLLARS == 50
    assert RISK_MIN_RR == 1.5
    assert RISK_MAX_OPEN_POSITIONS == 2
    assert RISK_DAILY_LOSS_LIMIT_PCT == 2.0
    assert RISK_WEEKLY_LOSS_LIMIT_PCT == 5.0
    assert RISK_MAX_DRAWDOWN_PCT == 10.0
    tape = _tape(score=42)
    assert blocks_new_proposals(tape) is False
    decision = evaluate_proposal(
        proposal=TradeProposalPlan(
            ticker="AAPL",
            entry_price=100.0,
            stop_price=99.25,
            target_price=100.80,
            shares=10,
        ),
        portfolio=PortfolioSnapshot(
            tradable_cash=15_000,
            open_positions=[],
            today_realized_net=0,
            weekly_realized_net=0,
            buys_today=0,
            high_water_mark=15_000,
            current_equity=15_000,
            drawdown_pct=0,
            kill_switch_active=False,
        ),
        market=MarketSnapshot(block_new_longs=False, regime_summary="OK"),
    )
    assert decision.verdict == "rejected"
    assert any("Reward:risk" in blocker for blocker in decision.blockers)


def _seed_market(conn: sqlite3.Connection, day: str, score: int) -> None:
    conn.execute(
        """
        INSERT INTO market_activity_evaluations
          (session_date_et, captured_at, slot, score, band, allow_trade, bull_gate_ok,
           exit_alert, summary)
        VALUES (?, ?, 'plus_15m', ?, 'below_average', 0, 1, 0, 'context')
        """,
        (day, f"{day}T15:00:00+00:00", score),
    )


def test_today_view_shows_context_badge_and_index_moves() -> None:
    conn, path = _conn()
    try:
        day = "2026-12-09"
        set_day_gate_mode(conn, "context_only")
        _seed_market(conn, day, 42)
        insert_quote(
            conn,
            {
                "ticker": "SPY",
                "captured_at": "2026-12-09T15:30:00+00:00",
                "price": 501.0,
                "open": 500.0,
                "prev_close": 499.0,
                "source": "finnhub",
            },
        )
        insert_quote(
            conn,
            {
                "ticker": "DIA",
                "captured_at": "2026-12-09T15:30:00+00:00",
                "price": 400.4,
                "open": 400.0,
                "prev_close": 399.0,
                "source": "finnhub",
            },
        )
        insert_quote(
            conn,
            {
                "ticker": "QQQ",
                "captured_at": "2026-12-09T15:30:00+00:00",
                "price": 430.0,
                "open": 428.0,
                "prev_close": 427.0,
                "source": "finnhub",
            },
        )
        conn.commit()
        payload = build_today_view(conn, now=datetime(2026, 12, 9, 11, 0, tzinfo=ET))
        assert payload["verdict"] == "GO"
        assert payload["trade_day"]["gate_badge"] == "CONTEXT ONLY"
        assert payload["trade_day"]["legacy_produce"] == "Blocked"
        assert payload["trade_day"]["extreme_panic_pause"] is False
        assert payload["trade_day"]["market_context_delta"] == pytest.approx(-0.96)
        assert "Legacy produce: Blocked" in payload["reason"]
        moves = payload["trade_day"]["index_moves"]
        assert moves["SPY"] == pytest.approx(0.2)
        assert moves["DIA"] == pytest.approx(0.1)
        assert moves["QQQ"] == pytest.approx(0.467, abs=0.01)
        assert payload["market_activity_panel"]["gate_badge"] == "CONTEXT ONLY"
    finally:
        _close(conn, path)


def test_today_view_panic_pause_badge() -> None:
    conn, path = _conn()
    try:
        day = "2026-12-09"
        set_day_gate_mode(conn, "context_only")
        _seed_market(conn, day, 20)
        insert_quote(
            conn,
            {
                "ticker": "SPY",
                "captured_at": "2026-12-09T15:30:00+00:00",
                "price": 487.0,
                "open": 500.0,
                "prev_close": 499.0,
                "source": "finnhub",
            },
        )
        conn.commit()
        payload = build_today_view(conn, now=datetime(2026, 12, 9, 11, 0, tzinfo=ET))
        assert payload["verdict"] == "NO TRADE"
        assert payload["trade_day"]["gate_badge"] == "PANIC PAUSE"
        assert payload["trade_day"]["extreme_panic_pause"] is True
        assert payload["trade_day"]["panic_reason"]
    finally:
        _close(conn, path)


def test_review_attribution_splits_at_ma_50() -> None:
    conn, path = _conn()
    try:
        upsert_session_log(
            conn,
            {
                "session_date_et": "2026-12-08",
                "account_name": ACCOUNT_GATE,
                "ticker": "SOFT",
                "ma_score": 42,
                "day_gate_mode": "context_only",
                "status": "complete",
                "scenario": "exit_target",
                "filled": True,
                "net_pnl": 30.0,
            },
        )
        upsert_session_log(
            conn,
            {
                "session_date_et": "2026-12-09",
                "account_name": ACCOUNT_GATE,
                "ticker": "SOFT2",
                "ma_score": 48,
                "day_gate_mode": "context_only",
                "status": "complete",
                "scenario": "exit_stop",
                "filled": True,
                "net_pnl": -10.0,
            },
        )
        upsert_session_log(
            conn,
            {
                "session_date_et": "2026-12-10",
                "account_name": ACCOUNT_GATE,
                "ticker": "FIRM",
                "ma_score": 61,
                "day_gate_mode": "context_only",
                "status": "complete",
                "scenario": "exit_target",
                "filled": True,
                "net_pnl": 40.0,
            },
        )
        upsert_session_log(
            conn,
            {
                "session_date_et": "2026-12-11",
                "account_name": ACCOUNT_GATE,
                "ticker": "WAIT",
                "ma_score": 40,
                "day_gate_mode": "context_only",
                "status": "no_signal",
                "scenario": "no_fill_by_1130",
                "filled": False,
                "net_pnl": 0.0,
            },
        )
        conn.commit()
        report = market_activity_attribution(conn)
        below = report["below_50"]
        above = report["at_or_above_50"]
        assert report["split"] == 50
        assert below["signals"] == 3
        assert below["count"] == 2
        assert below["wins"] == 1
        assert below["win_rate"] == pytest.approx(0.5)
        assert below["net_pnl"] == pytest.approx(20.0)
        assert below["expectancy"] == pytest.approx(10.0)
        assert above["signals"] == 1
        assert above["count"] == 1
        assert above["win_rate"] == pytest.approx(1.0)
        assert above["net_pnl"] == pytest.approx(40.0)
        assert above["expectancy"] == pytest.approx(40.0)
    finally:
        _close(conn, path)


def test_ops_template_has_the_context_badge_and_review_split() -> None:
    html = (ROOT / "src/investment_agent/dashboard/templates/dashboard.html").read_text(encoding="utf-8")
    assert 'id="today-gate-badge"' in html
    assert 'id="ma-attribution-body"' in html
    assert "CONTEXT ONLY" in html
    assert "PANIC PAUSE" in html
    assert "Legacy Produce" in html
    assert "/api/review/ma-attribution" in html
