"""SQLite database schema and helpers (Phase 1 — no Claude)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "agent.db"

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS watchlist (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL UNIQUE,
  sector TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  source TEXT DEFAULT 'manual',
  added_via TEXT DEFAULT 'manual',
  added_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS ohlcv_daily (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  date TEXT NOT NULL,
  open REAL NOT NULL,
  high REAL NOT NULL,
  low REAL NOT NULL,
  close REAL NOT NULL,
  volume INTEGER NOT NULL,
  source TEXT NOT NULL DEFAULT 'finnhub',
  UNIQUE(ticker, date, source)
);

CREATE INDEX IF NOT EXISTS idx_ohlcv_daily_ticker_date
  ON ohlcv_daily(ticker, date);

CREATE TABLE IF NOT EXISTS quotes (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  captured_at TEXT NOT NULL,
  price REAL NOT NULL,
  open REAL,
  high REAL,
  low REAL,
  prev_close REAL,
  source TEXT NOT NULL DEFAULT 'finnhub'
);

CREATE INDEX IF NOT EXISTS idx_quotes_ticker_time
  ON quotes(ticker, captured_at);

CREATE TABLE IF NOT EXISTS quote_snapshots (
  id INTEGER PRIMARY KEY,
  session_date_et TEXT NOT NULL,
  slot TEXT NOT NULL,
  ticker TEXT NOT NULL,
  captured_at TEXT NOT NULL,
  price REAL NOT NULL,
  open REAL,
  high REAL,
  low REAL,
  prev_close REAL,
  source TEXT NOT NULL DEFAULT 'finnhub',
  UNIQUE(session_date_et, slot, ticker)
);

CREATE INDEX IF NOT EXISTS idx_quote_snapshots_session
  ON quote_snapshots(session_date_et, slot);

CREATE TABLE IF NOT EXISTS market_activity_evaluations (
  id INTEGER PRIMARY KEY,
  session_date_et TEXT NOT NULL,
  captured_at TEXT NOT NULL,
  slot TEXT,
  score INTEGER NOT NULL,
  band TEXT NOT NULL,
  allow_trade INTEGER NOT NULL DEFAULT 0,
  bull_gate_ok INTEGER NOT NULL DEFAULT 0,
  exit_alert INTEGER NOT NULL DEFAULT 0,
  components_json TEXT,
  summary TEXT NOT NULL,
  v0_score INTEGER,
  full_score INTEGER,
  full_band TEXT,
  gate_source TEXT,
  component_detail_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_market_activity_session
  ON market_activity_evaluations(session_date_et, captured_at);

CREATE TABLE IF NOT EXISTS confirmation_evaluations (
  id INTEGER PRIMARY KEY,
  session_date_et TEXT NOT NULL,
  captured_at TEXT NOT NULL,
  ticker TEXT NOT NULL,
  rank INTEGER NOT NULL,
  score INTEGER NOT NULL,
  passes INTEGER NOT NULL DEFAULT 0,
  blocked_by_day INTEGER NOT NULL DEFAULT 0,
  components_json TEXT,
  summary TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_confirmation_session
  ON confirmation_evaluations(session_date_et, captured_at);

CREATE TABLE IF NOT EXISTS exceptional_trade_log (
  id INTEGER PRIMARY KEY,
  week_start_pt TEXT NOT NULL,
  session_date_et TEXT NOT NULL,
  ticker TEXT NOT NULL,
  journal_buy_id INTEGER,
  consumed_at TEXT NOT NULL,
  market_activity_score INTEGER,
  market_activity_band TEXT,
  confirmation_score INTEGER,
  notes TEXT,
  FOREIGN KEY (journal_buy_id) REFERENCES trade_journal(id)
);

CREATE INDEX IF NOT EXISTS idx_exceptional_trade_week
  ON exceptional_trade_log(week_start_pt);

CREATE TABLE IF NOT EXISTS decision_attribution_log (
  id INTEGER PRIMARY KEY,
  session_date_et TEXT NOT NULL,
  captured_at TEXT NOT NULL,
  event_type TEXT NOT NULL,
  ticker TEXT,
  proposal_id INTEGER,
  market_activity_score INTEGER,
  market_activity_band TEXT,
  confirmation_score INTEGER,
  confirmation_passes INTEGER,
  authorization_outcome TEXT NOT NULL,
  human_verdict TEXT,
  human_rejection_reason TEXT,
  detail_json TEXT,
  FOREIGN KEY (proposal_id) REFERENCES trade_proposals(id)
);

CREATE INDEX IF NOT EXISTS idx_decision_attribution_session
  ON decision_attribution_log(session_date_et, event_type);

CREATE TABLE IF NOT EXISTS macro_snapshots (
  id INTEGER PRIMARY KEY,
  captured_at TEXT NOT NULL,
  series_id TEXT NOT NULL,
  value REAL NOT NULL,
  observation_date TEXT NOT NULL,
  UNIQUE(series_id, observation_date)
);

CREATE TABLE IF NOT EXISTS ticker_metrics (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  computed_at TEXT NOT NULL,
  adv_dollar REAL,
  avg_range_pct REAL,
  liquidity_cap REAL,
  last_close REAL,
  last_quote REAL,
  meets_liquidity_min INTEGER NOT NULL DEFAULT 0,
  near_swing_target INTEGER NOT NULL DEFAULT 0,
  UNIQUE(ticker, computed_at)
);

CREATE TABLE IF NOT EXISTS ingest_log (
  id INTEGER PRIMARY KEY,
  run_at TEXT NOT NULL DEFAULT (datetime('now')),
  component TEXT NOT NULL,
  status TEXT NOT NULL,
  detail TEXT
);

CREATE TABLE IF NOT EXISTS regime_snapshots (
  id INTEGER PRIMARY KEY,
  captured_at TEXT NOT NULL UNIQUE,
  spy_change_pct REAL NOT NULL,
  dia_change_pct REAL NOT NULL,
  qqq_change_pct REAL NOT NULL,
  all_indices_down INTEGER NOT NULL DEFAULT 0,
  block_new_longs INTEGER NOT NULL DEFAULT 0,
  summary TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS jar_balances (
  jar_type TEXT PRIMARY KEY,
  balance REAL NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sweep_history (
  id INTEGER PRIMARY KEY,
  month_key TEXT NOT NULL UNIQUE,
  realized_net REAL NOT NULL,
  management_amount REAL NOT NULL,
  tax_amount REAL NOT NULL,
  tax_rate REAL NOT NULL,
  applied_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS queue_items (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'watching',
  suggested_size REAL,
  entry_price REAL,
  target_price REAL,
  stop_price REAL,
  avg_range_pct REAL,
  liquidity_cap REAL,
  thesis_summary TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_queue_items_ticker_state
  ON queue_items(ticker, state);

CREATE TABLE IF NOT EXISTS trade_journal (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  side TEXT NOT NULL CHECK(side IN ('BUY', 'SELL')),
  shares REAL NOT NULL,
  price REAL NOT NULL,
  fee REAL NOT NULL DEFAULT 7.0,
  executed_at TEXT NOT NULL,
  notes TEXT,
  queue_id INTEGER,
  proposal_id INTEGER,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  FOREIGN KEY (queue_id) REFERENCES queue_items(id),
  FOREIGN KEY (proposal_id) REFERENCES trade_proposals(id)
);

CREATE INDEX IF NOT EXISTS idx_trade_journal_executed
  ON trade_journal(executed_at);

CREATE TABLE IF NOT EXISTS price_alerts (
  id INTEGER PRIMARY KEY,
  queue_id INTEGER,
  ticker TEXT NOT NULL,
  alert_type TEXT NOT NULL,
  entry_price REAL,
  current_price REAL,
  target_price REAL,
  stop_price REAL,
  pnl_pct REAL,
  message TEXT NOT NULL,
  acknowledged INTEGER NOT NULL DEFAULT 0,
  alert_date TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  FOREIGN KEY (queue_id) REFERENCES queue_items(id)
);

CREATE INDEX IF NOT EXISTS idx_price_alerts_active
  ON price_alerts(acknowledged, alert_date, ticker);

CREATE TABLE IF NOT EXISTS learning_reports (
  id INTEGER PRIMARY KEY,
  report_date TEXT NOT NULL UNIQUE,
  generated_at TEXT NOT NULL,
  payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS screener_runs (
  id INTEGER PRIMARY KEY,
  run_type TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  params_json TEXT NOT NULL,
  summary_json TEXT,
  status TEXT NOT NULL DEFAULT 'running'
);

CREATE TABLE IF NOT EXISTS period_screener_hits (
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL,
  ticker TEXT NOT NULL,
  hit_date TEXT NOT NULL,
  predicted_range_pct REAL,
  actual_range_pct REAL,
  simulated_outcome TEXT,
  would_screen INTEGER NOT NULL DEFAULT 1,
  days_screened INTEGER NOT NULL DEFAULT 0,
  hit_rate_pct REAL,
  score REAL,
  FOREIGN KEY (run_id) REFERENCES screener_runs(id)
);

CREATE INDEX IF NOT EXISTS idx_period_hits_run
  ON period_screener_hits(run_id, score DESC);

CREATE TABLE IF NOT EXISTS rank_snapshots (
  id INTEGER PRIMARY KEY,
  snapshot_date TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  ranked_json TEXT NOT NULL,
  top_n INTEGER NOT NULL DEFAULT 20
);

CREATE TABLE IF NOT EXISTS close_reports (
  id INTEGER PRIMARY KEY,
  report_date TEXT NOT NULL,
  report_type TEXT NOT NULL CHECK(report_type IN ('daily', 'weekly')),
  generated_at TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  UNIQUE(report_date, report_type)
);

CREATE TABLE IF NOT EXISTS operator_day_log (
  id INTEGER PRIMARY KEY,
  session_date_et TEXT NOT NULL UNIQUE,
  outcome TEXT NOT NULL CHECK(outcome IN (
    'TRADED', 'NO_TRADE_SYSTEM', 'PASS_NO_SETUP', 'NO_TRADE_OPERATOR', 'ATTENDED_ONLY'
  )),
  source TEXT NOT NULL CHECK(source IN ('auto_eod', 'auto_journal', 'manual')),
  market_activity_score INTEGER,
  market_activity_band TEXT,
  allow_trade INTEGER,
  top_pick_ticker TEXT,
  journal_trade_count INTEGER NOT NULL DEFAULT 0,
  notes TEXT,
  recorded_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_operator_day_log_session
  ON operator_day_log(session_date_et DESC);

CREATE TABLE IF NOT EXISTS news_headlines (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  headline_hash TEXT NOT NULL,
  published_at TEXT NOT NULL,
  headline TEXT NOT NULL,
  summary TEXT,
  source TEXT,
  url TEXT,
  ingested_at TEXT NOT NULL,
  UNIQUE(ticker, headline_hash)
);

CREATE INDEX IF NOT EXISTS idx_news_ticker_time
  ON news_headlines(ticker, published_at);

CREATE TABLE IF NOT EXISTS trade_proposals (
  id INTEGER PRIMARY KEY,
  proposal_uuid TEXT NOT NULL UNIQUE,
  strategy_version TEXT NOT NULL,
  model_version TEXT NOT NULL,
  created_at TEXT NOT NULL,
  valid_until TEXT,
  session_date_et TEXT NOT NULL,
  ticker TEXT NOT NULL,
  direction TEXT NOT NULL DEFAULT 'long',
  opportunity_score REAL NOT NULL,
  factor_scores_json TEXT NOT NULL,
  plan_json TEXT NOT NULL,
  risk_verdict TEXT NOT NULL,
  risk_checks_json TEXT NOT NULL,
  risk_rejection_reason TEXT,
  human_verdict TEXT,
  human_rejection_reason TEXT,
  human_approved_at TEXT,
  explanation TEXT,
  explanation_short TEXT,
  status TEXT NOT NULL,
  journal_buy_id INTEGER,
  journal_sell_id INTEGER,
  outcome_net_pnl REAL,
  outcome_exit_reason TEXT,
  FOREIGN KEY (journal_buy_id) REFERENCES trade_journal(id),
  FOREIGN KEY (journal_sell_id) REFERENCES trade_journal(id)
);

CREATE INDEX IF NOT EXISTS idx_trade_proposals_session
  ON trade_proposals(session_date_et, status);

CREATE TABLE IF NOT EXISTS ai_explanation_cache (
  id INTEGER PRIMARY KEY,
  cache_key TEXT NOT NULL UNIQUE,
  ticker TEXT NOT NULL,
  session_date_et TEXT NOT NULL,
  headline_hash TEXT NOT NULL,
  model_version TEXT NOT NULL,
  explanation TEXT NOT NULL,
  explanation_short TEXT NOT NULL,
  ai_confidence REAL NOT NULL DEFAULT 0,
  news_sentiment REAL,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ai_cache_session
  ON ai_explanation_cache(session_date_et, model_version);

CREATE TABLE IF NOT EXISTS broker_accounts (
  id INTEGER PRIMARY KEY,
  broker TEXT NOT NULL DEFAULT 'robinhood',
  external_account_id TEXT NOT NULL,
  label TEXT,
  is_paper INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  nickname TEXT,
  account_type TEXT,
  is_agentic INTEGER,
  is_default INTEGER,
  account_last4 TEXT,
  UNIQUE(broker, external_account_id)
);

CREATE TABLE IF NOT EXISTS broker_balances (
  id INTEGER PRIMARY KEY,
  broker_account_id INTEGER NOT NULL,
  captured_at TEXT NOT NULL,
  session_date_et TEXT NOT NULL,
  equity REAL NOT NULL,
  cash REAL NOT NULL,
  buying_power REAL,
  portfolio_value REAL,
  settled_cash REAL,
  unsettled_cash REAL,
  snapshot_as_of TEXT,
  raw_json TEXT,
  FOREIGN KEY (broker_account_id) REFERENCES broker_accounts(id)
);

CREATE INDEX IF NOT EXISTS idx_broker_balances_session
  ON broker_balances(session_date_et DESC, captured_at DESC);

CREATE TABLE IF NOT EXISTS broker_positions (
  id INTEGER PRIMARY KEY,
  broker_account_id INTEGER NOT NULL,
  captured_at TEXT NOT NULL,
  session_date_et TEXT NOT NULL,
  ticker TEXT NOT NULL,
  qty REAL NOT NULL,
  avg_cost REAL,
  market_value REAL,
  last_price REAL,
  day_return_dollars REAL,
  day_return_pct REAL,
  total_return_dollars REAL,
  total_return_pct REAL,
  raw_json TEXT,
  FOREIGN KEY (broker_account_id) REFERENCES broker_accounts(id)
);

CREATE INDEX IF NOT EXISTS idx_broker_positions_session
  ON broker_positions(session_date_et, ticker);

CREATE TABLE IF NOT EXISTS broker_orders (
  id INTEGER PRIMARY KEY,
  broker_account_id INTEGER NOT NULL,
  external_order_id TEXT NOT NULL,
  session_date_et TEXT,
  ticker TEXT NOT NULL,
  side TEXT NOT NULL,
  order_type TEXT,
  status TEXT NOT NULL,
  limit_price REAL,
  stop_price REAL,
  qty REAL,
  filled_qty REAL,
  avg_fill_price REAL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  raw_json TEXT,
  UNIQUE(broker_account_id, external_order_id),
  FOREIGN KEY (broker_account_id) REFERENCES broker_accounts(id)
);

CREATE TABLE IF NOT EXISTS broker_fills (
  id INTEGER PRIMARY KEY,
  broker_account_id INTEGER NOT NULL,
  external_fill_id TEXT NOT NULL,
  external_order_id TEXT,
  session_date_et TEXT NOT NULL,
  ticker TEXT NOT NULL,
  side TEXT NOT NULL,
  qty REAL NOT NULL,
  price REAL NOT NULL,
  fee REAL NOT NULL DEFAULT 0,
  filled_at TEXT NOT NULL,
  raw_json TEXT,
  UNIQUE(broker_account_id, external_fill_id),
  FOREIGN KEY (broker_account_id) REFERENCES broker_accounts(id)
);

CREATE INDEX IF NOT EXISTS idx_broker_fills_session
  ON broker_fills(session_date_et, ticker);

CREATE TABLE IF NOT EXISTS broker_value_history (
  id INTEGER PRIMARY KEY,
  broker_account_id INTEGER NOT NULL,
  ts TEXT NOT NULL,
  portfolio_value REAL NOT NULL,
  snapshot_as_of TEXT,
  FOREIGN KEY (broker_account_id) REFERENCES broker_accounts(id),
  UNIQUE(broker_account_id, ts)
);

CREATE INDEX IF NOT EXISTS idx_broker_value_history_ts
  ON broker_value_history(broker_account_id, ts);

CREATE TABLE IF NOT EXISTS armed_plans (
  id INTEGER PRIMARY KEY,
  plan_uuid TEXT NOT NULL UNIQUE,
  session_date_et TEXT NOT NULL,
  allocation_mode TEXT NOT NULL DEFAULT 'single_top1',
  status TEXT NOT NULL,
  day_gate_mode TEXT,
  allow_trade INTEGER,
  ma_score INTEGER,
  equity_snapshot REAL,
  pdt_cap INTEGER,
  pdt_used INTEGER,
  arm_deadline_et TEXT,
  fill_deadline_et TEXT NOT NULL DEFAULT '12:30',
  payload_json TEXT NOT NULL,
  notes TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_armed_plans_session
  ON armed_plans(session_date_et, status);

CREATE TABLE IF NOT EXISTS pdt_day_trades (
  id INTEGER PRIMARY KEY,
  session_date_et TEXT NOT NULL UNIQUE,
  week_start_et TEXT NOT NULL,
  ticker TEXT NOT NULL,
  equity_at_trade REAL NOT NULL,
  cap_at_trade INTEGER NOT NULL,
  broker_fill_id TEXT,
  notes TEXT,
  recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pdt_day_trades_week
  ON pdt_day_trades(week_start_et);
"""

MIGRATION_SQL = """
-- Phase 7 watchlist columns (idempotent via try/ignore in Python)
"""

BROKER_EXECUTION_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS broker_accounts (
  id INTEGER PRIMARY KEY,
  broker TEXT NOT NULL DEFAULT 'robinhood',
  external_account_id TEXT NOT NULL,
  label TEXT,
  is_paper INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  nickname TEXT,
  account_type TEXT,
  is_agentic INTEGER,
  is_default INTEGER,
  account_last4 TEXT,
  UNIQUE(broker, external_account_id)
);
CREATE TABLE IF NOT EXISTS broker_balances (
  id INTEGER PRIMARY KEY,
  broker_account_id INTEGER NOT NULL,
  captured_at TEXT NOT NULL,
  session_date_et TEXT NOT NULL,
  equity REAL NOT NULL,
  cash REAL NOT NULL,
  buying_power REAL,
  portfolio_value REAL,
  settled_cash REAL,
  unsettled_cash REAL,
  snapshot_as_of TEXT,
  raw_json TEXT,
  FOREIGN KEY (broker_account_id) REFERENCES broker_accounts(id)
);
CREATE INDEX IF NOT EXISTS idx_broker_balances_session
  ON broker_balances(session_date_et DESC, captured_at DESC);
CREATE TABLE IF NOT EXISTS broker_positions (
  id INTEGER PRIMARY KEY,
  broker_account_id INTEGER NOT NULL,
  captured_at TEXT NOT NULL,
  session_date_et TEXT NOT NULL,
  ticker TEXT NOT NULL,
  qty REAL NOT NULL,
  avg_cost REAL,
  market_value REAL,
  last_price REAL,
  day_return_dollars REAL,
  day_return_pct REAL,
  total_return_dollars REAL,
  total_return_pct REAL,
  raw_json TEXT,
  FOREIGN KEY (broker_account_id) REFERENCES broker_accounts(id)
);
CREATE INDEX IF NOT EXISTS idx_broker_positions_session
  ON broker_positions(session_date_et, ticker);
CREATE TABLE IF NOT EXISTS broker_orders (
  id INTEGER PRIMARY KEY,
  broker_account_id INTEGER NOT NULL,
  external_order_id TEXT NOT NULL,
  session_date_et TEXT,
  ticker TEXT NOT NULL,
  side TEXT NOT NULL,
  order_type TEXT,
  status TEXT NOT NULL,
  limit_price REAL,
  stop_price REAL,
  qty REAL,
  filled_qty REAL,
  avg_fill_price REAL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  raw_json TEXT,
  UNIQUE(broker_account_id, external_order_id),
  FOREIGN KEY (broker_account_id) REFERENCES broker_accounts(id)
);
CREATE TABLE IF NOT EXISTS broker_fills (
  id INTEGER PRIMARY KEY,
  broker_account_id INTEGER NOT NULL,
  external_fill_id TEXT NOT NULL,
  external_order_id TEXT,
  session_date_et TEXT NOT NULL,
  ticker TEXT NOT NULL,
  side TEXT NOT NULL,
  qty REAL NOT NULL,
  price REAL NOT NULL,
  fee REAL NOT NULL DEFAULT 0,
  filled_at TEXT NOT NULL,
  raw_json TEXT,
  UNIQUE(broker_account_id, external_fill_id),
  FOREIGN KEY (broker_account_id) REFERENCES broker_accounts(id)
);
CREATE INDEX IF NOT EXISTS idx_broker_fills_session
  ON broker_fills(session_date_et, ticker);
CREATE TABLE IF NOT EXISTS broker_value_history (
  id INTEGER PRIMARY KEY,
  broker_account_id INTEGER NOT NULL,
  ts TEXT NOT NULL,
  portfolio_value REAL NOT NULL,
  snapshot_as_of TEXT,
  FOREIGN KEY (broker_account_id) REFERENCES broker_accounts(id),
  UNIQUE(broker_account_id, ts)
);
CREATE INDEX IF NOT EXISTS idx_broker_value_history_ts
  ON broker_value_history(broker_account_id, ts);
CREATE TABLE IF NOT EXISTS armed_plans (
  id INTEGER PRIMARY KEY,
  plan_uuid TEXT NOT NULL UNIQUE,
  session_date_et TEXT NOT NULL,
  allocation_mode TEXT NOT NULL DEFAULT 'single_top1',
  status TEXT NOT NULL,
  day_gate_mode TEXT,
  allow_trade INTEGER,
  ma_score INTEGER,
  equity_snapshot REAL,
  pdt_cap INTEGER,
  pdt_used INTEGER,
  arm_deadline_et TEXT,
  fill_deadline_et TEXT NOT NULL DEFAULT '12:30',
  payload_json TEXT NOT NULL,
  notes TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_armed_plans_session
  ON armed_plans(session_date_et, status);
CREATE TABLE IF NOT EXISTS pdt_day_trades (
  id INTEGER PRIMARY KEY,
  session_date_et TEXT NOT NULL UNIQUE,
  week_start_et TEXT NOT NULL,
  ticker TEXT NOT NULL,
  equity_at_trade REAL NOT NULL,
  cap_at_trade INTEGER NOT NULL,
  broker_fill_id TEXT,
  notes TEXT,
  recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pdt_day_trades_week
  ON pdt_day_trades(week_start_et);
"""


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _ensure_robinhood_mirror_columns(conn: sqlite3.Connection) -> None:
    """Add Robinhood mirror columns on databases created before the snapshot schema."""
    names = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "broker_accounts" in names:
        for column, ddl in (
            ("nickname", "TEXT"),
            ("account_type", "TEXT"),
            ("is_agentic", "INTEGER"),
            ("is_default", "INTEGER"),
            ("account_last4", "TEXT"),
        ):
            _ensure_column(conn, "broker_accounts", column, ddl)
    if "broker_balances" in names:
        for column, ddl in (
            ("portfolio_value", "REAL"),
            ("settled_cash", "REAL"),
            ("unsettled_cash", "REAL"),
            ("snapshot_as_of", "TEXT"),
        ):
            _ensure_column(conn, "broker_balances", column, ddl)
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_broker_balances_as_of
              ON broker_balances(broker_account_id, snapshot_as_of)
              WHERE snapshot_as_of IS NOT NULL
            """
        )
    if "broker_positions" in names:
        for column, ddl in (
            ("last_price", "REAL"),
            ("day_return_dollars", "REAL"),
            ("day_return_pct", "REAL"),
            ("total_return_dollars", "REAL"),
            ("total_return_pct", "REAL"),
        ):
            _ensure_column(conn, "broker_positions", column, ddl)
    if "broker_orders" in names:
        _ensure_column(conn, "broker_orders", "avg_fill_price", "REAL")
    if "broker_accounts" in names and "broker_value_history" not in names:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS broker_value_history (
              id INTEGER PRIMARY KEY,
              broker_account_id INTEGER NOT NULL,
              ts TEXT NOT NULL,
              portfolio_value REAL NOT NULL,
              snapshot_as_of TEXT,
              FOREIGN KEY (broker_account_id) REFERENCES broker_accounts(id),
              UNIQUE(broker_account_id, ts)
            );
            CREATE INDEX IF NOT EXISTS idx_broker_value_history_ts
              ON broker_value_history(broker_account_id, ts);
            """
        )


def _migrate_market_activity_scores(conn: sqlite3.Connection) -> None:
    """Add shadow-score columns. Safe to run more than once. Does not rewrite rows."""
    found = conn.execute(
        """
        SELECT name FROM sqlite_master
        WHERE type = 'table' AND name = 'market_activity_evaluations'
        """
    ).fetchone()
    if not found:
        return
    cols = {row[1] for row in conn.execute("PRAGMA table_info(market_activity_evaluations)")}
    additions = (
        ("v0_score", "INTEGER"),
        ("full_score", "INTEGER"),
        ("full_band", "TEXT"),
        ("gate_source", "TEXT"),
        ("component_detail_json", "TEXT"),
    )
    for name, col_type in additions:
        if name not in cols:
            conn.execute(
                f"ALTER TABLE market_activity_evaluations ADD COLUMN {name} {col_type}"
            )


def _apply_migrations(conn: sqlite3.Connection) -> None:
    _migrate_market_activity_scores(conn)
    all_tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    if "news_headlines" not in all_tables:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS news_headlines (
              id INTEGER PRIMARY KEY,
              ticker TEXT NOT NULL,
              headline_hash TEXT NOT NULL,
              published_at TEXT NOT NULL,
              headline TEXT NOT NULL,
              summary TEXT,
              source TEXT,
              url TEXT,
              ingested_at TEXT NOT NULL,
              UNIQUE(ticker, headline_hash)
            );
            CREATE INDEX IF NOT EXISTS idx_news_ticker_time
              ON news_headlines(ticker, published_at);
            """
        )
    if "trade_proposals" not in all_tables:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS trade_proposals (
              id INTEGER PRIMARY KEY,
              proposal_uuid TEXT NOT NULL UNIQUE,
              strategy_version TEXT NOT NULL,
              model_version TEXT NOT NULL,
              created_at TEXT NOT NULL,
              valid_until TEXT,
              session_date_et TEXT NOT NULL,
              ticker TEXT NOT NULL,
              direction TEXT NOT NULL DEFAULT 'long',
              opportunity_score REAL NOT NULL,
              factor_scores_json TEXT NOT NULL,
              plan_json TEXT NOT NULL,
              risk_verdict TEXT NOT NULL,
              risk_checks_json TEXT NOT NULL,
              risk_rejection_reason TEXT,
              human_verdict TEXT,
              human_rejection_reason TEXT,
              human_approved_at TEXT,
              explanation TEXT,
              explanation_short TEXT,
              status TEXT NOT NULL,
              journal_buy_id INTEGER,
              journal_sell_id INTEGER,
              outcome_net_pnl REAL,
              outcome_exit_reason TEXT,
              FOREIGN KEY (journal_buy_id) REFERENCES trade_journal(id),
              FOREIGN KEY (journal_sell_id) REFERENCES trade_journal(id)
            );
            CREATE INDEX IF NOT EXISTS idx_trade_proposals_session
              ON trade_proposals(session_date_et, status);
            """
        )
    if "ai_explanation_cache" not in all_tables:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS ai_explanation_cache (
              id INTEGER PRIMARY KEY,
              cache_key TEXT NOT NULL UNIQUE,
              ticker TEXT NOT NULL,
              session_date_et TEXT NOT NULL,
              headline_hash TEXT NOT NULL,
              model_version TEXT NOT NULL,
              explanation TEXT NOT NULL,
              explanation_short TEXT NOT NULL,
              ai_confidence REAL NOT NULL DEFAULT 0,
              news_sentiment REAL,
              created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_ai_cache_session
              ON ai_explanation_cache(session_date_et, model_version);
            """
        )
    if "trade_journal" in all_tables:
        journal_cols = {row[1] for row in conn.execute("PRAGMA table_info(trade_journal)")}
        if "proposal_id" not in journal_cols:
            conn.execute(
                "ALTER TABLE trade_journal ADD COLUMN proposal_id INTEGER "
                "REFERENCES trade_proposals(id)"
            )
    if "operator_day_log" not in all_tables:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS operator_day_log (
              id INTEGER PRIMARY KEY,
              session_date_et TEXT NOT NULL UNIQUE,
              outcome TEXT NOT NULL CHECK(outcome IN (
                'TRADED', 'NO_TRADE_SYSTEM', 'PASS_NO_SETUP',
                'NO_TRADE_OPERATOR', 'ATTENDED_ONLY'
              )),
              source TEXT NOT NULL CHECK(source IN ('auto_eod', 'auto_journal', 'manual')),
              market_activity_score INTEGER,
              market_activity_band TEXT,
              allow_trade INTEGER,
              top_pick_ticker TEXT,
              journal_trade_count INTEGER NOT NULL DEFAULT 0,
              notes TEXT,
              recorded_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_operator_day_log_session
              ON operator_day_log(session_date_et DESC);
            """
        )
    if "pdt_day_trades" not in all_tables or "armed_plans" not in all_tables:
        conn.executescript(BROKER_EXECUTION_TABLES_SQL)
    if "paper_accounts" not in all_tables:
        from investment_agent.execution.paper_ledger import PAPER_TABLES_SQL

        conn.executescript(PAPER_TABLES_SQL)
    if "ops_audit_log" not in all_tables:
        from investment_agent.execution.ops_audit import OPS_AUDIT_SQL

        conn.executescript(OPS_AUDIT_SQL)
    from investment_agent.rolling_watchlist import ensure_watchlist_schema
    from investment_agent.counterfactual_near_miss import ensure_counterfactual_schema
    from investment_agent.e4_trend_shadow import ensure_e4_schema

    ensure_watchlist_schema(conn)
    ensure_counterfactual_schema(conn)
    ensure_e4_schema(conn)
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='watchlist'"
        )
    }
    _ensure_robinhood_mirror_columns(conn)
    if "watchlist" not in tables:
        return
    cols = {row[1] for row in conn.execute("PRAGMA table_info(watchlist)")}
    if "source" not in cols:
        conn.execute("ALTER TABLE watchlist ADD COLUMN source TEXT DEFAULT 'manual'")
    if "added_via" not in cols:
        conn.execute("ALTER TABLE watchlist ADD COLUMN added_via TEXT DEFAULT 'manual'")


def connect(db_path: Path | None = None, *, timeout: float = 60.0) -> sqlite3.Connection:
    """Open SQLite. ``timeout`` is how many seconds to wait on a locked database.

    The default is 60s for dashboard and ingest. The paper worker passes a
    shorter wait so its 60s loop can skip a tick instead of stalling.
    """
    path = db_path or DEFAULT_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    _apply_migrations(conn)
    return conn


def init_db(db_path: Path | None = None) -> Path:
    path = db_path or DEFAULT_DB_PATH
    with connect(path) as conn:
        conn.executescript(SCHEMA_SQL)
        _apply_migrations(conn)
        conn.commit()
    return path


def upsert_watchlist(conn: sqlite3.Connection, tickers: list[str]) -> None:
    from investment_agent.watchlist import upsert_tickers

    upsert_tickers(conn, tickers, source="ingest", added_via="run_ingest")


def insert_ohlcv_rows(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    count = 0
    for row in rows:
        conn.execute(
            """
            INSERT OR REPLACE INTO ohlcv_daily
              (ticker, date, open, high, low, close, volume, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["ticker"],
                row["date"],
                row["open"],
                row["high"],
                row["low"],
                row["close"],
                row["volume"],
                row.get("source", "finnhub"),
            ),
        )
        count += 1
    return count


def get_max_ohlcv_date(conn: sqlite3.Connection, ticker: str) -> str | None:
    row = conn.execute(
        "SELECT MAX(date) AS d FROM ohlcv_daily WHERE ticker = ?",
        (ticker.upper(),),
    ).fetchone()
    return row["d"] if row and row["d"] else None


def insert_quote(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO quotes
          (ticker, captured_at, price, open, high, low, prev_close, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row["ticker"],
            row["captured_at"],
            row["price"],
            row.get("open"),
            row.get("high"),
            row.get("low"),
            row.get("prev_close"),
            row.get("source", "finnhub"),
        ),
    )


def insert_macro(
    conn: sqlite3.Connection,
    series_id: str,
    observation_date: str,
    value: float,
    captured_at: str,
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO macro_snapshots
          (captured_at, series_id, value, observation_date)
        VALUES (?, ?, ?, ?)
        """,
        (captured_at, series_id, value, observation_date),
    )


def insert_ticker_metrics(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO ticker_metrics
          (ticker, computed_at, adv_dollar, avg_range_pct, liquidity_cap,
           last_close, last_quote, meets_liquidity_min, near_swing_target)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row["ticker"],
            row["computed_at"],
            row["adv_dollar"],
            row["avg_range_pct"],
            row["liquidity_cap"],
            row["last_close"],
            row["last_quote"],
            1 if row["meets_liquidity_min"] else 0,
            1 if row["near_swing_target"] else 0,
        ),
    )


def get_active_watchlist(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT ticker FROM watchlist WHERE active = 1 ORDER BY ticker"
    ).fetchall()
    return [row["ticker"] for row in rows]


def get_ohlcv_bars(
    conn: sqlite3.Connection,
    ticker: str,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int | None = None,
) -> list[sqlite3.Row]:
    """Daily OHLCV rows for a ticker, sorted ascending by date."""
    clauses = ["ticker = ?"]
    params: list[Any] = [ticker.upper()]
    if start_date:
        clauses.append("date >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("date <= ?")
        params.append(end_date)
    sql = f"""
        SELECT ticker, date, open, high, low, close, volume, source
        FROM ohlcv_daily
        WHERE {' AND '.join(clauses)}
        ORDER BY date ASC
    """
    if limit is not None:
        sql = f"""
            SELECT * FROM (
                SELECT ticker, date, open, high, low, close, volume, source
                FROM ohlcv_daily
                WHERE {' AND '.join(clauses)}
                ORDER BY date DESC
                LIMIT ?
            ) sub ORDER BY date ASC
        """
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def get_ohlcv_coverage(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT ticker,
               MIN(date) AS first_date,
               MAX(date) AS last_date,
               COUNT(*) AS bar_count
        FROM ohlcv_daily
        GROUP BY ticker
        ORDER BY ticker
        """
    ).fetchall()
    return [dict(row) for row in rows]


def log_ingest(
    conn: sqlite3.Connection, component: str, status: str, detail: str = ""
) -> None:
    conn.execute(
        "INSERT INTO ingest_log (component, status, detail) VALUES (?, ?, ?)",
        (component, status, detail),
    )


def insert_regime_snapshot(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO regime_snapshots
          (captured_at, spy_change_pct, dia_change_pct, qqq_change_pct,
           all_indices_down, block_new_longs, summary)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row["captured_at"],
            row["spy_change_pct"],
            row["dia_change_pct"],
            row["qqq_change_pct"],
            1 if row["all_indices_down"] else 0,
            1 if row["block_new_longs"] else 0,
            row["summary"],
        ),
    )


def insert_news_headline(conn: sqlite3.Connection, row: dict[str, Any]) -> bool:
    """Insert headline if new; return True when a row was inserted."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO news_headlines
          (ticker, headline_hash, published_at, headline, summary, source, url, ingested_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row["ticker"].upper(),
            row["headline_hash"],
            row["published_at"],
            row["headline"],
            row.get("summary"),
            row.get("source"),
            row.get("url"),
            row["ingested_at"],
        ),
    )
    return cur.rowcount > 0


def list_news_headlines(
    conn: sqlite3.Connection,
    ticker: str,
    *,
    since_iso: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    sym = ticker.upper()
    if since_iso:
        rows = conn.execute(
            """
            SELECT ticker, headline_hash, published_at, headline, summary, source, url, ingested_at
            FROM news_headlines
            WHERE ticker = ? AND published_at >= ?
            ORDER BY published_at DESC
            LIMIT ?
            """,
            (sym, since_iso, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT ticker, headline_hash, published_at, headline, summary, source, url, ingested_at
            FROM news_headlines
            WHERE ticker = ?
            ORDER BY published_at DESC
            LIMIT ?
            """,
            (sym, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def purge_news_older_than(conn: sqlite3.Connection, cutoff_iso: str) -> int:
    cur = conn.execute(
        "DELETE FROM news_headlines WHERE published_at < ?",
        (cutoff_iso,),
    )
    return int(cur.rowcount)
