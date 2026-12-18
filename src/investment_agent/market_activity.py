"""Market Activity Engine — day-level TRADE / NO TRADE score (Phase 1B Inc 12).

Computes a 0–100 composite from index direction, volume, volatility, momentum,
sector participation, and macro news. Breadth and VWAP are computed as well
and stored beside the gate score. They join the gate only when
MARKET_ACTIVITY_FULL_COMPONENTS is on (default off). Weights renormalize
across the components that have a value.

See docs/PHASE1B_MARKET_ACTIVITY.md.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from statistics import mean
from zoneinfo import ZoneInfo

from investment_agent.account import latest_vix
from investment_agent.execution.market_calendar import is_trading_day
from investment_agent.opportunity_score import composite_opportunity_score
from investment_agent.regime import REGIME_SYMBOLS, intraday_change_pct
from investment_agent.quote_snapshots import (
    SNAPSHOT_SLOTS,
    get_snapshots_for_tickers,
    snapshot_slot_for_time,
    today_et_str,
)

ET = ZoneInfo("America/New_York")
SPY_BENCHMARK = "SPY"
MOMENTUM_WINDOWS = (5, 10, 20)
RS_WINDOW = 20
VOLUME_WINDOW = 20
SECTOR_ETFS = ("XLK", "XLF", "XLE", "XLV", "XLI")

# Nominal weights; breadth + vwap excluded on free-tier v0.
MARKET_ACTIVITY_WEIGHTS: dict[str, float] = {
    "market_direction": 20.0,
    "market_volume": 15.0,
    "market_breadth": 15.0,  # n/a v0
    "volatility": 10.0,
    "momentum": 15.0,
    "sector_participation": 10.0,
    "vwap_trend": 10.0,  # n/a v0
    "news_catalysts": 5.0,
}

V0_ACTIVE_WEIGHTS = {
    k: v for k, v in MARKET_ACTIVITY_WEIGHTS.items() if k not in ("market_breadth", "vwap_trend")
}

# Breadth and VWAP stay out of the gate until this flag is explicitly on.
# Thresholds and the six live weights do not change with the flag.
FULL_COMPONENTS_ENV = "MARKET_ACTIVITY_FULL_COMPONENTS"
BREADTH_MIN_COVERAGE = 0.60
BREADTH_MA_SHORT = 20
BREADTH_MA_LONG = 50
BREADTH_RANGE_WINDOW = 20
BREADTH_BAR_LOOKBACK_DAYS = 120
VWAP_SYMBOLS = ("SPY", "QQQ")
VWAP_LEVEL_SCALE_PCT = 0.40
VWAP_SLOPE_SCALE_PCT = 0.20
VWAP_MIN_BARS = 2
MARKET_OPEN_ET = time(9, 30)
MARKET_CLOSE_ET = time(16, 0)
VWAP_HISTORY_NOTE = (
    "VWAP needs 5-minute bars. yfinance keeps about 60 days of those bars, "
    "so a session older than that window has no VWAP unless the full score "
    "was already stored on the evaluation row."
)

_INTRADAY_CACHE: dict[str, list[dict]] = {}

# Day gate bands (calibrated Aug 2026 — 75 blocked all YTD sessions on replay).
TRADE_MIN = 60
GO_SESSION_MIN = 70
ABOVE_AVERAGE_MIN = GO_SESSION_MIN
EXCEPTIONAL_MIN = 80
AVERAGE_MIN = TRADE_MIN
BELOW_AVERAGE_MIN = 40
# Flip / soft-exit band (below produce entry floor so 50–54 entries are not
# immediately flagged for exit on the same session).
FLIP_EXIT_MIN = 45
# Produce mode (v1 paper calibration, Oct 2026 gated study):
# Live MA allow_trade was ~1/30 at prior floors; Sep Mac avg ~49–51.
# Entry at MA ≥50 without bull gate. Preserve mode still uses TRADE_MIN 60 + bull.
PRODUCE_TRADE_MIN = 50
# Context-only tape weight: ±6 points, centered at MA 50 (~12% of a 0–100 score).
MARKET_CONTEXT_DELTA_MAX = 6.0
MARKET_CONTEXT_CENTER = 50.0
# Extreme-panic floor. Still pauses new longs in context_only.
EXTREME_PANIC_SCORE = 25.0
EXTREME_PANIC_SPY_PCT = -2.5
# Opening Drive stays stricter than the 10:00–14:30 context-only window.
OPENING_DRIVE_CONTEXT_MIN = 45.0

MACRO_POSITIVE = re.compile(
    r"\b(rate cut|cuts rates|dovish|soft landing|beat estimates|gdp growth)\b",
    re.IGNORECASE,
)
MACRO_NEGATIVE = re.compile(
    r"\b(rate hike|hikes rates|hawkish|recession|inflation surge|miss estimates|"
    r"layoffs|bank failure|default|downgrade)\b",
    re.IGNORECASE,
)
MACRO_ANY = re.compile(
    r"\b(fed|fomc|cpi|inflation|jobs report|nonfarm|gdp|treasury|powell)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MarketActivityBand:
    key: str
    label: str
    min_score: int
    allow_trade: bool


BANDS: tuple[MarketActivityBand, ...] = (
    MarketActivityBand("exceptional", "Exceptional", EXCEPTIONAL_MIN, True),
    MarketActivityBand("above_average", "Above average", ABOVE_AVERAGE_MIN, True),
    MarketActivityBand("average", "Average", AVERAGE_MIN, True),
    MarketActivityBand("below_average", "Below average", BELOW_AVERAGE_MIN, False),
    MarketActivityBand("negative", "Negative", 0, False),
)


def now_et() -> datetime:
    return datetime.now(ET)


def _clamp(value: float) -> float:
    return max(0.0, min(100.0, value))


def _score_from_relative(relative_pct: float, *, scale: float = 2.0) -> float:
    return _clamp(50.0 + (relative_pct / scale) * 50.0)


def _fetch_recent_bars(
    conn: sqlite3.Connection,
    ticker: str,
    *,
    limit: int = 22,
    on_or_before: str | None = None,
    before: str | None = None,
) -> list[dict]:
    where = "ticker = ?"
    params: list[object] = [ticker.upper()]
    if before is not None:
        where += " AND date < ?"
        params.append(before[:10])
    elif on_or_before is not None:
        where += " AND date <= ?"
        params.append(on_or_before[:10])
    params.append(limit)
    rows = conn.execute(
        f"""
        SELECT date, close, volume
        FROM ohlcv_daily
        WHERE {where}
        ORDER BY date DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return [
        {"date": row["date"], "close": float(row["close"]), "volume": int(row["volume"])}
        for row in reversed(rows)
    ]


def _return_pct(closes: list[float], days: int) -> float | None:
    if len(closes) < days + 1:
        return None
    start = closes[-(days + 1)]
    end = closes[-1]
    if start <= 0:
        return None
    return ((end - start) / start) * 100.0


def band_for_score(score: int) -> MarketActivityBand:
    for band in BANDS:
        if score >= band.min_score:
            return band
    return BANDS[-1]


def authorize_trade(
    *,
    score: int,
    band: MarketActivityBand,
    bull_gate_ok: bool,
    day_gate_mode: str,
) -> bool:
    """Legacy hard-veto telemetry. This is the stored ``allow_trade`` flag.

    preserve / hard_veto — band.allow_trade (score ≥60) AND bull gate (SPY 20d > 0)
    produce              — score ≥ PRODUCE_TRADE_MIN (50); bull gate not required
    context_only         — same boolean as produce, so Legacy Produce and
                           shadow_compare stay comparable. It does not hard-block
                           new proposals; see ``blocks_new_proposals``.
    """
    from investment_agent.account import DAY_GATE_CONTEXT_ONLY, DAY_GATE_PRODUCE

    if day_gate_mode in (DAY_GATE_PRODUCE, DAY_GATE_CONTEXT_ONLY):
        return int(score) >= PRODUCE_TRADE_MIN
    return bool(band.allow_trade and bull_gate_ok)


def market_context_delta(score: float) -> float:
    """Bounded tape adjustment centered at MA 50.

    ``((score - 50) / 50) * 6``, clamped to ±6.0.
    """
    raw = ((float(score) - MARKET_CONTEXT_CENTER) / MARKET_CONTEXT_CENTER) * MARKET_CONTEXT_DELTA_MAX
    return max(-MARKET_CONTEXT_DELTA_MAX, min(MARKET_CONTEXT_DELTA_MAX, raw))


def extreme_panic_state(
    score: float | None,
    spy_intraday_pct: float | None,
) -> tuple[bool, str | None]:
    """Pause new longs when MA < 25 or SPY intraday is at or below -2.5%."""
    reasons: list[str] = []
    if score is not None and float(score) < EXTREME_PANIC_SCORE:
        reasons.append(f"Market Activity {float(score):.0f} < {EXTREME_PANIC_SCORE:.0f}")
    if spy_intraday_pct is not None and float(spy_intraday_pct) <= EXTREME_PANIC_SPY_PCT:
        reasons.append(
            f"SPY intraday {float(spy_intraday_pct):+.2f}% ≤ {EXTREME_PANIC_SPY_PCT:.1f}%"
        )
    if not reasons:
        return False, None
    return True, "; ".join(reasons)


def blocks_new_proposals(market_activity: dict | None, mode: str | None = None) -> bool:
    """True when Market Activity should refuse a new proposal.

    preserve, produce, and hard_veto keep the legacy hard veto (``allow_trade``
    is false). context_only does not, except the extreme-panic floor.
    A missing mode stays on the hard veto so older callers keep blocking.
    """
    from investment_agent.account import DAY_GATE_CONTEXT_ONLY

    ma = market_activity or {}
    resolved = (mode if mode is not None else ma.get("day_gate_mode") or "")
    resolved = str(resolved).lower().strip()
    if resolved != DAY_GATE_CONTEXT_ONLY:
        return not bool(ma.get("allow_trade"))
    if ma.get("extreme_panic_pause") is not None:
        return bool(ma.get("extreme_panic_pause"))
    spy = None
    changes = ma.get("index_changes") or {}
    if isinstance(changes, dict) and changes.get("SPY") is not None:
        spy = changes.get("SPY")
    panic, _reason = extreme_panic_state(ma.get("score"), spy)
    return panic


def index_intraday_moves(conn: sqlite3.Connection) -> dict[str, float]:
    """Latest stored SPY, DIA, and QQQ intraday percent changes. Read-only."""
    moves: dict[str, float] = {}
    for sym in REGIME_SYMBOLS:
        try:
            row = conn.execute(
                """
                SELECT price, open, prev_close
                FROM quotes
                WHERE ticker = ?
                ORDER BY captured_at DESC
                LIMIT 1
                """,
                (sym,),
            ).fetchone()
        except sqlite3.OperationalError:
            row = None
        if not row or row["price"] is None:
            continue
        moves[sym] = round(
            intraday_change_pct(float(row["price"]), row["open"], row["prev_close"]),
            3,
        )
    return moves


def market_context_snapshot(conn: sqlite3.Connection) -> dict:
    """Latest stored score, context delta, and index moves. Does not rescore."""
    from investment_agent.account import get_day_gate_mode

    mode = get_day_gate_mode(conn)
    moves = index_intraday_moves(conn)
    score: int | None = None
    band: str | None = None
    try:
        row = conn.execute(
            """
            SELECT score, band
            FROM market_activity_evaluations
            ORDER BY captured_at DESC
            LIMIT 1
            """
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row is not None:
        score = int(row["score"])
        band = row["band"]
    delta = None if score is None else round(market_context_delta(score), 4)
    spy = moves.get("SPY")
    panic, reason = extreme_panic_state(score, spy)
    if score is None and spy is None:
        panic, reason = False, None
    return {
        "day_gate_mode": mode,
        "market_context_score": score,
        "market_context_band": band,
        "market_context_delta": delta,
        "extreme_panic_pause": panic,
        "panic_reason": reason,
        "index_moves": moves,
    }


def format_context_adjustment(raw_score: float | None, context: dict | None) -> str:
    """One sentence for a candidate card or the CIO summary."""
    from investment_agent.account import DAY_GATE_CONTEXT_ONLY

    ctx = context or {}
    if ctx.get("extreme_panic_pause"):
        return f"PANIC PAUSE — {ctx.get('panic_reason') or 'extreme tape'}."
    if ctx.get("day_gate_mode") != DAY_GATE_CONTEXT_ONLY:
        return ""
    delta = ctx.get("market_context_delta")
    score = ctx.get("market_context_score")
    if delta is None or score is None:
        return ""
    band = ctx.get("market_context_band") or "n/a"
    if raw_score is None:
        return (
            f"Market context {float(delta):+.1f} pts (MA {score}, {band}). "
            "Tape is context, not a hard block."
        )
    adjusted = float(raw_score) + float(delta)
    return (
        f"Raw score {float(raw_score):.1f}. Market context {float(delta):+.1f} pts "
        f"(MA {score}, {band}). Context-adjusted {adjusted:.1f}."
    )


def score_market_direction(index_changes: dict[str, float]) -> float | None:
    if not index_changes:
        return None
    avg_change = mean(index_changes.values())
    return _score_from_relative(avg_change, scale=2.0)


def _volume_session_is_partial(when: datetime, session_date: str) -> bool:
    """True when today's SPY daily bar is still an unfinished session.

    Morning ingest (6:30 AM PT, 9:30 AM ET) writes yfinance's current daily
    bar into ohlcv_daily once. The next write is the 4:30 PM PT after-close
    job. Live quote refresh does not update that volume, and the row has no
    timestamp, so scaling it by elapsed minutes would still use the morning
    snapshot. Before 16:00 ET, score the last completed session instead.

    A session before wall-clock today is already complete, including a replay
    of that morning. Weekends and NYSE holidays are not an open session. At
    or after 16:00 ET the session bar is a full day.
    """
    session = date.fromisoformat(session_date[:10])
    local = _as_et(when)
    if local.date() != session or session != now_et().date():
        return False
    if not is_trading_day(session):
        return False
    return local.time() < MARKET_CLOSE_ET


def score_market_volume(
    conn: sqlite3.Connection,
    *,
    when: datetime | None = None,
    session_date_et: str | None = None,
) -> float | None:
    """SPY volume vs the prior 20 completed sessions.

    During regular hours on today's session, a daily bar dated on that
    session is left out. After the close, and for any earlier session, that
    session's bar is the one scored.
    """
    clock = _as_et(when) if when is not None else now_et()
    session = (session_date_et or today_et_str(clock))[:10]
    if _volume_session_is_partial(clock, session):
        bars = _fetch_recent_bars(
            conn, SPY_BENCHMARK, limit=VOLUME_WINDOW + 1, before=session
        )
    else:
        bars = _fetch_recent_bars(
            conn, SPY_BENCHMARK, limit=VOLUME_WINDOW + 1, on_or_before=session
        )
    if len(bars) < 2:
        return None
    volumes = [b["volume"] for b in bars]
    latest = volumes[-1]
    history = volumes[:-1]
    if not history:
        return None
    avg_vol = mean(history)
    if avg_vol <= 0:
        return None
    ratio = latest / avg_vol
    return _clamp(50.0 + (ratio - 1.0) * 35.0)


def score_volatility_component(vix: float | None) -> float | None:
    if vix is None:
        return None
    if vix <= 14:
        return 90.0
    if vix <= 18:
        return 80.0
    if vix <= 22:
        return 65.0
    if vix <= 28:
        return 45.0
    return 25.0


def score_index_momentum(conn: sqlite3.Connection) -> float | None:
    bars = _fetch_recent_bars(conn, SPY_BENCHMARK, limit=22)
    if len(bars) < 6:
        return None
    closes = [b["close"] for b in bars]
    returns: list[float] = []
    for window in MOMENTUM_WINDOWS:
        ret = _return_pct(closes, window)
        if ret is not None:
            returns.append(ret)
    if not returns:
        return None
    return _score_from_relative(mean(returns), scale=4.0)


def score_sector_participation(conn: sqlite3.Connection) -> float | None:
    spy_bars = _fetch_recent_bars(conn, SPY_BENCHMARK, limit=RS_WINDOW + 1)
    if len(spy_bars) < RS_WINDOW + 1:
        return None
    spy_ret = _return_pct([b["close"] for b in spy_bars], RS_WINDOW)
    if spy_ret is None:
        return None

    rs_scores: list[float] = []
    for etf in SECTOR_ETFS:
        etf_bars = _fetch_recent_bars(conn, etf, limit=RS_WINDOW + 1)
        if len(etf_bars) < RS_WINDOW + 1:
            continue
        etf_ret = _return_pct([b["close"] for b in etf_bars], RS_WINDOW)
        if etf_ret is None:
            continue
        rs_scores.append(_score_from_relative(etf_ret - spy_ret, scale=3.0))
    if not rs_scores:
        return None
    return _clamp(mean(rs_scores))


def score_news_catalysts(conn: sqlite3.Connection) -> float | None:
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).replace(microsecond=0).isoformat()
    rows = conn.execute(
        """
        SELECT headline, summary
        FROM news_headlines
        WHERE published_at >= ?
        ORDER BY published_at DESC
        LIMIT 100
        """,
        (since,),
    ).fetchall()
    if not rows:
        return 70.0

    macro_hits = 0
    negative = 0
    positive = 0
    for row in rows:
        text = f"{row['headline']} {row['summary'] or ''}"
        if not MACRO_ANY.search(text):
            continue
        macro_hits += 1
        if MACRO_NEGATIVE.search(text):
            negative += 1
        elif MACRO_POSITIVE.search(text):
            positive += 1

    if negative > 0:
        return _clamp(35.0 - negative * 5.0)
    if positive > 0:
        return _clamp(75.0 + positive * 5.0)
    if macro_hits > 0:
        return 55.0
    return 70.0


def spy_20d_return_pct(conn: sqlite3.Connection) -> float | None:
    bars = _fetch_recent_bars(conn, SPY_BENCHMARK, limit=RS_WINDOW + 1)
    if len(bars) < RS_WINDOW + 1:
        return None
    return _return_pct([b["close"] for b in bars], RS_WINDOW)


def _preferred_snapshot_slot(when: datetime) -> str | None:
    slot = snapshot_slot_for_time(when)
    if slot:
        return slot
    t = when.time()
    if t.hour >= 10 or (t.hour == 9 and t.minute >= 45):
        return "plus_15m"
    if t.hour > 9 or (t.hour == 9 and t.minute >= 30):
        return "at_open"
    return "pre_market"


def _snapshot_slot_order(preferred: str | None) -> list[str]:
    if preferred and preferred in SNAPSHOT_SLOTS:
        idx = SNAPSHOT_SLOTS.index(preferred)
        return list(reversed(SNAPSHOT_SLOTS[: idx + 1]))
    return list(reversed(SNAPSHOT_SLOTS))


def _live_trading_session(session_date_et: str) -> bool:
    """True when the evaluation date is today's NYSE session.

    A past date is a replay. A weekend or holiday keeps the snapshot path
    even when the calendar date is today, so a closed day still falls
    through to stored quotes when that day has no snapshot.
    """
    session = (session_date_et or "")[:10]
    if session != now_et().date().isoformat():
        return False
    try:
        day = date.fromisoformat(session)
    except ValueError:
        return False
    return is_trading_day(day)


def _authoritative_read(snapshot_slot: str | None, when: datetime) -> bool:
    """True once the 9:45 ET read exists, including a later live-quote override.

    ``plus_15m`` is the authoritative snapshot. After that window the slot is
    None when fresher ``quotes`` rows replace it. Comparing hour >= 9 and
    minute >= 45 is false at 10:01, so the clock check is "at or after 9:45".
    """
    if snapshot_slot == "plus_15m":
        return True
    if snapshot_slot is not None:
        return False
    t = when.time()
    return t.hour > 9 or (t.hour == 9 and t.minute >= 45)


def _quote_payload(row: sqlite3.Row) -> dict:
    return {
        "price": float(row["price"]),
        "open": float(row["open"]) if row["open"] is not None else None,
        "high": float(row["high"]) if row["high"] is not None else None,
        "low": float(row["low"]) if row["low"] is not None else None,
        "prev_close": float(row["prev_close"]) if row["prev_close"] is not None else None,
        "captured_at": row["captured_at"],
    }


def _complete_index_snapshot(
    conn: sqlite3.Connection,
    *,
    session_date_et: str,
    when: datetime,
) -> tuple[dict[str, dict], str | None]:
    """Best snapshot slot that has every regime symbol, or ({}, None)."""
    preferred = _preferred_snapshot_slot(when)
    snaps = get_snapshots_for_tickers(
        conn, list(REGIME_SYMBOLS), session_date_et=session_date_et
    )
    for slot in _snapshot_slot_order(preferred):
        quotes: dict[str, dict] = {}
        for sym in REGIME_SYMBOLS:
            row = (snaps.get(sym) or {}).get(slot)
            if row and row.get("price"):
                quotes[sym] = row
        if len(quotes) == len(REGIME_SYMBOLS):
            return quotes, slot
    return {}, None


def _latest_index_quotes_by_captured_at(
    conn: sqlite3.Connection,
) -> dict[str, dict]:
    """Latest ``quotes`` row per regime symbol, using the stored string order.

    Historical replays keep this path. ``MAX(captured_at)`` is lexicographic,
    which matches rows written as UTC ISO strings with the same offset.
    """
    placeholders = ",".join("?" for _ in REGIME_SYMBOLS)
    rows = conn.execute(
        f"""
        SELECT q.ticker, q.price, q.open, q.high, q.low, q.prev_close, q.captured_at
        FROM quotes q
        INNER JOIN (
          SELECT ticker, MAX(captured_at) AS max_at
          FROM quotes
          WHERE ticker IN ({placeholders})
          GROUP BY ticker
        ) latest ON q.ticker = latest.ticker AND q.captured_at = latest.max_at
        """,
        list(REGIME_SYMBOLS),
    ).fetchall()
    return {row["ticker"]: _quote_payload(row) for row in rows}


def _latest_same_day_index_quotes(
    conn: sqlite3.Connection,
    *,
    session_date_et: str,
    when: datetime,
) -> dict[str, dict]:
    """Latest same-day regime quotes, compared as Eastern instants.

    ``quotes.captured_at`` is UTC ISO from Finnhub refresh (``+00:00`` or
    ``Z``). ``quote_snapshots.captured_at`` copies that value, or an Eastern
    offset when the snapshot is stored without a quote timestamp. A string
    max treats ``2026-12-17T14:46:00+00:00`` (09:46 ET) as later than
    ``2026-12-17T10:30:00-05:00`` (10:30 ET). Parsing both to Eastern Time
    avoids that, and it rejects a UTC stamp whose calendar date is today
    but whose Eastern date is still yesterday.
    """
    session = (session_date_et or "")[:10]
    as_of = _as_et(when)
    placeholders = ",".join("?" for _ in REGIME_SYMBOLS)
    rows = conn.execute(
        f"""
        SELECT id, ticker, price, open, high, low, prev_close, captured_at
        FROM quotes
        WHERE ticker IN ({placeholders})
        """,
        list(REGIME_SYMBOLS),
    ).fetchall()
    best: dict[str, tuple[datetime, int, dict]] = {}
    for row in rows:
        ticker = str(row["ticker"]).upper()
        if ticker not in REGIME_SYMBOLS or not row["price"]:
            continue
        captured = _parse_et(row["captured_at"])
        if captured is None or captured.date().isoformat() != session or captured > as_of:
            continue
        row_id = int(row["id"] or 0)
        current = best.get(ticker)
        if (
            current is None
            or captured > current[0]
            or (captured == current[0] and row_id >= current[1])
        ):
            best[ticker] = (captured, row_id, _quote_payload(row))
    return {ticker: item[2] for ticker, item in best.items()}


def _live_quotes_are_newer(live: dict[str, dict], snapshot: dict[str, dict]) -> bool:
    """True when every regime symbol has a live print strictly after its snapshot.

    No snapshot means a complete same-day set is the fresher source. A snapshot
    time that cannot be parsed is not treated as older.
    """
    if len(live) != len(REGIME_SYMBOLS):
        return False
    if not snapshot:
        return True
    for sym in REGIME_SYMBOLS:
        live_at = _parse_et((live.get(sym) or {}).get("captured_at"))
        snap = snapshot.get(sym)
        if live_at is None or not snap:
            return False
        snap_at = _parse_et(snap.get("captured_at"))
        if snap_at is None or live_at <= snap_at:
            return False
    return True


def _resolve_index_quotes(
    conn: sqlite3.Connection,
    *,
    session_date_et: str,
    when: datetime,
) -> tuple[dict[str, dict], str | None]:
    """Return index quote rows and the snapshot slot used (if any).

    On today's NYSE session, same-day ``quotes`` rows replace the best
    snapshot when they are newer. A past session, weekend, or holiday keeps
    the snapshot, then the unfiltered ``quotes`` fallback, so a replay does
    not follow later refreshes.
    """
    snapshot_quotes, slot = _complete_index_snapshot(
        conn, session_date_et=session_date_et, when=when
    )
    if not _live_trading_session(session_date_et):
        if slot is not None:
            return snapshot_quotes, slot
        return _latest_index_quotes_by_captured_at(conn), None

    live = _latest_same_day_index_quotes(
        conn, session_date_et=session_date_et, when=when
    )
    if _live_quotes_are_newer(live, snapshot_quotes if slot is not None else {}):
        return live, None
    if slot is not None:
        return snapshot_quotes, slot
    return live, None


def _index_changes(index_quotes: dict[str, dict]) -> dict[str, float]:
    changes: dict[str, float] = {}
    for sym in REGIME_SYMBOLS:
        row = index_quotes.get(sym)
        if not row or row.get("price") is None:
            continue
        changes[sym] = intraday_change_pct(
            float(row["price"]),
            row.get("open"),
            row.get("prev_close"),
        )
    return changes


def full_components_enabled() -> bool:
    """True only when MARKET_ACTIVITY_FULL_COMPONENTS is explicitly on.

    Unset, empty, 0, false, no, and off leave the gate on the original six
    components. The two new components are still computed and stored.
    """
    raw = os.environ.get(FULL_COMPONENTS_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _as_et(when: datetime) -> datetime:
    if when.tzinfo is None:
        return when.replace(tzinfo=ET)
    return when.astimezone(ET)


def _parse_et(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _as_et(parsed)


def _previous_trading_day(day: date) -> date:
    cursor = day - timedelta(days=1)
    while not is_trading_day(cursor):
        cursor -= timedelta(days=1)
    return cursor


def market_reading_label(when: datetime) -> str | None:
    """Label a Market Activity number that is not a live regular-session read.

    During 9:30–16:00 ET on a trading day the label is None. Otherwise the
    number is the last completed close, including weekends, NYSE holidays,
    pre-open, and after the close.
    """
    local = _as_et(when)
    if is_trading_day(local.date()) and MARKET_OPEN_ET <= local.time() < MARKET_CLOSE_ET:
        return None
    if is_trading_day(local.date()) and local.time() >= MARKET_CLOSE_ET:
        session = local.date()
    else:
        session = _previous_trading_day(local.date())
    return f"Last close read ({session.isoformat()})"


def _breadth_universe() -> list[str]:
    from investment_agent.watchlist import load_preset_tickers

    return load_preset_tickers("r1000")


def _quote_on_session(row: dict, *, session_date: str, when: datetime) -> bool:
    price = row.get("price")
    prev = row.get("prev_close")
    try:
        price_f = float(price)
        prev_f = float(prev)
    except (TypeError, ValueError):
        return False
    if price_f <= 0 or prev_f <= 0:
        return False
    captured = _parse_et(row.get("captured_at"))
    if captured is None:
        return False
    if captured.date().isoformat() != session_date:
        return False
    return captured <= _as_et(when)


def _load_snapshot_rows(conn: sqlite3.Connection, session_date: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT ticker, slot, price, open, high, low, prev_close, captured_at
        FROM quote_snapshots
        WHERE session_date_et = ?
        """,
        (session_date,),
    ).fetchall()
    return [dict(row) for row in rows]


def _load_latest_quotes(conn: sqlite3.Connection) -> dict[str, dict]:
    rows = conn.execute(
        """
        SELECT q.ticker, q.price, q.open, q.high, q.low, q.prev_close, q.captured_at
        FROM quotes q
        INNER JOIN (
          SELECT ticker, MAX(captured_at) AS max_at
          FROM quotes
          GROUP BY ticker
        ) latest ON q.ticker = latest.ticker AND q.captured_at = latest.max_at
        """
    ).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        ticker = str(row["ticker"]).upper()
        if ticker not in out:
            out[ticker] = dict(row)
    return out


def _load_daily_bars(
    conn: sqlite3.Connection,
    *,
    session_date: str,
) -> dict[str, list[dict]]:
    start = (date.fromisoformat(session_date) - timedelta(days=BREADTH_BAR_LOOKBACK_DAYS)).isoformat()
    rows = conn.execute(
        """
        SELECT ticker, date, close, high, low
        FROM ohlcv_daily
        WHERE date < ? AND date >= ?
        ORDER BY ticker, date
        """,
        (session_date, start),
    ).fetchall()
    by_ticker: dict[str, dict[str, dict]] = {}
    for row in rows:
        ticker = str(row["ticker"]).upper()
        by_ticker.setdefault(ticker, {})[str(row["date"])] = {
            "close": float(row["close"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
        }
    ordered: dict[str, list[dict]] = {}
    for ticker, days in by_ticker.items():
        ordered[ticker] = [days[key] for key in sorted(days)]
    return ordered


def _resolve_breadth_quotes(
    conn: sqlite3.Connection,
    universe: list[str],
    *,
    session_date: str,
    when: datetime,
) -> tuple[dict[str, dict], str | None]:
    """Price each universe name from the same slot order as index direction."""
    preferred = _preferred_snapshot_slot(when)
    order = _snapshot_slot_order(preferred)
    by_slot: dict[str, dict[str, dict]] = {}
    for row in _load_snapshot_rows(conn, session_date):
        ticker = str(row["ticker"]).upper()
        slot = row.get("slot")
        if not slot:
            continue
        by_slot.setdefault(ticker, {})[str(slot)] = row

    latest = _load_latest_quotes(conn)
    chosen: dict[str, dict] = {}
    slot_counts: dict[str, int] = {}
    for ticker in universe:
        slots = by_slot.get(ticker) or {}
        picked = None
        picked_slot = None
        for slot in order:
            row = slots.get(slot)
            if row and _quote_on_session(row, session_date=session_date, when=when):
                picked = row
                picked_slot = slot
                break
        if picked is None:
            row = latest.get(ticker)
            if row and _quote_on_session(row, session_date=session_date, when=when):
                picked = row
        if picked is None:
            continue
        chosen[ticker] = picked
        if picked_slot:
            slot_counts[picked_slot] = slot_counts.get(picked_slot, 0) + 1
    slot_used = None
    if slot_counts:
        if preferred and slot_counts.get(preferred):
            slot_used = preferred
        else:
            slot_used = max(slot_counts, key=lambda name: slot_counts[name])
    return chosen, slot_used


def _coverage_score(hits: int, covered: int) -> float | None:
    if covered <= 0:
        return None
    return _clamp(100.0 * hits / covered)


def breadth_reading(
    conn: sqlite3.Connection,
    *,
    when: datetime,
    session_date: str | None = None,
    universe: list[str] | None = None,
) -> dict | None:
    """0–100 breadth of the R1000 universe. None when the session is too thin.

    Sub-measures, each centered on 50:
    advance/decline versus prev_close, percent above the 20-day and 50-day
    averages, and new 20-day highs versus lows. A sub-measure is left out
    when fewer than 60% of the universe can support it. The whole component
    is left out on a non-trading day or when fewer than 60% of names have a
    fresh session quote, so a partial book cannot look like the market.
    """
    local = _as_et(when)
    session = session_date or local.date().isoformat()
    if not is_trading_day(date.fromisoformat(session)):
        return None
    names = [ticker.upper() for ticker in (universe if universe is not None else _breadth_universe())]
    universe_n = len(names)
    if universe_n <= 0:
        return None

    quotes, slot_used = _resolve_breadth_quotes(
        conn, names, session_date=session, when=local
    )
    covered_quotes = len(quotes)
    if covered_quotes / universe_n < BREADTH_MIN_COVERAGE:
        return None

    advancers = 0
    decliners = 0
    unchanged = 0
    for row in quotes.values():
        price = float(row["price"])
        prev = float(row["prev_close"])
        if price > prev:
            advancers += 1
        elif price < prev:
            decliners += 1
        else:
            unchanged += 1
    ad_score = _clamp(50.0 + 50.0 * (advancers - decliners) / covered_quotes)

    bars = _load_daily_bars(conn, session_date=session)
    above_short = 0
    short_n = 0
    above_long = 0
    long_n = 0
    new_highs = 0
    new_lows = 0
    range_n = 0
    for ticker, row in quotes.items():
        history = bars.get(ticker) or []
        price = float(row["price"])
        if len(history) >= BREADTH_MA_SHORT:
            short_n += 1
            ma = mean(bar["close"] for bar in history[-BREADTH_MA_SHORT:])
            if price > ma:
                above_short += 1
        if len(history) >= BREADTH_MA_LONG:
            long_n += 1
            ma = mean(bar["close"] for bar in history[-BREADTH_MA_LONG:])
            if price > ma:
                above_long += 1
        if len(history) >= BREADTH_RANGE_WINDOW:
            window = history[-BREADTH_RANGE_WINDOW:]
            range_n += 1
            prior_high = max(bar["high"] for bar in window)
            prior_low = min(bar["low"] for bar in window)
            is_high = price >= prior_high
            is_low = price <= prior_low
            if is_high and not is_low:
                new_highs += 1
            elif is_low and not is_high:
                new_lows += 1

    parts: list[float] = [ad_score]
    ma_short_score = None
    ma_long_score = None
    range_score = None
    if short_n / universe_n >= BREADTH_MIN_COVERAGE:
        ma_short_score = _coverage_score(above_short, short_n)
        if ma_short_score is not None:
            parts.append(ma_short_score)
    if long_n / universe_n >= BREADTH_MIN_COVERAGE:
        ma_long_score = _coverage_score(above_long, long_n)
        if ma_long_score is not None:
            parts.append(ma_long_score)
    if range_n / universe_n >= BREADTH_MIN_COVERAGE:
        range_score = _clamp(50.0 + 50.0 * (new_highs - new_lows) / range_n)
        parts.append(range_score)

    score = _clamp(mean(parts))
    summary_bits = [
        (
            f"Coverage {covered_quotes} of {universe_n} names"
            + (f", slot {slot_used}" if slot_used else ", latest session quotes")
            + f". Advance/decline {advancers} up, {decliners} down, {unchanged} unchanged"
            f" (score {ad_score:.0f})."
        )
    ]
    if ma_short_score is None:
        summary_bits.append("20-day average not included (coverage under 60%).")
    else:
        summary_bits.append(
            f"Above the 20-day average: {above_short} of {short_n} (score {ma_short_score:.0f})."
        )
    if ma_long_score is None:
        summary_bits.append("50-day average not included (coverage under 60%).")
    else:
        summary_bits.append(
            f"Above the 50-day average: {above_long} of {long_n} (score {ma_long_score:.0f})."
        )
    if range_score is None:
        summary_bits.append("20-day highs and lows not included (coverage under 60%).")
    else:
        summary_bits.append(
            f"New 20-day highs {new_highs}, lows {new_lows} (score {range_score:.0f})."
        )
    return {
        "score": score,
        "coverage": round(covered_quotes / universe_n, 4),
        "universe": universe_n,
        "covered": covered_quotes,
        "slot": slot_used,
        "advance_decline": {
            "advancers": advancers,
            "decliners": decliners,
            "unchanged": unchanged,
            "score": round(ad_score, 1),
        },
        "above_ma20": None
        if ma_short_score is None
        else {
            "above": above_short,
            "covered": short_n,
            "score": round(ma_short_score, 1),
        },
        "above_ma50": None
        if ma_long_score is None
        else {
            "above": above_long,
            "covered": long_n,
            "score": round(ma_long_score, 1),
        },
        "highs_lows_20d": None
        if range_score is None
        else {
            "highs": new_highs,
            "lows": new_lows,
            "covered": range_n,
            "score": round(range_score, 1),
        },
        "summary": " ".join(summary_bits),
    }


def _load_5m_bars(symbol: str) -> list[dict]:
    """5-minute bars from the same yfinance helper the paper fills use.

    Pytest runs of evaluate_market_activity do not open the network: with no
    injected bars the component is missing and stays out of the score. Set
    MARKET_ACTIVITY_VWAP_FETCH=1 to fetch during a test.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get(
        "MARKET_ACTIVITY_VWAP_FETCH", ""
    ).strip().lower() not in {"1", "true", "yes", "on"}:
        return []
    sym = symbol.upper()
    cached = _INTRADAY_CACHE.get(sym)
    if cached is not None:
        return cached
    try:
        from investment_agent.providers.yfinance_bars import get_intraday_bars

        rows = get_intraday_bars(sym, lookback_days=60, interval="5m")
    except Exception:
        rows = []
    _INTRADAY_CACHE[sym] = list(rows)
    return _INTRADAY_CACHE[sym]


def _session_bars(bars: list[dict], *, session_date: str, when: datetime) -> list[dict]:
    as_of = _as_et(when)
    kept: list[tuple[datetime, dict]] = []
    for bar in bars:
        stamp = _parse_et(str(bar.get("ts") or ""))
        if stamp is None:
            continue
        if stamp.date().isoformat() != session_date:
            continue
        if stamp.time() < MARKET_OPEN_ET or stamp.time() >= MARKET_CLOSE_ET:
            continue
        if stamp > as_of:
            continue
        kept.append((stamp, bar))
    kept.sort(key=lambda item: item[0])
    return [bar for _, bar in kept]


def _vwap_symbol_score(bars: list[dict]) -> dict | None:
    from investment_agent.execution.tradable_now import session_vwap

    if len(bars) < VWAP_MIN_BARS:
        return None
    vwap = session_vwap(bars)
    if vwap is None or vwap <= 0:
        return None
    try:
        price = float(bars[-1]["close"])
    except (KeyError, TypeError, ValueError):
        return None
    if price <= 0:
        return None
    level_pct = (price - vwap) / vwap * 100.0
    level_score = _score_from_relative(level_pct, scale=VWAP_LEVEL_SCALE_PCT)
    mid = len(bars) // 2
    early = session_vwap(bars[:mid])
    late = session_vwap(bars[mid:])
    if early is None or late is None or early <= 0:
        return None
    slope_pct = (late - early) / early * 100.0
    slope_score = _score_from_relative(slope_pct, scale=VWAP_SLOPE_SCALE_PCT)
    score = _clamp((level_score + slope_score) / 2.0)
    return {
        "price": round(price, 4),
        "vwap": round(vwap, 4),
        "level_pct": round(level_pct, 4),
        "slope_pct": round(slope_pct, 4),
        "level_score": round(level_score, 1),
        "slope_score": round(slope_score, 1),
        "score": round(score, 1),
        "bars": len(bars),
    }


def vwap_reading(
    *,
    when: datetime,
    session_date: str | None = None,
    bars_by_symbol: dict[str, list[dict]] | None = None,
) -> dict | None:
    """SPY and QQQ session VWAP versus price, plus the VWAP slope.

    50 is neutral (price on VWAP and a flat VWAP). None before the open, on
    a non-trading day, or when either symbol is missing bars. Nothing is
    filled in.
    """
    local = _as_et(when)
    session = session_date or local.date().isoformat()
    if not is_trading_day(local.date()):
        return None
    if local.time() < MARKET_OPEN_ET:
        return None
    symbols: dict[str, dict] = {}
    for symbol in VWAP_SYMBOLS:
        if bars_by_symbol is not None:
            raw = list(bars_by_symbol.get(symbol) or [])
        else:
            raw = _load_5m_bars(symbol)
        bars = _session_bars(raw, session_date=session, when=local)
        scored = _vwap_symbol_score(bars)
        if scored is None:
            return None
        symbols[symbol] = scored
    score = _clamp(mean(item["score"] for item in symbols.values()))
    bits = []
    for symbol in VWAP_SYMBOLS:
        item = symbols[symbol]
        bits.append(
            f"{symbol} {item['price']:.2f} vs VWAP {item['vwap']:.2f} "
            f"({item['level_pct']:+.2f}%), VWAP slope {item['slope_pct']:+.2f}% "
            f"(score {item['score']:.0f})."
        )
    return {
        "score": score,
        "symbols": symbols,
        "summary": " ".join(bits),
    }


def evaluate_market_activity(
    conn: sqlite3.Connection,
    *,
    when: datetime | None = None,
    persist: bool = False,
) -> dict:
    """Compute market activity score, band, and trade authorization for the session."""
    from investment_agent.account import DAY_GATE_CONTEXT_ONLY, DAY_GATE_PRODUCE, get_day_gate_mode

    dt = when or now_et()
    session_date = today_et_str(dt)
    day_gate_mode = get_day_gate_mode(conn)
    index_quotes, snapshot_slot = _resolve_index_quotes(
        conn, session_date_et=session_date, when=dt
    )
    index_changes = _index_changes(index_quotes)

    breadth = breadth_reading(conn, when=dt, session_date=session_date)
    vwap = vwap_reading(when=dt, session_date=session_date)
    factor_scores: dict[str, float | None] = {
        "market_direction": score_market_direction(index_changes),
        "market_volume": score_market_volume(
            conn, when=dt, session_date_et=session_date
        ),
        "market_breadth": None if breadth is None else float(breadth["score"]),
        "volatility": score_volatility_component(latest_vix(conn)),
        "momentum": score_index_momentum(conn),
        "sector_participation": score_sector_participation(conn),
        "vwap_trend": None if vwap is None else float(vwap["score"]),
        "news_catalysts": score_news_catalysts(conn),
    }
    # Gate stays on the original six unless the flag is on. The full score
    # always renormalizes over whichever of the eight have a value.
    v0_score, v0_weights = composite_opportunity_score(
        factor_scores, weights=V0_ACTIVE_WEIGHTS
    )
    full_score, full_weights = composite_opportunity_score(
        factor_scores, weights=MARKET_ACTIVITY_WEIGHTS
    )
    use_full = full_components_enabled()
    if use_full:
        score, used_weights = full_score, full_weights
        gate_source = "full"
    else:
        score, used_weights = v0_score, v0_weights
        gate_source = "v0"
    full_band = band_for_score(full_score)
    band = band_for_score(score)
    spy_20d = spy_20d_return_pct(conn)
    bull_gate_ok = spy_20d is not None and spy_20d > 0
    preserve_allow_trade = bool(band.allow_trade and bull_gate_ok)
    allow_trade = authorize_trade(
        score=score,
        band=band,
        bull_gate_ok=bull_gate_ok,
        day_gate_mode=day_gate_mode,
    )
    context_delta = round(market_context_delta(score), 4)
    spy_intraday = index_changes.get(SPY_BENCHMARK)
    extreme_panic, panic_reason = extreme_panic_state(score, spy_intraday)

    exit_alert = False
    flip_reason: str | None = None
    if score < BELOW_AVERAGE_MIN:
        exit_alert = True
        flip_reason = "Market Activity in Negative band — exit at market if holding"
    elif score < FLIP_EXIT_MIN:
        recent = list_recent_evaluations(conn, session_date, limit=1)
        if recent and recent[0]["score"] < FLIP_EXIT_MIN:
            exit_alert = True
            flip_reason = (
                f"Two consecutive reads below {FLIP_EXIT_MIN} — exit at market if holding"
            )

    summary = _build_summary(
        score,
        band,
        bull_gate_ok,
        spy_20d,
        index_changes,
        day_gate_mode=day_gate_mode,
        allow_trade=allow_trade,
        extreme_panic=extreme_panic,
        panic_reason=panic_reason,
        context_delta=context_delta,
    )
    component_detail = {
        "market_breadth": breadth,
        "vwap_trend": vwap,
    }
    reading_label = market_reading_label(dt)

    if persist:
        save_market_activity_evaluation(
            conn,
            session_date_et=session_date,
            captured_at=dt.replace(microsecond=0).isoformat(),
            slot=snapshot_slot or snapshot_slot_for_time(dt),
            score=score,
            band=band.key,
            allow_trade=allow_trade,
            bull_gate_ok=bull_gate_ok,
            exit_alert=exit_alert,
            components=factor_scores,
            summary=summary,
            v0_score=v0_score,
            full_score=full_score,
            full_band=full_band.key,
            gate_source=gate_source,
            component_detail=component_detail,
        )
        if exit_alert and not flip_reason:
            flip_reason = "Market Activity flip — exit at market if holding"

    components_out = {
        name: round(val, 1) if val is not None else None for name, val in factor_scores.items()
    }
    return {
        "session_date_et": session_date,
        "captured_at": dt.replace(microsecond=0).isoformat(),
        "snapshot_slot": snapshot_slot,
        "score": score,
        "band": band.key,
        "band_label": band.label,
        "allow_trade": allow_trade,
        "preserve_allow_trade": preserve_allow_trade,
        "day_gate_mode": day_gate_mode,
        "market_context_delta": context_delta,
        "market_context_score": score,
        "market_context_band": band.key,
        "extreme_panic_pause": extreme_panic,
        "panic_reason": panic_reason,
        "produce_trade_min": PRODUCE_TRADE_MIN,
        "trade_min": TRADE_MIN,
        "bull_gate_ok": bull_gate_ok,
        "spy_20d_return_pct": round(spy_20d, 3) if spy_20d is not None else None,
        "index_changes": {k: round(v, 3) for k, v in index_changes.items()},
        "components": components_out,
        "component_detail": component_detail,
        "weights_used": used_weights,
        "v0_score": v0_score,
        "v0_weights_used": v0_weights,
        "full_score": full_score,
        "full_band": full_band.key,
        "full_band_label": full_band.label,
        "full_weights_used": full_weights,
        "gate_source": gate_source,
        "full_components_enabled": use_full,
        "reading_label": reading_label,
        "market_session_open": reading_label is None,
        "exit_alert": exit_alert,
        "flip_reason": flip_reason,
        "summary": summary,
        "authoritative": _authoritative_read(snapshot_slot, dt),
        "produce_active": day_gate_mode == DAY_GATE_PRODUCE,
        "context_only": day_gate_mode == DAY_GATE_CONTEXT_ONLY,
    }


def _build_summary(
    score: int,
    band: MarketActivityBand,
    bull_gate_ok: bool,
    spy_20d: float | None,
    index_changes: dict[str, float],
    *,
    day_gate_mode: str = "preserve",
    allow_trade: bool | None = None,
    extreme_panic: bool = False,
    panic_reason: str | None = None,
    context_delta: float | None = None,
) -> str:
    from investment_agent.account import DAY_GATE_CONTEXT_ONLY, DAY_GATE_PRODUCE

    parts = [f"Market Activity {score}/100 — {band.label}"]
    if index_changes:
        idx = ", ".join(f"{sym} {index_changes[sym]:+.2f}%" for sym in REGIME_SYMBOLS if sym in index_changes)
        if idx:
            parts.append(idx)
    effective_allow = (
        allow_trade
        if allow_trade is not None
        else authorize_trade(
            score=score,
            band=band,
            bull_gate_ok=bull_gate_ok,
            day_gate_mode=day_gate_mode,
        )
    )
    if day_gate_mode == DAY_GATE_CONTEXT_ONLY:
        if extreme_panic:
            parts.append(f"PANIC PAUSE — {panic_reason or 'extreme tape'}")
        else:
            delta = 0.0 if context_delta is None else float(context_delta)
            parts.append(
                f"CONTEXT ONLY — tape adjusts confirmation by {delta:+.1f} pts"
            )
        parts.append("Legacy produce: pass" if effective_allow else "Legacy produce: blocked")
        return " · ".join(parts)
    if day_gate_mode == DAY_GATE_PRODUCE:
        if effective_allow:
            parts.append(
                f"PRODUCE mode — entries allowed (MA ≥{PRODUCE_TRADE_MIN}; confirm top-3)"
            )
            if not bull_gate_ok:
                ret = f"{spy_20d:+.2f}%" if spy_20d is not None else "n/a"
                parts.append(f"Bull gate soft (SPY 20d {ret})")
            elif score < GO_SESSION_MIN:
                parts.append("CAUTION — trade only if a top-3 name confirms (≥70)")
        else:
            parts.append(
                f"PRODUCE mode — NO TRADE (need MA ≥{PRODUCE_TRADE_MIN})"
            )
    elif not bull_gate_ok:
        ret = f"{spy_20d:+.2f}%" if spy_20d is not None else "n/a"
        parts.append(f"Bull gate off (SPY 20d {ret}) — NO TRADE")
    elif not band.allow_trade:
        parts.append("NO TRADE today")
    elif score < GO_SESSION_MIN:
        parts.append("CAUTION — trade only if #1 confirms (≥70)")
    return " · ".join(parts)


def save_market_activity_evaluation(
    conn: sqlite3.Connection,
    *,
    session_date_et: str,
    captured_at: str,
    slot: str | None,
    score: int,
    band: str,
    allow_trade: bool,
    bull_gate_ok: bool,
    exit_alert: bool,
    components: dict[str, float | None],
    summary: str,
    v0_score: int | None = None,
    full_score: int | None = None,
    full_band: str | None = None,
    gate_source: str | None = None,
    component_detail: dict | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO market_activity_evaluations
          (session_date_et, captured_at, slot, score, band, allow_trade,
           bull_gate_ok, exit_alert, components_json, summary,
           v0_score, full_score, full_band, gate_source, component_detail_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_date_et,
            captured_at,
            slot,
            score,
            band,
            1 if allow_trade else 0,
            1 if bull_gate_ok else 0,
            1 if exit_alert else 0,
            json.dumps({k: v for k, v in components.items() if v is not None}),
            summary,
            v0_score,
            full_score,
            full_band,
            gate_source,
            json.dumps(component_detail) if component_detail is not None else None,
        ),
    )


def list_recent_evaluations(
    conn: sqlite3.Connection,
    session_date_et: str,
    *,
    limit: int = 5,
) -> list[dict]:
    rows = conn.execute(
        """
        SELECT captured_at, slot, score, band, allow_trade, bull_gate_ok, exit_alert, summary
        FROM market_activity_evaluations
        WHERE session_date_et = ?
        ORDER BY captured_at DESC
        LIMIT ?
        """,
        (session_date_et, limit),
    ).fetchall()
    return [
        {
            "captured_at": row["captured_at"],
            "slot": row["slot"],
            "score": int(row["score"]),
            "band": row["band"],
            "allow_trade": bool(row["allow_trade"]),
            "bull_gate_ok": bool(row["bull_gate_ok"]),
            "exit_alert": bool(row["exit_alert"]),
            "summary": row["summary"],
        }
        for row in rows
    ]


def market_activity_to_dict(result: dict) -> dict:
    """Stable API payload for dashboard and tests."""
    return {
        "session_date_et": result["session_date_et"],
        "captured_at": result["captured_at"],
        "snapshot_slot": result.get("snapshot_slot"),
        "score": result["score"],
        "band": result["band"],
        "band_label": result["band_label"],
        "allow_trade": result["allow_trade"],
        "preserve_allow_trade": result.get("preserve_allow_trade"),
        "day_gate_mode": result.get("day_gate_mode", "preserve"),
        "market_context_delta": result.get("market_context_delta"),
        "market_context_score": result.get("market_context_score", result.get("score")),
        "market_context_band": result.get("market_context_band", result.get("band")),
        "extreme_panic_pause": bool(result.get("extreme_panic_pause", False)),
        "panic_reason": result.get("panic_reason"),
        "produce_trade_min": result.get("produce_trade_min", PRODUCE_TRADE_MIN),
        "trade_min": result.get("trade_min", TRADE_MIN),
        "produce_active": result.get("produce_active", False),
        "context_only": bool(result.get("context_only", False)),
        "bull_gate_ok": result["bull_gate_ok"],
        "spy_20d_return_pct": result.get("spy_20d_return_pct"),
        "index_changes": result.get("index_changes") or {},
        "components": result.get("components") or {},
        "component_detail": result.get("component_detail") or {},
        "weights_used": result.get("weights_used") or {},
        "v0_score": result.get("v0_score"),
        "full_score": result.get("full_score"),
        "full_band": result.get("full_band"),
        "full_band_label": result.get("full_band_label"),
        "gate_source": result.get("gate_source", "v0"),
        "full_components_enabled": bool(result.get("full_components_enabled", False)),
        "reading_label": result.get("reading_label"),
        "market_session_open": result.get("market_session_open"),
        "exit_alert": result.get("exit_alert", False),
        "flip_reason": result.get("flip_reason"),
        "summary": result.get("summary"),
        "authoritative": result.get("authoritative", False),
    }


def _ma_columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(market_activity_evaluations)")}


def shadow_compare(
    conn: sqlite3.Connection,
    *,
    day_gate_mode: str | None = None,
) -> dict:
    """Compare stored 6-part and 8-part scores. Does not recompute or write."""
    from investment_agent.account import DAY_GATE_PRODUCE, get_day_gate_mode

    if day_gate_mode is not None:
        mode = day_gate_mode
    else:
        try:
            mode = get_day_gate_mode(conn)
        except sqlite3.OperationalError:
            mode = DAY_GATE_PRODUCE
    cols = _ma_columns(conn)
    report = {
        "day_gate_mode": mode,
        "stored_rows": 0,
        "rows_with_full_score": 0,
        "sessions": [],
        "verdicts_that_differ": 0,
        "history_note": VWAP_HISTORY_NOTE,
        "full_score_column": "full_score" in cols,
        "flag_enabled": full_components_enabled(),
    }
    if "score" not in cols:
        report["history_note"] = (
            "No market_activity_evaluations table is stored. " + VWAP_HISTORY_NOTE
        )
        return report

    v0_sql = "e.v0_score" if "v0_score" in cols else "NULL"
    full_sql = "e.full_score" if "full_score" in cols else "NULL"
    rows = conn.execute(
        f"""
        SELECT e.session_date_et, e.score, {v0_sql} AS v0_score,
               {full_sql} AS full_score, e.bull_gate_ok
        FROM market_activity_evaluations e
        INNER JOIN (
          SELECT session_date_et, MAX(captured_at) AS max_at
          FROM market_activity_evaluations
          GROUP BY session_date_et
        ) latest
          ON e.session_date_et = latest.session_date_et
         AND e.captured_at = latest.max_at
        ORDER BY e.session_date_et
        """
    ).fetchall()
    seen: set[str] = set()
    sessions: list[dict] = []
    differ = 0
    with_full = 0
    for row in rows:
        day = str(row["session_date_et"])
        if day in seen:
            continue
        seen.add(day)
        gate = row["v0_score"] if row["v0_score"] is not None else row["score"]
        gate_score = int(gate)
        full_raw = row["full_score"]
        full_score = None if full_raw is None else int(full_raw)
        bull = bool(row["bull_gate_ok"])
        if full_score is None:
            sessions.append(
                {
                    "session_date_et": day,
                    "gate_score": gate_score,
                    "full_score": None,
                    "verdict_differs": None,
                    "note": "full score not stored",
                }
            )
            continue
        with_full += 1
        v0_allow = authorize_trade(
            score=gate_score,
            band=band_for_score(gate_score),
            bull_gate_ok=bull,
            day_gate_mode=mode,
        )
        full_allow = authorize_trade(
            score=full_score,
            band=band_for_score(full_score),
            bull_gate_ok=bull,
            day_gate_mode=mode,
        )
        differs = v0_allow != full_allow
        if differs:
            differ += 1
            note = "day-gate verdict would differ"
        elif v0_allow:
            note = "both allow"
        else:
            note = "both block"
        sessions.append(
            {
                "session_date_et": day,
                "gate_score": gate_score,
                "full_score": full_score,
                "verdict_differs": differs,
                "note": note,
            }
        )
    report["stored_rows"] = len(sessions)
    report["rows_with_full_score"] = with_full
    report["sessions"] = sessions
    report["verdicts_that_differ"] = differ
    if not report["full_score_column"]:
        report["history_note"] = (
            "This database has evaluations but no full_score column yet. "
            + VWAP_HISTORY_NOTE
        )
    return report


def format_shadow_report(report: dict) -> str:
    flag = "ON" if report.get("flag_enabled") else "OFF"
    lines = [
        "Market Activity shadow comparison",
        f"Day gate mode: {report.get('day_gate_mode')}",
        (
            f"{FULL_COMPONENTS_ENV} is {flag}. "
            "The live gate uses the 6-part score unless the flag is ON."
        ),
        "Thresholds unchanged: produce 50, preserve 60 and SPY 20-day return above 0, flip 45.",
        f"Stored sessions: {report.get('stored_rows', 0)}",
        f"Sessions with a full score: {report.get('rows_with_full_score', 0)}",
        str(report.get("history_note") or VWAP_HISTORY_NOTE),
        "",
        f"{'date':<12} {'gate':>6} {'full':>6} {'differs':>8}  note",
    ]
    sessions = report.get("sessions") or []
    if not sessions:
        lines.append("(no stored sessions)")
    for row in sessions:
        full = "n/a" if row.get("full_score") is None else str(row["full_score"])
        if row.get("verdict_differs") is None:
            differs = "n/a"
        else:
            differs = "yes" if row["verdict_differs"] else "no"
        lines.append(
            f"{row['session_date_et']:<12} {row['gate_score']:>6} {full:>6} {differs:>8}  {row['note']}"
        )
    lines.append("")
    lines.append(
        "Sessions whose day-gate verdict would differ: "
        f"{report.get('verdicts_that_differ', 0)}"
    )
    return "\n".join(lines)
