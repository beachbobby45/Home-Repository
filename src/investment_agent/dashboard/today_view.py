"""Today panel and the header freshness guard. Display only.

Reads stored rows and the clocks already on disk. Does not place an order,
change a threshold, arm a plan, or write the database.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from investment_agent.account import (
    DAY_GATE_CONTEXT_ONLY,
    DAY_GATE_HARD_VETO,
    DAY_GATE_PRODUCE,
    get_day_gate_mode,
    latest_vix,
)
from investment_agent.daily_rhythm import ingest_schedule_installed
from investment_agent.dashboard.readouts import (
    PAPER_WINDOW_SINCE,
    falling_knife_status,
    honest_vs_stored,
    settled_cash_readout,
    top3_why,
    why_no_fill,
)
from investment_agent.execution.go_live import FILL_PROGRESS_TARGET, MIN_FILLS
from investment_agent.execution.market_calendar import is_trading_day
from investment_agent.execution.paper_ledger import ACCOUNT_GATE
from investment_agent.execution.pdt_guard import week_monday_et
from investment_agent.market_activity import (
    PRODUCE_TRADE_MIN,
    TRADE_MIN,
    authorize_trade,
    band_for_score,
    extreme_panic_state,
    index_intraday_moves,
    market_context_delta,
    market_reading_label,
    spy_20d_return_pct,
)
from investment_agent.risk_engine import is_kill_switch_active
from investment_agent.screen_actions import ACTION_PERIOD_SCREENER, get_screen_action_status
from investment_agent.version import __version__
from investment_agent.watchlist import compute_data_freshness

ET = ZoneInfo("America/New_York")
MARKET_OPEN = time(9, 30)
MARKET_CLOSE = time(16, 0)
QUOTE_MAX_AGE = timedelta(minutes=15)
# Outside regular hours a quote is current when it falls in the last
# session, allowing this long before the 16:00 ET close for a late print.
CLOSE_BUFFER = timedelta(minutes=90)
RESTART_COMMAND = "./scripts/hard_restart_dashboard_mac.sh"
_VERSION_RE = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']', re.M)


def _now_et() -> datetime:
    return datetime.now(ET)


def _as_et(value: datetime, *, naive: str = "utc") -> datetime:
    if value.tzinfo is None:
        if naive == "et":
            return value.replace(tzinfo=ET)
        return value.replace(tzinfo=timezone.utc).astimezone(ET)
    return value.astimezone(ET)


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _as_et(value)
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _as_et(parsed)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _as_et(value).replace(microsecond=0).isoformat()


def _fmt_et(value: datetime) -> str:
    local = _as_et(value)
    hour = local.hour % 12 or 12
    ampm = "AM" if local.hour < 12 else "PM"
    return f"{local.strftime('%A, %b')} {local.day}, {hour}:{local.minute:02d} {ampm} ET"


def previous_trading_day(day: date) -> date:
    cursor = day - timedelta(days=1)
    while not is_trading_day(cursor):
        cursor -= timedelta(days=1)
    return cursor


def in_market_hours(now: datetime) -> bool:
    local = _as_et(now, naive="et")
    if not is_trading_day(local.date()):
        return False
    current = local.time()
    return MARKET_OPEN <= current < MARKET_CLOSE


def last_completed_close(now: datetime) -> datetime:
    """Most recent regular-session close at or before ``now``."""
    local = _as_et(now, naive="et")
    if is_trading_day(local.date()) and local.time() >= MARKET_CLOSE:
        session = local.date()
    else:
        session = previous_trading_day(local.date())
    return datetime.combine(session, MARKET_CLOSE, tzinfo=ET)


def read_code_version(path: Path | None = None) -> str | None:
    """Version written in ``version.py`` on disk, not the imported copy."""
    target = path
    if target is None:
        from investment_agent import version as version_module

        target = Path(version_module.__file__).resolve()
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return None
    match = _VERSION_RE.search(text)
    return match.group(1) if match else None


def _quote_warning(now: datetime, quote: datetime | None) -> str | None:
    if quote is None:
        return "No quotes are stored."
    local_now = _as_et(now, naive="et")
    local_quote = _as_et(quote)
    if in_market_hours(local_now):
        age = local_now - local_quote
        if age > QUOTE_MAX_AGE:
            minutes = max(int(age.total_seconds() // 60), 0)
            return (
                f"Quotes are {minutes} minutes old. "
                "During market hours they should be under 15 minutes."
            )
        return None
    close = last_completed_close(local_now)
    if local_quote < close - CLOSE_BUFFER:
        return (
            f"Newest quote is before the last session close ({_fmt_et(close)}) "
            "by more than the 90-minute buffer."
        )
    return None


def _metrics_limit(now: datetime) -> date:
    local = _as_et(now, naive="et")
    ref = local.date() if is_trading_day(local.date()) else previous_trading_day(local.date())
    return previous_trading_day(ref)


def _metrics_warning(now: datetime, metrics_at: datetime | None) -> str | None:
    oldest_ok = _metrics_limit(now)
    if metrics_at is None:
        return "No metrics are stored."
    metric_day = _as_et(metrics_at).date()
    if metric_day < oldest_ok:
        return (
            f"Metrics from {metric_day.isoformat()} are older than one trading day "
            f"(need {oldest_ok.isoformat()} or later)."
        )
    return None


def assess_freshness(
    *,
    now: datetime,
    quotes_newest_at: datetime | None,
    metrics_newest_at: datetime | None,
    screener_last_at: datetime | None,
    running_version: str,
    disk_version: str | None,
    schedule_installed: bool,
) -> dict[str, Any]:
    """Decide whether the header should turn red. No database access."""
    clock = _as_et(now, naive="et")
    market_hours = in_market_hours(clock)
    quote_warning = _quote_warning(clock, quotes_newest_at)
    metrics_warning = _metrics_warning(clock, metrics_newest_at)
    mismatch = bool(disk_version) and disk_version != running_version
    version_warning = None
    if mismatch:
        version_warning = (
            f"This server is running v{running_version} but the code on disk is v{disk_version}. "
            f"Run {RESTART_COMMAND}"
        )
    schedule_warning = None
    if not schedule_installed:
        schedule_warning = (
            "Auto refresh is OFF. The 6:30 AM and 4:30 PM ingest schedule is not installed."
        )
    warnings = [
        item
        for item in (quote_warning, metrics_warning, version_warning, schedule_warning)
        if item
    ]
    return {
        "ok": True,
        "stale": bool(warnings),
        "market_hours": market_hours,
        "quote_rule": "15_minutes" if market_hours else "last_close",
        "last_session_close": _iso(last_completed_close(clock)),
        "checked_at": _iso(clock),
        "quotes": {
            "newest_at": _iso(quotes_newest_at),
            "stale": quote_warning is not None,
            "warning": quote_warning,
        },
        "metrics": {
            "newest_at": _iso(metrics_newest_at),
            "stale": metrics_warning is not None,
            "warning": metrics_warning,
        },
        "screener": {"last_at": _iso(screener_last_at)},
        "version": {
            "running": running_version,
            "disk": disk_version,
            "mismatch": mismatch,
            "restart_command": RESTART_COMMAND,
            "warning": version_warning,
        },
        "schedule": {
            "installed": bool(schedule_installed),
            "warning": schedule_warning,
            "setup_view": "setup",
            "setup_anchor": "setup-schedule",
        },
        "warnings": warnings,
    }


def build_freshness(conn: sqlite3.Connection, *, now: datetime | None = None) -> dict[str, Any]:
    """Header guard from stored quote and metrics times. Read-only."""
    clock = _as_et(now, naive="et") if now is not None else _now_et()
    fresh = compute_data_freshness(conn)
    actions = get_screen_action_status(conn)
    screener = (actions.get(ACTION_PERIOD_SCREENER) or {}).get("completed_at")
    return assess_freshness(
        now=clock,
        quotes_newest_at=_parse_ts(fresh.get("quotes_newest_at")),
        metrics_newest_at=_parse_ts(fresh.get("metrics_newest_at")),
        screener_last_at=_parse_ts(screener),
        running_version=__version__,
        disk_version=read_code_version(),
        schedule_installed=ingest_schedule_installed(),
    )


def _money(value: float | None) -> str:
    if value is None:
        return "—"
    return f"${float(value):,.2f}"


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


def _whole(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    try:
        return list(conn.execute(sql, params).fetchall())
    except sqlite3.OperationalError:
        return []


def _json_obj(value: Any) -> dict[str, Any]:
    if not value:
        return {}
    try:
        data = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _market_for_day(conn: sqlite3.Connection, day: str | None) -> dict[str, Any] | None:
    if not day:
        return None
    found = _rows(
        conn,
        """
        SELECT score, band, allow_trade, bull_gate_ok, summary, captured_at,
               v0_score, full_score, gate_source, components_json, component_detail_json
        FROM market_activity_evaluations
        WHERE session_date_et = ?
        ORDER BY captured_at DESC
        LIMIT 1
        """,
        (day,),
    )
    if not found:
        return None
    row = found[0]
    keys = set(row.keys())
    detail = _json_obj(row["component_detail_json"]) if "component_detail_json" in keys else {}
    components = _json_obj(row["components_json"]) if "components_json" in keys else {}
    return {
        "score": int(row["score"]),
        "band": row["band"],
        "allow_trade": bool(row["allow_trade"]),
        "bull_gate_ok": bool(row["bull_gate_ok"]),
        "summary": row["summary"],
        "captured_at": row["captured_at"],
        "v0_score": None if row["v0_score"] is None else int(row["v0_score"]),
        "full_score": None if row["full_score"] is None else int(row["full_score"]),
        "gate_source": row["gate_source"] or "v0",
        "components": components,
        "component_detail": detail,
    }


def _first_number(plan: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if plan.get(key) is not None:
            return plan.get(key)
    return None


def _levels_from_plan(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "entry": _num(_first_number(plan, "limit_buy_price", "entry_price")),
        "target": _num(_first_number(plan, "limit_sell_price", "target_price")),
        "stop": _num(plan.get("stop_price")),
        "shares": _whole(_first_number(plan, "shares", "recommended_shares")),
    }


def _levels_for_day(conn: sqlite3.Connection, day: str) -> dict[str, dict[str, Any]]:
    from investment_agent.dashboard.readouts import _json_obj

    levels: dict[str, dict[str, Any]] = {}
    for row in _rows(
        conn,
        "SELECT ticker, plan_json FROM trade_proposals WHERE session_date_et = ?",
        (day,),
    ):
        ticker = str(row["ticker"]).upper()
        levels[ticker] = _levels_from_plan(_json_obj(row["plan_json"]))
    plans = _rows(
        conn,
        """
        SELECT payload_json FROM armed_plans
        WHERE session_date_et = ?
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (day,),
    )
    if plans:
        payload = _json_obj(plans[0]["payload_json"])
        for leg in payload.get("legs") or []:
            if not isinstance(leg, dict) or not leg.get("ticker"):
                continue
            ticker = str(leg["ticker"]).upper()
            levels[ticker] = {
                "entry": _num(leg.get("limit_buy")),
                "target": _num(leg.get("limit_sell")),
                "stop": _num(leg.get("stop")),
                "shares": _whole(leg.get("shares")),
            }
    return levels


def _confirmation_scores(conn: sqlite3.Connection, day: str) -> dict[int, int]:
    scores: dict[int, int] = {}
    for row in _rows(
        conn,
        """
        SELECT rank, score FROM confirmation_evaluations
        WHERE session_date_et = ?
        ORDER BY captured_at DESC
        """,
        (day,),
    ):
        rank = int(row["rank"])
        if rank not in scores:
            scores[rank] = int(row["score"])
    return scores


def _session_on(conn: sqlite3.Connection, day: str) -> dict[str, Any] | None:
    found = _rows(
        conn,
        """
        SELECT * FROM paper_session_logs
        WHERE account_name = ? AND session_date_et = ?
        LIMIT 1
        """,
        (ACCOUNT_GATE, day),
    )
    return dict(found[0]) if found else None


def _gate_logs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(row) for row in _rows(
        conn,
        "SELECT * FROM paper_session_logs WHERE account_name = ?",
        (ACCOUNT_GATE,),
    )]


def _is_counted_fill(row: dict[str, Any]) -> bool:
    return bool(row.get("filled")) and row.get("net_pnl") is not None


def _pnl_windows(conn: sqlite3.Connection, today: date) -> dict[str, Any]:
    week_start = week_monday_et(today)
    today_s = today.isoformat()
    week_s = week_start.isoformat()
    today_net = 0.0
    today_fills = 0
    week_net = 0.0
    week_fills = 0
    go_live_fills = 0
    for row in _gate_logs(conn):
        if not _is_counted_fill(row):
            continue
        day = str(row.get("session_date_et") or "")[:10]
        if day < PAPER_WINDOW_SINCE or day > today_s:
            continue
        net = float(row["net_pnl"])
        go_live_fills += 1
        if day == today_s:
            today_net += net
            today_fills += 1
        if week_s <= day <= today_s:
            week_net += net
            week_fills += 1
    return {
        "today_net": round(today_net, 2),
        "today_fills": today_fills,
        "week_net": round(week_net, 2),
        "week_fills": week_fills,
        "week_start": week_s,
        "go_live_fills": go_live_fills,
        "go_live_minimum": MIN_FILLS,
        "go_live_target": FILL_PROGRESS_TARGET,
    }


def _honest_line(compared: dict[str, Any]) -> dict[str, Any]:
    stored = compared.get("stored") if isinstance(compared.get("stored"), dict) else {}
    stored_net = stored.get("total_net_pnl")
    stored_fills = stored.get("fills")
    honest = compared.get("honest") if compared.get("available") else None
    if isinstance(honest, dict):
        line = (
            f"Stored {_money(_num(stored_net))} ({stored_fills if stored_fills is not None else '—'} fills). "
            f"Honest {_money(_num(honest.get('total_net_pnl')))} "
            f"({honest.get('fills') if honest.get('fills') is not None else '—'} fills)."
        )
        honest_net = _num(honest.get("total_net_pnl"))
    else:
        line = (
            f"Stored {_money(_num(stored_net))} ({stored_fills if stored_fills is not None else '—'} fills). "
            "Honest not yet rescored."
        )
        honest_net = None
    return {
        "line": line,
        "status": compared.get("status"),
        "available": bool(compared.get("available")),
        "stored_net": _num(stored_net),
        "honest_net": honest_net,
    }


def _measure_line(detail: dict[str, Any], key: str, components: dict[str, Any], label: str) -> str | None:
    block = detail.get(key) if isinstance(detail.get(key), dict) else {}
    summary = (block or {}).get("summary")
    score = components.get(key)
    if summary:
        if score is None:
            return f"{label}: {summary}"
        return f"{label}: {score}/100. {summary}"
    if score is None:
        return None
    return f"{label}: {score}/100"


def _market_panel(market: dict[str, Any] | None, *, now: datetime) -> dict[str, Any]:
    label = market_reading_label(now)
    if market is None:
        return {
            "v0_score": None,
            "full_score": None,
            "gate_score": None,
            "gate_source": None,
            "gate_using": None,
            "reading_label": label,
            "breadth_summary": None,
            "vwap_summary": None,
            "components": {},
        }
    source = market.get("gate_source") or "v0"
    v0 = market.get("v0_score")
    if v0 is None:
        v0 = market.get("score")
    components = market.get("components") or {}
    detail = market.get("component_detail") or {}
    return {
        "v0_score": None if v0 is None else int(v0),
        "full_score": None if market.get("full_score") is None else int(market["full_score"]),
        "gate_score": None if market.get("score") is None else int(market["score"]),
        "gate_source": source,
        "gate_using": "full score (8 parts)" if source == "full" else "6-part score",
        "reading_label": label,
        "breadth_summary": _measure_line(detail, "market_breadth", components, "Breadth"),
        "vwap_summary": _measure_line(detail, "vwap_trend", components, "VWAP"),
        "components": components,
    }


def _legacy_produce_allows(score: int | None) -> bool | None:
    if score is None:
        return None
    return int(score) >= PRODUCE_TRADE_MIN


def _verdict(
    *,
    now: datetime,
    mode: str,
    market: dict[str, Any] | None,
    spy: float | None,
    vix: float | None,
    kill: bool,
    eval_day: str | None,
    reading_label: str | None = None,
    index_moves: dict[str, float] | None = None,
) -> dict[str, Any]:
    floor = PRODUCE_TRADE_MIN if mode in (DAY_GATE_PRODUCE, DAY_GATE_CONTEXT_ONLY) else TRADE_MIN
    score = None if market is None else market.get("score")
    bull = None if market is None else bool(market.get("bull_gate_ok"))
    band_key = None if market is None else market.get("band")
    moves = index_moves or {}
    spy_move = moves.get("SPY")
    delta = None if score is None else round(market_context_delta(float(score)), 4)
    panic = False
    panic_reason = None
    if mode == DAY_GATE_CONTEXT_ONLY:
        panic, panic_reason = extreme_panic_state(
            None if score is None else float(score),
            spy_move,
        )
    legacy_produce = _legacy_produce_allows(None if score is None else int(score))
    ma_allows = False
    if score is not None and mode != DAY_GATE_CONTEXT_ONLY:
        band = band_for_score(int(score))
        ma_allows = authorize_trade(
            score=int(score),
            band=band,
            bull_gate_ok=bool(bull),
            day_gate_mode=mode,
        )
    closed = not is_trading_day(_as_et(now, naive="et").date())
    if mode == DAY_GATE_CONTEXT_ONLY:
        if closed or kill or score is None or panic:
            verdict = "NO TRADE"
        else:
            verdict = "GO"
        gate_badge = "PANIC PAUSE" if panic else "CONTEXT ONLY"
    else:
        if closed or kill or score is None or not ma_allows:
            verdict = "NO TRADE"
        else:
            verdict = "GO"
        if mode == DAY_GATE_PRODUCE:
            gate_badge = "PRODUCE"
        elif mode == DAY_GATE_HARD_VETO:
            gate_badge = "HARD VETO"
        else:
            gate_badge = "PRESERVE"
    mode_name = "produce" if mode == DAY_GATE_PRODUCE else "preserve"
    if mode == DAY_GATE_CONTEXT_ONLY:
        mode_name = "context"
    elif mode == DAY_GATE_HARD_VETO:
        mode_name = "hard veto"
    if score is None:
        ma_sentence = f"No Market Activity score is stored. The {mode_name} floor is {floor}."
    else:
        relation = "meets" if int(score) >= floor else "is below"
        dated = f" on {eval_day}" if eval_day else ""
        ma_sentence = (
            f"Market Activity {int(score)}{dated} {relation} the {mode_name} floor of {floor}."
        )
        if reading_label:
            ma_sentence = f"{reading_label}. {ma_sentence}"
        if mode == DAY_GATE_CONTEXT_ONLY:
            legacy = "Pass" if legacy_produce else "Blocked"
            signed = "n/a" if delta is None else f"{delta:+.1f}"
            ma_sentence += (
                f" Context only ({signed} pts)."
                f" Legacy produce: {legacy}."
            )
            if panic and panic_reason:
                ma_sentence += f" {panic_reason}."
        elif mode != DAY_GATE_PRODUCE:
            ma_sentence += " Bull gate is on." if bull else " Bull gate is off."
    spy_sentence = (
        "SPY 20-day return is n/a."
        if spy is None
        else f"SPY 20-day return is {spy:+.2f}%."
    )
    vix_sentence = "VIX is n/a." if vix is None else f"VIX is {vix:.1f}."
    bits = []
    if closed:
        bits.append("The market is closed.")
    bits.append(ma_sentence)
    bits.append(spy_sentence)
    bits.append(vix_sentence)
    bits.append("Kill switch is ON." if kill else "Kill switch is OFF.")
    return {
        "verdict": verdict,
        "reason": " ".join(bits),
        "market_activity_score": None if score is None else int(score),
        "required_floor": floor,
        "day_gate_mode": mode,
        "bull_gate_ok": bull,
        "spy_20d_return_pct": None if spy is None else round(float(spy), 3),
        "vix": None if vix is None else round(float(vix), 2),
        "kill_switch": bool(kill),
        "market_closed": closed,
        "reading_label": reading_label,
        "gate_badge": gate_badge,
        "legacy_produce": None if legacy_produce is None else ("Pass" if legacy_produce else "Blocked"),
        "market_context_delta": delta,
        "market_context_score": None if score is None else int(score),
        "market_context_band": band_key,
        "extreme_panic_pause": bool(panic),
        "panic_reason": panic_reason,
        "index_moves": moves,
    }


def _pick_why(row: dict[str, Any], panel_why: str | None, fill_sentence: str | None) -> str:
    bits: list[str] = []
    if row.get("blocked_by_day") and panel_why:
        bits.append(panel_why.rstrip("."))
    else:
        gates = row.get("gates") or {}
        for key, label in (("market_activity", "Market Activity"), ("confirmation", "Confirmation")):
            gate = gates.get(key) or {}
            result = gate.get("result")
            if result in (None, "—"):
                continue
            detail = gate.get("detail") or ""
            piece = f"{label} {result}"
            if detail:
                piece += f" ({detail})"
            bits.append(piece)
    if fill_sentence:
        bits.append(fill_sentence.rstrip("."))
    if not bits:
        return "No stored reason."
    return ". ".join(bits) + "."


def _fill_bits(
    session: dict[str, Any] | None,
    annotated: dict[str, Any] | None,
    ticker: str | None,
) -> tuple[str | None, str | None]:
    if not session or not annotated:
        return None, None
    session_ticker = str(session.get("ticker") or "").upper()
    mine = not session_ticker or session_ticker == str(ticker or "").upper()
    if annotated.get("filled"):
        if mine and session_ticker:
            return None, "Filled"
        return None, None
    label = annotated.get("why_no_fill")
    if not label:
        return None, None
    sentence = f"No fill: {label}"
    note = annotated.get("why_no_fill_note")
    if note:
        sentence += f" — {note}"
    return str(label), sentence


def build_today_view(conn: sqlite3.Connection, *, now: datetime | None = None) -> dict[str, Any]:
    """Ops 'Today' payload from stored rows. Read-only."""
    clock = _as_et(now, naive="et") if now is not None else _now_et()
    why = top3_why(conn)
    day = why.get("session_date_et")
    market = _market_for_day(conn, day)
    mode = get_day_gate_mode(conn)
    spy = spy_20d_return_pct(conn)
    vix = latest_vix(conn)
    kill = is_kill_switch_active(conn)
    moves = index_intraday_moves(conn)
    panel = _market_panel(market, now=clock)
    trade_day = _verdict(
        now=clock,
        mode=mode,
        market=market,
        spy=spy,
        vix=vix,
        kill=kill,
        eval_day=day,
        reading_label=panel.get("reading_label"),
        index_moves=moves,
    )
    panel["index_moves"] = moves
    panel["gate_badge"] = trade_day.get("gate_badge")
    panel["legacy_produce"] = trade_day.get("legacy_produce")
    panel["market_context_delta"] = trade_day.get("market_context_delta")
    panel["band"] = None if market is None else market.get("band")
    panel["extreme_panic_pause"] = trade_day.get("extreme_panic_pause")
    panel["panic_reason"] = trade_day.get("panic_reason")
    levels = _levels_for_day(conn, day) if day else {}
    confirmations = _confirmation_scores(conn, day) if day else {}
    session = _session_on(conn, day) if day else None
    annotated = why_no_fill(conn, session) if session else None
    picks = []
    for row in (why.get("rows") or [])[:3]:
        ticker = row.get("ticker")
        quote = levels.get(str(ticker or "").upper()) or {}
        label, sentence = _fill_bits(session, annotated, ticker)
        picks.append(
            {
                "rank": row.get("rank"),
                "ticker": ticker,
                "opportunity_score": row.get("opportunity_score"),
                "confirmation_score": confirmations.get(row.get("rank")),
                "entry": quote.get("entry"),
                "target": quote.get("target"),
                "stop": quote.get("stop"),
                "shares": quote.get("shares"),
                "why": _pick_why(row, why.get("why"), sentence),
                "why_no_fill": label,
                "selected": bool(
                    ticker
                    and why.get("selected_ticker")
                    and str(ticker).upper() == str(why.get("selected_ticker")).upper()
                    and not why.get("all_day_blocked")
                ),
            }
        )
    cash = settled_cash_readout(conn)
    releases = cash.get("releases") or []
    next_release = releases[0] if releases else None
    return {
        "ok": True,
        "session_date_et": clock.date().isoformat(),
        "picks_session_date_et": day,
        "as_of": _iso(clock),
        "verdict": trade_day["verdict"],
        "reason": trade_day["reason"],
        "trade_day": trade_day,
        "market_activity_panel": panel,
        "selected_ticker": None if why.get("all_day_blocked") else why.get("selected_ticker"),
        "all_day_blocked": bool(why.get("all_day_blocked")),
        "picks": picks,
        "cash": {
            "settled_cash": cash.get("settled_cash"),
            "unsettled_cash": cash.get("unsettled_cash"),
            "next_release": next_release,
        },
        "pnl": _pnl_windows(conn, clock.date()),
        "honest": _honest_line(honest_vs_stored(conn)),
        "skipped_falling_knife": falling_knife_status(conn),
    }
