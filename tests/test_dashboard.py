"""Tests for FastAPI dashboard routes."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from investment_agent.dashboard.app import app
from investment_agent.db import init_db


def test_dashboard_homepage():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        init_db(db_path)

        def fake_connect():
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            return conn

        with patch("investment_agent.dashboard.app.connect", fake_connect):
            with patch("investment_agent.dashboard.app.init_db", lambda: db_path):
                client = TestClient(app)
                resp = client.get("/")
                assert resp.status_code == 200
                assert "AI Investment Agent" in resp.text


def test_dashboard_inline_script_parses():
    """Dashboard UI is one inline script — a syntax error bricks the whole page."""
    html = (ROOT / "src/investment_agent/dashboard/templates/dashboard.html").read_text(
        encoding="utf-8"
    )
    assert "<script>" in html
    assert "??" in html  # sanity: template uses nullish coalescing
    assert "?? cb.weekly_soft_progress_pct ||" not in html
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    import subprocess

    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
        fh.write(script)
        script_path = fh.name
    try:
        proc = subprocess.run(
            ["node", "--check", script_path],
            capture_output=True,
            text=True,
        )
    finally:
        Path(script_path).unlink(missing_ok=True)
    assert proc.returncode == 0, proc.stderr


def test_api_summary_empty_db():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        init_db(db_path)

        def fake_connect():
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            return conn

        with patch("investment_agent.dashboard.app.connect", fake_connect):
            with patch("investment_agent.dashboard.app.init_db", lambda: db_path):
                client = TestClient(app)
                resp = client.get("/api/summary")
                assert resp.status_code == 200
                data = resp.json()
                assert data["tradable_cash"] == 15000.0
                assert "goal_pct" in data


def test_dashboard_keeps_six_tabs_and_paper_routes():
    """Funnel UI folds into the existing tabs. Paper routes stay."""
    html = (ROOT / "src/investment_agent/dashboard/templates/dashboard.html").read_text(
        encoding="utf-8"
    )
    for view, label in (
        ("trade", "Ops"),
        ("screen", "Screen"),
        ("review", "Review"),
        ("account", "Account"),
        ("plan", "Plan"),
        ("setup", "Setup"),
    ):
        assert f'data-view="{view}"' in html
        assert label in html
    assert 'id="load-r1000"' in html
    assert 'id="load-datacenter-us"' in html
    assert 'id="view-trade"' in html
    launcher = (ROOT / "scripts/run_dashboard.py").read_text(encoding="utf-8")
    assert 'default="127.0.0.1"' in launcher

    paths = {getattr(route, "path", None) for route in app.routes}
    for path in (
        "/api/ops/health",
        "/api/health",
        "/api/paper/status",
        "/api/paper/scoreboard",
        "/api/paper/shadow",
        "/api/broker/status",
        "/api/execution/armed-plan",
        "/api/execution/pdt",
        "/api/funding-plan",
        "/api/daily-rhythm/prepare-morning",
        "/api/trading-day/status",
        "/api/settings/trading-mode",
        "/api/risk/kill-switch",
    ):
        assert path in paths, path


def test_prepare_morning_keeps_paper_sync_and_funnel_handoff():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        init_db(db_path)

        def fake_connect():
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            return conn

        assessment = {
            "tickers": ["VRT", "AAPL"],
            "special_watch_preset": "datacenter_us",
            "special_watch": ["VRT"],
            "special_watch_included": True,
            "handoff": {"shortlist_size": 30, "stale": False},
        }

        with patch("investment_agent.dashboard.app.connect", fake_connect), patch(
            "investment_agent.dashboard.app.init_db", lambda: db_path
        ), patch(
            "investment_agent.dashboard.app.ingest_lock_active", return_value=False
        ), patch(
            "investment_agent.dashboard.app.ensure_special_watch_for_morning",
            return_value=assessment,
        ), patch(
            "investment_agent.dashboard.app.date_range_for_period",
            return_value=("2026-01-01", "2026-01-14"),
        ), patch(
            "investment_agent.dashboard.app.list_trading_dates",
            return_value=["2026-01-14"],
        ), patch(
            "investment_agent.dashboard.app.run_period_screener",
            return_value={"candidates": []},
        ), patch(
            "investment_agent.dashboard.app.save_screener_run", return_value=7
        ), patch(
            "investment_agent.dashboard.app.build_trading_candidates", return_value=[]
        ), patch(
            "investment_agent.dashboard.app.build_trading_day_status",
            return_value={"verdict": "WAIT"},
        ), patch(
            "investment_agent.dashboard.app.get_daily_rhythm_status",
            return_value={"steps": []},
        ):
            client = TestClient(app)
            mode = client.get("/api/settings/trading-mode")
            assert mode.status_code == 200
            assert mode.json()["mode"] == "paper"
            gate = client.get("/api/settings/day-gate-mode")
            assert gate.status_code == 200
            assert gate.json()["trade_min"] == 60
            assert gate.json()["produce_trade_min"] == 50
            resp = client.post("/api/daily-rhythm/prepare-morning")
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["special_watch_sync"]["ok"] is True
            assert body["special_watch_sync"]["preset"] == "datacenter_us"
            assert body["special_watch_preset"] == "datacenter_us"
            assert body["special_watch_count"] == 1
            assert body["special_watch_included"] is True
            assert body["morning_assessment_count"] == 2
            assert body["overnight_shortlist_size"] == 30
            assert body["overnight_stale"] is False
            assert body["candidate_count"] == 0
            assert "/api/ops/health" in {getattr(route, "path", None) for route in app.routes}
